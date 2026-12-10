"""RX/TX buffer stress tests for the ADSY1100 data path.

The RF loopback runs saw captures time out on RX sides that worked earlier in
the same boot, and JESD loopback / DMA tone results that did not repeat. These
tests drive the data path (transport layer, packer, data offload, DMA, IIO
buffer, iiod) much harder than a measurement run does, within a time budget,
and record every buffer operation:

* ``churn``: create / refill / destroy with random sizes and channel masks;
* ``back_to_back``: many refills of one buffer;
* ``kernel_buffers``: kernel buffer counts 1, 2 and 4;
* ``concurrent``: both RX sides at once, one context per side;
* ``tx_churn``: TX cyclic buffers created and destroyed while RX captures;
* ``integrity``: a DMA tone through the chip's JESD loopback, checked for
  dropped or repeated samples (``rf_utils.tone_residual``), so "no timeout"
  also means "correct data".

Sides that deliver no samples before the stress starts are recorded and left
out (the dead-at-boot fault is the subject of test_rx_reset_debug.py). The
first failure of a side is recorded with board state and, on the reset debug
bitstream, probe readings. After every failure the side is re-checked with a
plain capture (``RECHECK_SIZE``, every channel): if that works the side stays
in the run, so one bad operation does not hide the rest; if it does not, or
the side reaches ``MAX_FAILURES_PER_SIDE``, the side is left out. A size that
keeps failing on a side whose re-checks pass (``MAX_FAILURES_PER_SIZE``) is
set aside for that side instead. The libiio
timeout is cut to ``TIMEOUT_MS`` so the budget holds.

Every capture except the integrity ones is also checked for stale data: all
samples zero, or the first samples identical to an earlier capture on the same
side. The kernel completes a block it cannot hand to the DMA without moving
any data, so such a capture "works" and returns old memory.

Enabled with ``--rf-stress``; budget ``--rf-stress-budget-s`` (split equally
between the cases). Results: ``boot_logs/rf_stress.json`` and latency
histograms in ``images/``.
"""

import collections
import contextlib
import os
import random
import subprocess
import threading
import time

import numpy as np
import pytest

import rf_debug
import rf_utils

HERE = os.path.dirname(os.path.abspath(__file__))
REPORT_PATH = os.path.join(HERE, "boot_logs", "rf_stress.json")
IMAGE_DIR = os.path.join(HERE, "images")

pytestmark = pytest.mark.stage(80)

# libiio v0 reports a refill that times out as "Broken pipe" (its client
# poll() timeout returns -EPIPE). Runs up to 48340358675 used 3000 ms and saw
# about 1 in 350 captures of 4096 samples on one channel fail that way; the
# longer timeout tells a slow capture from a stuck one.
TIMEOUT_MS = 15000
# A capture still waiting after STALL_SNAPSHOT_AFTER_S gets a board snapshot
# taken while it waits (rf_debug.stall_state: iiod threads, iiod TCP queues,
# kernel trace); at most MAX_STALL_SNAPSHOTS per run. Captures slower than
# SLOW_CAPTURE_S are listed in the report.
SLOW_CAPTURE_S = 1.0
STALL_SNAPSHOT_AFTER_S = 1.5
STALL_POLL_S = 0.25
MAX_STALL_SNAPSHOTS = 8
MAX_SLOW_CAPTURES = 200
# Samples per channel. The RX data offload holds 32 k samples per converter
# (RX_KS_PER_CHANNEL=32), so 32768 is the largest size with every channel on.
# Every size is a multiple of SIZE_MULTIPLE samples, i.e. of 128 bytes per
# enabled channel (4 bytes per I/Q sample): run 47935555290 showed RX blocks
# whose byte length is not a multiple of the DMA bus width never start (1000
# samples on one channel, 4000 bytes: timeout) or complete without data (12345
# samples). Those are a kernel DMA alignment issue, not the data path under test.
SIZE_MULTIPLE = 32
SIZES = (1024, 1056, 4096, 12352, 16384, 32768)
assert all(size % SIZE_MULTIPLE == 0 for size in SIZES)
TX_SIZES = (1024, 4096, 12288, 16384, 32768)
KERNEL_BUFFER_COUNTS = (1, 2, 4)
DEFAULT_KERNEL_BUFFERS = 4
CASES = (
    "churn",
    "back_to_back",
    "kernel_buffers",
    "concurrent",
    "tx_churn",
    "integrity",
)
MAX_RECORDED_FAILURES = 20
# A size that fails this often on a side whose re-checks pass is set aside
# for that side (recorded in "set_aside_sizes"); the side carries on.
MAX_FAILURES_PER_SIZE = 5
# Safety net for the budget: a side is left out after this many failures.
MAX_FAILURES_PER_SIDE = 100
RECHECK_SIZE = 16384
STALE_PREFIX_SAMPLES = 64
STALE_HISTORY = 64
MAX_LOGGED_OPERATIONS = 20000
INTEGRITY_SIZE = 16384
INTEGRITY_MIN_SNR_DB = 30.0
INTEGRITY_MAX_RESIDUAL_DBC = -25.0
INTEGRITY_MIN_ROUNDS = 3


def _client_tcp_counters():
    """TCP counters of this host (``RetransSegs`` and so on); {} if unreadable."""
    try:
        with open("/proc/net/snmp") as handle:
            rows = [line.split() for line in handle if line.startswith("Tcp:")]
        return dict(zip(rows[0][1:], (int(v) for v in rows[1][1:])))
    except (OSError, IndexError, ValueError):
        return {}


def _client_sockets():
    """``ss`` view of this host's sockets to iiod: retransmits, RTO, unacked."""
    command = ["ss", "-tino", "( dport = :{} )".format(rf_debug.IIOD_PORT)]
    try:
        result = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            universal_newlines=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return "{}: {}".format(type(exc).__name__, exc)
    return result.stdout.splitlines()


class Stress:
    """Bookkeeping and buffer primitives shared by the stress cases."""

    def __init__(self, bench, uri, board_command, debug_hdl, budget_s, seed):
        self.bench = bench
        self.uri = uri
        self.board_command = board_command
        self.debug_hdl = debug_hdl
        self.case_budget = budget_s / len(CASES)
        self.rng = random.Random(seed)
        self.lock = threading.Lock()
        # one board shell command at a time (stall watchdog vs. failures)
        self.board_lock = threading.Lock()
        self.inflight = {}  # token -> capture being waited for
        self.next_token = 0
        self.watchdog = None
        self.stop_watchdog = threading.Event()
        self.failed_sides = set()
        self.failures_per_side = {}
        self.failures_per_size = {}  # (side, size) -> count
        self.set_aside = {}  # side -> sizes no longer used on it
        self.recent = {}  # side -> deque of capture fingerprints (stale check)
        self.report = {
            "seed": seed,
            "budget_s": budget_s,
            "timeout_ms": TIMEOUT_MS,
            "sizes": SIZES,
            "cases": {},
            "rechecks": [],
            "slow_captures": [],
            "stalls": [],
        }
        set_timeout(bench.dev, TIMEOUT_MS)

    # -- sides ---------------------------------------------------------

    def side_ports(self, side):
        return [p for p in self.bench.rx_ports if p.name[0] == side]

    def side_buffer(self, side):
        return self.side_ports(side)[0].buffer

    def usable_sides(self):
        return [
            s for s in self.report["sides_delivering"] if s not in self.failed_sides
        ]

    # -- recording -------------------------------------------------------

    def case(self, name):
        return self.report["cases"].setdefault(
            name,
            {"operations": 0, "failures": 0, "latency_s": [], "failure_details": []},
        )

    def record(self, case_name, side, latency_s, error=None, dev=None, **detail):
        """Log one operation. After a failure, re-check the side (see module doc)."""
        with self.lock:
            entry = self.case(case_name)
            entry["operations"] += 1
            # Every operation, passed or failed, so that failures can be put
            # against the sizes and channel masks that worked.
            log = entry.setdefault("log", [])
            if len(log) < MAX_LOGGED_OPERATIONS:
                operation = dict(
                    detail, side=side, ms=round(latency_s * 1e3, 2), ok=error is None
                )
                if error is not None:
                    operation["error"] = error[:120]
                log.append(operation)
            if error is None:
                entry["latency_s"].append(round(latency_s, 4))
                return
            entry["failures"] += 1
            detail.update(
                {"side": side, "error": error, "operation": entry["operations"]}
            )
            if len(entry["failure_details"]) < MAX_RECORDED_FAILURES:
                entry["failure_details"].append(detail)
            count = self.failures_per_side.get(side, 0) + 1
            self.failures_per_side[side] = count
            first_on_side = count == 1
        if first_on_side:
            self.first_failure(case_name, side, detail)
        if count >= MAX_FAILURES_PER_SIDE:
            self.drop_side(side, "{} failures".format(count))
        elif self.recheck(dev or self.bench.dev, case_name, side):
            self.count_size_failure(side, detail.get("size"))

    def count_size_failure(self, side, size):
        if size is None:
            return
        with self.lock:
            key = (side, size)
            self.failures_per_size[key] = self.failures_per_size.get(key, 0) + 1
            if self.failures_per_size[key] < MAX_FAILURES_PER_SIZE:
                return
            sizes = self.set_aside.setdefault(side, [])
            if size in sizes:
                return
            sizes.append(size)
            self.report["set_aside_sizes"] = {
                k: sorted(v) for k, v in self.set_aside.items()
            }
        print(
            "[stress] side {}: size {} set aside after {} failures".format(
                side, size, MAX_FAILURES_PER_SIZE
            )
        )
        if not self.sizes(side):
            self.drop_side(side, "every size set aside")

    def sizes(self, side):
        """The stress sizes still in use on ``side``."""
        return [s for s in SIZES if s not in self.set_aside.get(side, ())]

    def recheck(self, dev, case_name, side):
        """Plain capture after a failure: keep the side if it still delivers."""
        channels = [p.index for p in self.side_ports(side)]
        latencies, error, _ = self.read(
            dev,
            side,
            channels,
            RECHECK_SIZE,
            kernel_buffers=DEFAULT_KERNEL_BUFFERS,
            case_name="recheck",
        )
        with self.lock:
            self.report["rechecks"].append(
                {
                    "case": case_name,
                    "side": side,
                    "ok": error is None,
                    "error": error,
                    "ms": round(latencies[0] * 1e3, 2) if latencies else None,
                }
            )
        if error is not None:
            self.drop_side(
                side, "re-check after a {} failure: {}".format(case_name, error)
            )
        return error is None

    def drop_side(self, side, reason):
        with self.lock:
            if side in self.failed_sides:
                return
            self.failed_sides.add(side)
            self.report.setdefault("dropped_sides", {})[side] = reason
        print(
            "[stress] side {} left out of the rest of the run: {}".format(side, reason)
        )

    def first_failure(self, case_name, side, detail):
        """Board state at the first failure of a side (outside the lock)."""
        state = {"case": case_name, "side": side, "detail": detail}
        if self.board_command is not None:
            from test_rf_loopback import _board_state

            with self.board_lock:
                state["board"] = _board_state(self.board_command)
                state["trace_tail"] = _board_run_safe(
                    self.board_command, rf_debug.TRACE_TAIL_COMMAND
                )
                if self.debug_hdl:
                    state["probe"] = rf_debug.read_probe(self.board_command, side)
        print("[stress] side {} failed first in {}: {}".format(side, case_name, detail))
        with self.lock:
            self.report.setdefault("first_failures", {})[side] = state
        self.save()

    def save(self):
        with self.lock:
            rf_utils.write_report(self.report, REPORT_PATH)

    # -- stall watchdog --------------------------------------------------

    def start_watchdog(self):
        if self.board_command is None:
            return
        self.watchdog = threading.Thread(target=self._watch_loop, daemon=True)
        self.watchdog.start()

    def end_watchdog(self):
        self.stop_watchdog.set()
        if self.watchdog is not None:
            self.watchdog.join(60)

    def _watch_loop(self):
        while not self.stop_watchdog.wait(STALL_POLL_S):
            now = time.monotonic()
            with self.lock:
                if len(self.report["stalls"]) >= MAX_STALL_SNAPSHOTS:
                    continue
                due = [
                    c
                    for c in self.inflight.values()
                    if "stall" not in c and now - c["start"] >= STALL_SNAPSHOT_AFTER_S
                ]
                if not due:
                    continue
                capture = due[0]
                stall = {
                    k: v for k, v in capture.items() if k not in ("start", "stall")
                }
                stall["snapshot_after_s"] = round(now - capture["start"], 2)
                capture["stall"] = stall
                self.report["stalls"].append(stall)
            # outside self.lock: the capture finishing must not wait for this
            # this host's side first, it is quick and the stall may end soon
            client = {"sockets": _client_sockets(), "tcp": _client_tcp_counters()}
            with self.board_lock:
                state = rf_debug.stall_state(self.board_command)
                state["client"] = client
                state["offload"] = _board_run_safe(
                    self.board_command, rf_debug.offload_state_command(stall["side"])
                )
                if self.debug_hdl:
                    state["probe"] = rf_debug.read_probe(
                        self.board_command, stall["side"], samples=1
                    )
            with self.lock:
                stall["state"] = state
                stall["still_waiting_after_snapshot"] = capture.get("done_s") is None
            print(
                "[stress] capture stalled: {}".format(
                    {k: v for k, v in stall.items() if k != "state"}
                )
            )
            self.save()

    @contextlib.contextmanager
    def watch(self, case_name, side, size, channels, **detail):
        """Register a capture with the stall watchdog; record it if slow.

        Yields a dict; its ``"error"`` key, if the caller sets it, is the
        capture's failure. Slow and stalled captures get their duration and
        outcome in the report.
        """
        capture = dict(
            detail, case=case_name, side=side, size=size, channels=list(channels)
        )
        outcome = {}
        with self.lock:
            token = self.next_token
            self.next_token += 1
            capture["start"] = time.monotonic()
            self.inflight[token] = capture
        try:
            yield outcome
        except Exception as exc:
            outcome.setdefault("error", "{}: {}".format(type(exc).__name__, exc))
            raise
        finally:
            elapsed = time.monotonic() - capture["start"]
            with self.lock:
                del self.inflight[token]
                capture["done_s"] = round(elapsed, 3)
                stall = capture.get("stall")
                if stall is not None:
                    stall["done_s"] = round(elapsed, 3)
                    stall["error"] = outcome.get("error")
                    # with state.client.tcp: did this host retransmit meanwhile?
                    stall["client_tcp_after"] = _client_tcp_counters()
                slow = self.report["slow_captures"]
                if elapsed >= SLOW_CAPTURE_S and len(slow) < MAX_SLOW_CAPTURES:
                    entry = {
                        k: v for k, v in capture.items() if k not in ("start", "stall")
                    }
                    entry["error"] = outcome.get("error")
                    entry["stall_snapshot"] = stall is not None
                    slow.append(entry)

    # -- buffers ---------------------------------------------------------

    def stale_reason(self, side, data):
        """Why ``data`` looks like no new samples arrived, or None."""
        arrays = [np.asarray(a) for a in (data if isinstance(data, list) else [data])]
        if any(a.size == 0 for a in arrays):
            return "stale data: empty capture"
        if not any(np.any(a) for a in arrays):
            return "stale data: every sample zero"
        prints = [a[:STALE_PREFIX_SAMPLES].tobytes() for a in arrays]
        with self.lock:
            seen = self.recent.setdefault(side, collections.deque(maxlen=STALE_HISTORY))
            repeated = any(p in seen for p in prints)
            seen.extend(prints)
        if repeated:
            return "stale data: first {} samples identical to an earlier capture".format(
                STALE_PREFIX_SAMPLES
            )
        return None

    def read(
        self,
        dev,
        side,
        channels,
        size,
        refills=1,
        kernel_buffers=None,
        check_stale=True,
        case_name=None,
    ):
        """Create a buffer on ``side``, refill it ``refills`` times, destroy it.

        Returns ``(latencies, error, last data)``; latencies are per refill
        (the first includes the buffer creation). With ``check_stale`` a
        refill that returns stale data (:meth:`stale_reason`) is an error.
        """
        prefix = "rx" if self.side_buffer(side) == 1 else "rx2"
        getattr(dev, prefix + "_destroy_buffer")()
        setattr(dev, prefix + "_enabled_channels", list(channels))
        setattr(dev, prefix + "_buffer_size", int(size))
        read = dev.rx if prefix == "rx" else dev.rx2
        latencies = []
        error = None
        data = None
        if kernel_buffers is not None:
            error = set_kernel_buffers(dev, prefix, kernel_buffers)
            if error:
                return latencies, error, None
        try:
            for refill in range(refills):
                start = time.monotonic()
                with self.watch(
                    case_name,
                    side,
                    size,
                    channels,
                    refill=refill,
                    kernel_buffers=kernel_buffers,
                ):
                    data = read()
                latencies.append(time.monotonic() - start)
                if check_stale:
                    error = self.stale_reason(side, data)
                    if error:
                        break
        except OSError as exc:
            error = "{}: {} (after {:.2f} s)".format(
                type(exc).__name__, exc, time.monotonic() - start
            )
        finally:
            getattr(dev, prefix + "_destroy_buffer")()
        # Raised errors keep the traceback (and with it the libiio buffer)
        # alive; return the text only, like Bench.capture.
        return latencies, error, data

    def random_channels(self, side):
        indices = [p.index for p in self.side_ports(side)]
        count = self.rng.randint(1, len(indices))
        return sorted(self.rng.sample(indices, count))

    def churn_once(self, dev, case_name, side, rng=None):
        rng = rng or self.rng
        sizes = self.sizes(side)
        if not sizes:
            return False
        size = rng.choice(sizes)
        indices = [p.index for p in self.side_ports(side)]
        channels = sorted(rng.sample(indices, rng.randint(1, len(indices))))
        latencies, error, _ = self.read(dev, side, channels, size, case_name=case_name)
        self.record(
            case_name,
            side,
            latencies[0] if latencies else 0.0,
            error,
            dev=dev,
            size=size,
            channels=channels,
        )
        return error is None


def _board_run_safe(board_command, command):
    from test_rf_loopback import _board_run

    return _board_run(board_command, command)


def set_timeout(dev, timeout_ms):
    with contextlib.suppress(Exception):
        dev.ctx.set_timeout(timeout_ms)


def set_kernel_buffers(dev, prefix, count):
    device = dev._rxadc if prefix == "rx" else dev._rx2._rxadc
    try:
        device.set_kernel_buffers_count(count)
    except Exception as exc:
        return "set_kernel_buffers_count({}) failed: {}: {}".format(
            count, type(exc).__name__, exc
        )
    return None


def _deadline(stress):
    return time.monotonic() + stress.case_budget


def _latency_png(request, stress, case_name):
    latencies = stress.case(case_name)["latency_s"]
    if not latencies:
        return
    plt = rf_utils._pyplot()
    figure, axis = plt.subplots(figsize=(7, 4))
    axis.hist(np.asarray(latencies) * 1e3, bins=50)
    axis.set_xlabel("refill latency (ms)")
    axis.set_ylabel("operations")
    axis.set_title(
        "{}: {} operations, {} failures".format(
            case_name,
            stress.case(case_name)["operations"],
            stress.case(case_name)["failures"],
        )
    )
    try:
        suite = request.config.getini("junit_suite_name")
    except (ValueError, KeyError):
        suite = "pytest"
    name = rf_utils.prism_artifact_name(suite, request.node.name, "latency", ".png")
    os.makedirs(IMAGE_DIR, exist_ok=True)
    figure.tight_layout()
    figure.savefig(os.path.join(IMAGE_DIR, name))
    plt.close(figure)


def by_size(log):
    """``{size: {"ok": n, "failed": n}}`` over the logged operations with a size."""
    counts = {}
    for operation in log:
        if "size" not in operation:
            continue
        slot = counts.setdefault(str(operation["size"]), {"ok": 0, "failed": 0})
        slot["ok" if operation["ok"] else "failed"] += 1
    return dict(sorted(counts.items(), key=lambda item: int(item[0])))


def _finish(request, stress, case_name, record_property):
    entry = stress.case(case_name)
    latencies = entry["latency_s"]
    summary = {
        "operations": entry["operations"],
        "failures": entry["failures"],
        "latency_ms_median": round(float(np.median(latencies)) * 1e3, 2)
        if latencies
        else None,
        "latency_ms_max": round(max(latencies) * 1e3, 2) if latencies else None,
        "by_size": by_size(entry.get("log", [])),
        "stale": sum(
            1 for op in entry.get("log", []) if op.get("error", "").startswith("stale")
        ),
    }
    entry["summary"] = summary
    stress.save()
    _latency_png(request, stress, case_name)
    for key, value in summary.items():
        record_property(key, value)
    print("[stress] {}: {}".format(case_name, summary))
    assert entry["operations"] > 0, "no {} operations ran".format(case_name)
    assert entry["failures"] == 0, "{} of {} {} operations failed; first: {}".format(
        entry["failures"], entry["operations"], case_name, entry["failure_details"][:3]
    )


@pytest.fixture(scope="module")
def stress(request, rf_uri, board_command):
    if not request.config.getoption("--rf-stress"):
        pytest.skip("buffer stress tests need --rf-stress")
    from test_rf_loopback import Bench

    bench = Bench(rf_uri)
    instance = Stress(
        bench,
        rf_uri,
        board_command,
        request.config.getoption("--rf-debug-hdl"),
        request.config.getoption("--rf-stress-budget-s"),
        seed=int(time.time()),
    )
    if board_command is not None:
        # also clears the trace
        instance.report["stall_trace_setup"] = _board_run_safe(
            board_command, rf_debug.STALL_TRACE_SETUP_COMMAND
        )
        # JESD link interrupts during the run: on the RESET_FROM_LINK build
        # each RX one pulses the link reset and with it the side's data path
        instance.report["jesd_irqs_at_start"] = rf_debug.parse_irq_counts(
            _board_run_safe(board_command, rf_debug.JESD_IRQ_COMMAND)
        )
    delivering, errors = rf_debug.capture_status(bench)
    sides = sorted({name[0] for name in delivering})
    instance.report.update(
        {
            "sides_delivering": sides,
            "preflight_capture_errors": errors,
            "rx_ports": [p.name for p in bench.rx_ports],
        }
    )
    instance.save()
    print(
        "[stress] RX sides delivering samples: {}; dead before stress: {}".format(
            sides or "none", rf_debug.dead_sides(errors) or "none"
        )
    )
    if not sides:
        if board_command is not None:
            _board_run_safe(board_command, rf_debug.STALL_TRACE_TEARDOWN_COMMAND)
        bench.restore()
        pytest.skip("no RX side delivers samples; nothing to stress")
    instance.start_watchdog()
    try:
        yield instance
    finally:
        instance.end_watchdog()
        if board_command is not None:
            instance.report["stall_trace_teardown"] = _board_run_safe(
                board_command, rf_debug.STALL_TRACE_TEARDOWN_COMMAND
            )
            instance.report["jesd_irqs_at_end"] = rf_debug.parse_irq_counts(
                _board_run_safe(board_command, rf_debug.JESD_IRQ_COMMAND)
            )
    instance.report["failed_sides"] = sorted(instance.failed_sides)
    instance.save()
    bench.restore()


def test_stress_churn(request, stress, record_property):
    deadline = _deadline(stress)
    dev = stress.bench.dev
    while time.monotonic() < deadline and stress.usable_sides():
        stress.churn_once(dev, "churn", stress.rng.choice(stress.usable_sides()))
    _finish(request, stress, "churn", record_property)


def test_stress_back_to_back(request, stress, record_property):
    deadline = _deadline(stress)
    dev = stress.bench.dev
    sides = stress.usable_sides()
    per_side = stress.case_budget / max(len(sides), 1)
    for side in sides:
        side_deadline = min(deadline, time.monotonic() + per_side)
        channels = [p.index for p in stress.side_ports(side)]
        prefix = "rx" if stress.side_buffer(side) == 1 else "rx2"
        getattr(dev, prefix + "_destroy_buffer")()
        setattr(dev, prefix + "_enabled_channels", channels)
        setattr(dev, prefix + "_buffer_size", 16384)
        read = dev.rx if prefix == "rx" else dev.rx2
        error = None
        try:
            while time.monotonic() < side_deadline:
                start = time.monotonic()
                with stress.watch("back_to_back", side, 16384, channels):
                    data = read()
                latency = time.monotonic() - start
                stale = stress.stale_reason(side, data)
                if stale:
                    error = stale
                    break
                stress.record(
                    "back_to_back", side, latency, size=16384, channels=channels
                )
        except OSError as exc:
            error = "{}: {}".format(type(exc).__name__, exc)
        finally:
            getattr(dev, prefix + "_destroy_buffer")()
        if error is not None:
            # after the buffer is destroyed, so the re-check gets a fresh one
            stress.record(
                "back_to_back", side, 0.0, error, size=16384, channels=channels
            )
    _finish(request, stress, "back_to_back", record_property)


def test_stress_kernel_buffers(request, stress, record_property):
    deadline = _deadline(stress)
    dev = stress.bench.dev
    try:
        while time.monotonic() < deadline and stress.usable_sides():
            for count in KERNEL_BUFFER_COUNTS:
                for side in stress.usable_sides():
                    sizes = stress.sizes(side)
                    if not sizes:
                        continue
                    size = stress.rng.choice(sizes)
                    channels = stress.random_channels(side)
                    latencies, error, _ = stress.read(
                        dev,
                        side,
                        channels,
                        size,
                        refills=3,
                        kernel_buffers=count,
                        case_name="kernel_buffers",
                    )
                    for latency in latencies:
                        stress.record(
                            "kernel_buffers",
                            side,
                            latency,
                            size=size,
                            channels=channels,
                            kernel_buffers=count,
                        )
                    if error is not None:
                        stress.record(
                            "kernel_buffers",
                            side,
                            0.0,
                            error,
                            size=size,
                            channels=channels,
                            kernel_buffers=count,
                        )
    finally:
        for prefix in ("rx", "rx2"):
            set_kernel_buffers(dev, prefix, DEFAULT_KERNEL_BUFFERS)
    _finish(request, stress, "kernel_buffers", record_property)


def test_stress_concurrent(request, stress, record_property):
    sides = stress.usable_sides()
    if len(sides) < 2:
        pytest.skip(
            "concurrent stress needs both RX sides delivering (have {})".format(sides)
        )
    import adi

    deadline = _deadline(stress)
    second = adi.ad9084(uri=stress.uri)
    set_timeout(second, TIMEOUT_MS)
    devices = {sides[0]: stress.bench.dev, sides[1]: second}

    def worker(side, seed):
        rng = random.Random(seed)
        while time.monotonic() < deadline and side not in stress.failed_sides:
            stress.churn_once(devices[side], "concurrent", side, rng=rng)

    threads = [
        threading.Thread(target=worker, args=(side, stress.rng.random()), daemon=True)
        for side in sides
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(stress.case_budget + 60)
    del second
    _finish(request, stress, "concurrent", record_property)


def test_stress_tx_churn(request, stress, record_property):
    bench = stress.bench
    dev = bench.dev
    tx_ports = [p for p in bench.tx_ports if p.ctrl is not None]
    if not tx_ports:
        pytest.skip("this build has no TX ports")
    deadline = _deadline(stress)
    tx_operations = 0
    tx_errors = []
    while time.monotonic() < deadline and stress.usable_sides():
        tx = stress.rng.choice(tx_ports)
        prefix = "tx" if tx.buffer == 1 else "tx2"
        size = stress.rng.choice(TX_SIZES)
        n = np.arange(size)
        iq = (
            0.25
            * rf_utils.FULL_SCALE
            * np.exp(2j * np.pi * (stress.rng.randint(1, 64) / size) * n)
        )
        try:
            getattr(dev, prefix + "_destroy_buffer")()
            setattr(dev, prefix + "_cyclic_buffer", True)
            setattr(dev, prefix + "_enabled_channels", [tx.index])
            (dev.tx if tx.buffer == 1 else dev.tx2)(iq)
            tx_operations += 1
        except Exception as exc:
            tx_errors.append(
                {
                    "tx": tx.name,
                    "size": size,
                    "error": "{}: {}".format(type(exc).__name__, exc),
                }
            )
        for _ in range(2):
            if not stress.usable_sides():
                break
            stress.churn_once(dev, "tx_churn", stress.rng.choice(stress.usable_sides()))
        with contextlib.suppress(Exception):
            getattr(dev, prefix + "_destroy_buffer")()
    entry = stress.case("tx_churn")
    entry["tx_operations"] = tx_operations
    entry["tx_errors"] = tx_errors[:MAX_RECORDED_FAILURES]
    if stress.board_command is not None:
        from test_rf_loopback import RX_OFFLOAD_STATE_COMMAND, _board_run

        tx_state = RX_OFFLOAD_STATE_COMMAND.replace('" = 0 ]', '" = 1 ]')
        entry["tx_offload_state_after"] = _board_run(stress.board_command, tx_state)
    record_property("tx_operations", tx_operations)
    assert not tx_errors, "{} TX buffer operations failed: {}".format(
        len(tx_errors), tx_errors[:3]
    )
    _finish(request, stress, "tx_churn", record_property)


def test_stress_integrity(request, stress, record_property):
    from test_rf_loopback import JESD_LOOPBACK, TONE_FRACTION

    bench = stress.bench
    entry = stress.case("integrity")
    entry.setdefault("captures", [])
    tested = []
    tone_seen = {}
    sides = stress.usable_sides()
    per_side = stress.case_budget / max(len(sides), 1)
    for side in sides:
        tx = next((p for p in bench.tx_ports if p.name[0] == side and p.ctrl), None)
        control = next(
            (p for p in bench.rx_ports if p.name[0] == side and p.ctrl), None
        )
        if (
            tx is None
            or control is None
            or JESD_LOOPBACK not in bench.loopback_modes(control)
        ):
            entry["captures"].append(
                {"side": side, "skipped": "no TX port or no JESD loopback"}
            )
            continue
        tested.append(side)
        baseband = rf_utils.coherent_bin(
            min(bench.rx_fs, bench.tx_fs) * TONE_FRACTION, bench.tx_fs, INTEGRITY_SIZE
        )
        worst = None
        with bench.jesd_loopback(control), bench.dma_tone(tx, baseband):
            # The clock starts after the loopback and tone have settled.
            side_deadline = time.monotonic() + per_side
            rounds = 0
            while (
                rounds < INTEGRITY_MIN_ROUNDS or time.monotonic() < side_deadline
            ) and side not in stress.failed_sides:
                rounds += 1
                for port in stress.side_ports(side):
                    # No stale check: a looped-back coherent tone can repeat
                    # sample for sample; the tone fit checks these captures.
                    latencies, error, data = stress.read(
                        bench.dev,
                        side,
                        [port.index],
                        INTEGRITY_SIZE,
                        check_stale=False,
                        case_name="integrity",
                    )
                    if error is not None:
                        stress.record("integrity", side, 0.0, error, port=port.name)
                        break
                    fit = rf_utils.tone_residual(np.asarray(data))
                    capture = {"port": port.name, "latency_s": round(latencies[0], 4)}
                    capture.update(
                        {k: round(v, 2) for k, v in fit.items() if isinstance(v, float)}
                    )
                    capture["worst_block"] = fit["worst_block"]
                    if fit["snr_db"] < INTEGRITY_MIN_SNR_DB:
                        capture["no_tone"] = True  # the tone lands on another port
                        stress.record("integrity", side, latencies[0])
                    elif fit["worst_block_dbc"] > INTEGRITY_MAX_RESIDUAL_DBC:
                        tone_seen[side] = True
                        stress.record(
                            "integrity", side, latencies[0], "data glitch", **capture
                        )
                    else:
                        tone_seen[side] = True
                        stress.record("integrity", side, latencies[0])
                    if len(entry["captures"]) < 200:
                        entry["captures"].append(capture)
                    if worst is None or fit["worst_block_dbc"] > worst[0]:
                        worst = (fit["worst_block_dbc"], port.name, data)
        if worst is not None:
            name = rf_utils.prism_artifact_name(
                "pytest", request.node.name, "worst_{}".format(worst[1]), ".png"
            )
            rf_utils.save_spectrum_png(
                worst[2],
                bench.rx_fs,
                "JESD loopback side {} worst capture ({:.1f} dBc residual block)".format(
                    side, worst[0]
                ),
                os.path.join(IMAGE_DIR, name),
            )
    if not tested:
        pytest.skip("no side with a TX port and JESD loopback to check integrity on")
    no_tone = sum(1 for c in entry["captures"] if c.get("no_tone"))
    record_property("captures_without_tone", no_tone)
    entry["tone_seen"] = {side: tone_seen.get(side, False) for side in tested}
    _finish(request, stress, "integrity", record_property)
    silent = [
        s for s in tested if not tone_seen.get(s) and s not in stress.failed_sides
    ]
    assert (
        not silent
    ), "JESD loopback delivered no tone on any RX port of side(s) {}".format(
        ",".join(silent)
    )
