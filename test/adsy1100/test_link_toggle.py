"""JESD link toggles: does the RX/TX data path come back after a link re-enable?

Fix candidate (a) (``RESET_FROM_LINK``, bitstream ``debuglink``) resets each
device clock reset generator, and with it the packer, unpacker and data
offloads, while its JESD link core is disabled. A boot exercises that once.
This module disables and re-enables the links ``--link-toggles`` times on the
running board and checks the data path after each cycle:

* ``fsm``: the AD9084 JESD204 state machine is stopped and started again
  (``jesd204_fsm_ctrl``), so every link is disabled and the whole bring-up
  runs again, as on the state machine's own retry path;
* ``pulse``: one side's RX link core is disabled and enabled back to back
  through its LINK_DISABLE register, as the RX link driver's interrupt handler
  does on every frame alignment or lane state error (on fix (a) every such
  interrupt resets the side's packer and RX data offload). Needs a debug kernel
  with regmap debugfs writes; skipped otherwise.

Every other cycle runs "in flight": the side under test is in JESD loopback
with a cyclic DMA tone playing and RX buffers being refilled while the link
goes down. Its first capture after the cycle, with that same TX buffer still
playing, shows whether a transfer cut by the reset leaves the offload stuck
(the class C state, write FSM 16 / read 8) or the TX buffer lost.

After each cycle: link states, reset probes (debug bitstreams), offload FSMs,
JESD interrupt counts, which RX sides deliver samples and whether each side's
JESD loopback carries the tone (all-zero data means the TX path is held).

The test fails on a data path fault while the RX links are in DATA (a dead
side, an all-zero or missing loopback tone, a packer or unpacker held in
reset, or a lost in-flight TX buffer after a pulse). Cycles whose links do not come back to DATA
(the revB1 ADF4030 problem) are recorded, not judged; if no cycle got its
links back the test fails because nothing was checked.

Runs after the buffer stress tests (``stage`` 90), since a failed bring-up
can leave the board without links. Results: ``boot_logs/link_toggle.json``.
"""

import contextlib
import os
import threading
import time

import numpy as np
import pytest

import rf_debug
import rf_utils

HERE = os.path.dirname(os.path.abspath(__file__))
REPORT_PATH = os.path.join(HERE, "boot_logs", "link_toggle.json")

pytestmark = pytest.mark.stage(90)

CONTEXT_TIMEOUT_MS = 5000  # in-flight refills must give up while a link is down
# links back in DATA after a pulse or a started state machine
LINK_WAIT_S = float(os.environ.get("LINK_TOGGLE_WAIT_S", "30"))
FSM_START_WAIT_S = 120.0  # jesd204_fsm_ctrl=1 returning
POLL_S = 2.0
INFLIGHT_DOWN_S = 1.0  # refills keep running this long after the link went down
TONE_FLOOR_DBFS = -30.0  # JESD loopback tone at scale 0.5 is about -6 dBFS


def _schedule(count, pulse_available):
    """``[(method, side, in_flight), ...]`` for ``count`` cycles."""
    if pulse_available:
        pattern = [
            ("fsm", "A", False),
            ("pulse", "A", True),
            ("pulse", "B", False),
            ("fsm", "B", True),
            ("pulse", "B", True),
            ("pulse", "A", False),
        ]
    else:
        pattern = [("fsm", "A", False), ("fsm", "A", True), ("fsm", "B", True)]
    return [pattern[i % len(pattern)] for i in range(count)]


class Refiller:
    """Refills one side's RX buffer in a thread until stopped; counts outcomes."""

    def __init__(self, bench, side):
        self.bench = bench
        self.ports = sorted(
            (p for p in bench.rx_ports if p.name[0] == side), key=lambda p: p.index
        )
        self.prefix = "rx" if self.ports[0].buffer == 1 else "rx2"
        self.stop = threading.Event()
        self.result = {"ok": 0, "errors": [], "last_ok_s": None}
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.start_time = None

    def _run(self):
        from test_rf_loopback import N

        dev = self.bench.dev
        read = dev.rx if self.prefix == "rx" else dev.rx2
        try:
            getattr(dev, self.prefix + "_destroy_buffer")()
            setattr(
                dev, self.prefix + "_enabled_channels", [p.index for p in self.ports]
            )
            setattr(dev, self.prefix + "_buffer_size", N)
            while not self.stop.is_set():
                try:
                    read()
                    self.result["ok"] += 1
                    self.result["last_ok_s"] = round(
                        time.monotonic() - self.start_time, 3
                    )
                except OSError as exc:
                    if len(self.result["errors"]) < 20:
                        self.result["errors"].append(
                            "{:.2f} s {}: {}".format(
                                time.monotonic() - self.start_time,
                                type(exc).__name__,
                                exc,
                            )
                        )
                    # a timed-out buffer must be recreated to read again
                    with contextlib.suppress(Exception):
                        getattr(dev, self.prefix + "_destroy_buffer")()
        finally:
            with contextlib.suppress(Exception):
                getattr(dev, self.prefix + "_destroy_buffer")()

    def __enter__(self):
        self.start_time = time.monotonic()
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()
        self.thread.join(CONTEXT_TIMEOUT_MS / 1000.0 * 3 + 10)
        self.result["thread_stopped"] = not self.thread.is_alive()
        return False


class Toggler:
    def __init__(self, bench, board_command, debug_hdl):
        self.bench = bench
        self.board_command = board_command
        self.debug_hdl = debug_hdl

    def run(self, command):
        from test_rf_loopback import _board_run

        return _board_run(self.board_command, command)

    # -- board state -----------------------------------------------------

    def links(self):
        return rf_debug.parse_link_status(self.run(rf_debug.LINK_STATUS_COMMAND))

    def rx_links_up(self, links=None):
        rx = rf_debug.rx_links(links if links is not None else self.links())
        return bool(rx) and all(rf_debug.link_up(s) for s in rx.values())

    def wait_links(self, timeout_s=LINK_WAIT_S):
        deadline = time.monotonic() + timeout_s
        start = time.monotonic()
        while True:
            links = self.links()
            if self.rx_links_up(links):
                return links, round(time.monotonic() - start, 1)
            if time.monotonic() >= deadline:
                return links, None
            time.sleep(POLL_S)

    def irqs(self):
        return rf_debug.parse_irq_counts(self.run(rf_debug.JESD_IRQ_COMMAND))

    def state(self, probes=True):
        state = {
            "links": self.links(),
            "jesd_irqs": self.irqs(),
            "offload": {s: self.run(rf_debug.offload_state_command(s)) for s in "AB"},
        }
        if self.debug_hdl and probes:
            state["probes"] = {
                side: {
                    k: v
                    for k, v in probe.items()
                    if k
                    in (
                        "rx_rstgen_aresetn",
                        "rx_rstgen_released",
                        "tx_rstgen_aresetn",
                        "tx_rstgen_released",
                        "cpack_reset",
                        "upack_reset",
                        "adc_rst",
                        "explanation",
                        "error",
                    )
                }
                for side, probe in rf_debug.read_probes(
                    self.board_command, samples=1
                ).items()
            }
        return state

    # -- toggles -----------------------------------------------------------

    def fsm_restart(self, record, while_down=None):
        record["fsm_stop"] = self.run(rf_debug.FSM_STOP_COMMAND)
        record["while_down"] = self.state()
        if while_down is not None:
            while_down()
        record["fsm_start"] = self.run(rf_debug.FSM_START_COMMAND)
        start = time.monotonic()
        rc = "running"
        while time.monotonic() - start < FSM_START_WAIT_S:
            time.sleep(POLL_S)
            rc = self.run(rf_debug.FSM_START_POLL_COMMAND).strip()
            if rc != "running":
                break
        record["fsm_start_rc"] = rc
        record["fsm_start_s"] = round(time.monotonic() - start, 1)
        record["fsm_state"] = self.run(rf_debug.FSM_STATE_COMMAND)

    def pulse(self, record, side, while_down=None):
        core = rf_debug.LINK_CORES[("rx", side)]
        record["pulse"] = self.run(rf_debug.link_disable_pulse_command(core))
        if while_down is not None:
            while_down()


def _tone_check(bench, side, data, expected):
    """Best JESD loopback tone among ``side``'s RX ports in ``data``."""
    from test_rf_loopback import _frequency_tolerance

    best = None
    for name, samples in data.items():
        if name[0] != side:
            continue
        samples = np.asarray(samples)
        level = rf_utils.tone_level(samples, bench.rx_fs, expected[name])
        entry = {
            "rx": name,
            "all_zero": not np.any(samples),
            "peak_dbfs": round(level["peak_dbfs"], 1),
            "freq_err_hz": round(level["freq_err_hz"], 1),
        }
        entry["tone"] = (
            not entry["all_zero"]
            and abs(level["freq_err_hz"])
            <= _frequency_tolerance(expected[name], bench.rx_fs)
            and level["peak_dbfs"] >= TONE_FLOOR_DBFS
        )
        if best is None or (entry["tone"], entry["peak_dbfs"]) > (
            best["tone"],
            best["peak_dbfs"],
        ):
            best = entry
    return best


def _loopback_setup(bench, side):
    """TX port, RX control port and tone frequency for ``side``'s JESD loopback."""
    from test_rf_loopback import JESD_LOOPBACK, N, TONE_FRACTION

    tx = next((p for p in bench.tx_ports if p.name[0] == side and p.ctrl), None)
    if tx is None:
        return None
    control = bench.side_rx_port(tx)
    if control is None or JESD_LOOPBACK not in bench.loopback_modes(control):
        return None
    baseband = rf_utils.coherent_bin(
        min(bench.rx_fs, bench.tx_fs) * TONE_FRACTION, bench.tx_fs, N
    )
    return tx, control, baseband


def _capture_tone(bench, side, tx, baseband):
    errors = {}
    ports = [p for p in bench.rx_ports if p.name[0] == side]
    # The JESD loopback returns the TX samples before any NCO, so the tone sits
    # at the DMA baseband frequency. (test_rf_loopback adds the NCO offset,
    # which is 0 there because it sets the TX and RX NCOs equal first; a state
    # machine restart puts the profile's NCOs back, and that offset was then
    # reported as a 1.405 GHz frequency error on a -6 dBFS tone.)
    expected = {p.name: baseband for p in ports}
    data = bench.capture(ports, errors=errors)
    if errors:
        return {"capture_errors": errors}
    return _tone_check(bench, side, data, expected)


def _loopback_tone(bench, side):
    """Fresh JESD loopback check of one side: cyclic DMA tone, capture, measure."""
    setup = _loopback_setup(bench, side)
    if setup is None:
        return {"skipped": "no JESD loopback on side {}".format(side)}
    tx, control, baseband = setup
    try:
        with bench.jesd_loopback(control):
            with bench.dma_tone(tx, baseband):
                return _capture_tone(bench, side, tx, baseband)
    except Exception as exc:
        return {"error": "{}: {}".format(type(exc).__name__, exc)}


def _faults(record, method):
    """Data path faults of one cycle whose RX links are back in DATA."""
    faults = []
    after = record.get("after", {})
    for side in record.get("dead_sides", []):
        faults.append("side {} delivers no samples".format(side))
    for side, check in sorted(record.get("loopback", {}).items()):
        if check.get("skipped"):
            continue
        if check.get("error") or check.get("capture_errors"):
            faults.append(
                "side {} JESD loopback failed: {}".format(
                    side, check.get("error") or check.get("capture_errors")
                )
            )
        elif check.get("all_zero"):
            faults.append("side {} JESD loopback all zero".format(side))
        elif not check.get("tone"):
            faults.append("side {} JESD loopback tone missing: {}".format(side, check))
    # A packer held in reset is a fault on any build. A reset generator that
    # stays in reset is not one by itself: on RESET_FROM_TPL builds it drives
    # nothing in the data path (its state is in the report either way).
    for side, probe in sorted((after.get("probes") or {}).items()):
        if probe.get("error"):
            continue
        for name in ("cpack_reset", "upack_reset"):
            if probe.get(name) == 1:
                faults.append(
                    "side {} {} held after the cycle ({})".format(
                        side, name, probe.get("explanation")
                    )
                )
    in_flight = record.get("in_flight_tone")
    # Only judged on pulses whose link came back by itself: a state machine
    # restart may set the AD9084 up again without the loopback mode, and after
    # a pulse that left the link down the capture ran on a dead link.
    if in_flight is not None and method == "pulse" and record.get("links_restored"):
        if in_flight.get("capture_errors"):
            faults.append(
                "side {} in-flight capture failed after the pulse: {}".format(
                    record["side"], in_flight["capture_errors"]
                )
            )
        elif not in_flight.get("tone"):
            faults.append(
                "side {} in-flight TX buffer lost after the pulse: {}".format(
                    record["side"], in_flight
                )
            )
    return faults


def _cycle(toggler, index, method, side, in_flight):
    bench = toggler.bench
    record = {"cycle": index, "method": method, "side": side, "in_flight": in_flight}
    record["uptime_start"] = toggler.run(rf_debug.UPTIME_COMMAND).strip()
    record["before"] = toggler.state()

    def toggle(while_down=None):
        if method == "fsm":
            toggler.fsm_restart(record, while_down)
        else:
            toggler.pulse(record, side, while_down)

    if in_flight:
        setup = _loopback_setup(bench, side)
        if setup is None:
            record["in_flight_skipped"] = "no JESD loopback on side {}".format(side)
            toggle()
        else:
            tx, control, baseband = setup
            with bench.jesd_loopback(control):
                with bench.dma_tone(tx, baseband):
                    with Refiller(bench, side) as refiller:
                        time.sleep(INFLIGHT_DOWN_S)
                        toggle(while_down=lambda: time.sleep(INFLIGHT_DOWN_S))
                        record["links_after"], record["relink_s"] = toggler.wait_links()
                        time.sleep(INFLIGHT_DOWN_S)
                    record["refills"] = refiller.result
                    # same TX buffer, still playing: did the cut transfer recover?
                    record["in_flight_tone"] = _capture_tone(bench, side, tx, baseband)
    else:
        toggle()
    if "links_after" not in record:
        record["links_after"], record["relink_s"] = toggler.wait_links()
    record["links_restored"] = record["relink_s"] is not None
    if not record["links_restored"] and method == "pulse":
        # the pulse left the link down: bring everything up again so the
        # next cycles still test something
        recovery = {}
        toggler.fsm_restart(recovery)
        recovery["links_after"], recovery["relink_s"] = toggler.wait_links()
        record["recovery_fsm_restart"] = recovery
    record["after"] = toggler.state()
    if toggler.rx_links_up(record["after"]["links"]):
        delivering, errors = rf_debug.capture_status(bench)
        record["rx_delivering"] = delivering
        record["rx_capture_errors"] = errors
        record["dead_sides"] = rf_debug.dead_sides(errors)
        record["loopback"] = {s: _loopback_tone(bench, s) for s in "AB"}
        record["checked"] = True
    else:
        record["checked"] = False
    irq_before = record["before"]["jesd_irqs"]
    record["jesd_irqs_delta"] = {
        name: count - irq_before.get(name, 0)
        for name, count in record["after"]["jesd_irqs"].items()
    }
    record["kernel_lines"] = toggler.run(
        rf_debug.kernel_lines_since_command(record["uptime_start"] or 0)
    )
    record["faults"] = _faults(record, method) if record["checked"] else []
    return record


@pytest.fixture(scope="module")
def toggles(request):
    count = request.config.getoption("--link-toggles")
    if not count:
        pytest.skip("link toggle tests need --link-toggles N")
    return count


def test_link_toggle(toggles, rf_uri, board_command, request, record_property):
    if board_command is None:
        pytest.skip("link toggles need the labgrid board shell")
    from test_rf_buffer_stress import set_timeout
    from test_rf_loopback import Bench

    debug_hdl = request.config.getoption("--rf-debug-hdl")
    bench = Bench(rf_uri)
    set_timeout(bench.dev, CONTEXT_TIMEOUT_MS)
    toggler = Toggler(bench, board_command, debug_hdl)
    regmap = toggler.run(rf_debug.REGMAP_MODES_COMMAND)
    writable = rf_debug.regmap_writable(regmap)
    pulse_available = all(rf_debug.LINK_CORES[("rx", s)] in writable for s in "AB")
    report = {
        "toggles": toggles,
        "debug_hdl": debug_hdl,
        "regmap_registers": regmap,
        "pulse_available": pulse_available,
        "fsm_state_at_start": toggler.run(rf_debug.FSM_STATE_COMMAND),
        "jesd_irqs_at_start": toggler.irqs(),
        "cycles": [],
    }
    schedule = _schedule(toggles, pulse_available)
    print(
        "[toggle] {} cycles, link disable pulse {}".format(
            len(schedule),
            "available" if pulse_available else "not available (fsm only)",
        )
    )
    try:
        for index, (method, side, in_flight) in enumerate(schedule, start=1):
            try:
                record = _cycle(toggler, index, method, side, in_flight)
            except Exception as exc:
                record = {
                    "cycle": index,
                    "method": method,
                    "side": side,
                    "in_flight": in_flight,
                    "error": "{}: {}".format(type(exc).__name__, exc),
                    "checked": False,
                    "faults": [],
                }
            report["cycles"].append(record)
            rf_utils.write_report(report, REPORT_PATH)
            print(
                "[toggle] cycle {} {} side {}{}: links {} ({} s), faults {}, "
                "jesd irqs {}".format(
                    index,
                    method,
                    side,
                    " in flight" if in_flight else "",
                    (
                        "back"
                        if record.get("links_restored")
                        else "NOT back"
                        + (
                            ", restored by a state machine restart"
                            if (record.get("recovery_fsm_restart") or {}).get(
                                "relink_s"
                            )
                            is not None
                            else ""
                        )
                    ),
                    record.get("relink_s"),
                    record.get("faults") or "none",
                    record.get("jesd_irqs_delta"),
                )
            )
            if record.get("error"):
                print("[toggle] cycle {} error: {}".format(index, record["error"]))
    finally:
        bench.restore()

    cycles = report["cycles"]
    checked = [c for c in cycles if c.get("checked")]
    faulty = [c for c in checked if c["faults"]]
    not_restored = [c["cycle"] for c in cycles if not c.get("links_restored")]
    errors = {c["cycle"]: c["error"] for c in cycles if c.get("error")}
    report["summary"] = {
        "cycles": len(cycles),
        "checked": len(checked),
        "faulty_cycles": [c["cycle"] for c in faulty],
        "links_not_restored": not_restored,
        "errors": errors,
    }
    rf_utils.write_report(report, REPORT_PATH)
    record_property("checked_cycles", len(checked))
    record_property("links_not_restored", str(not_restored))
    record_property("faulty_cycles", str(report["summary"]["faulty_cycles"]))

    assert (
        not faulty
    ), "data path faults after link toggles with the RX links in DATA: {}".format(
        {
            c["cycle"]: "{} side {}{}: {}".format(
                c["method"],
                c["side"],
                " in flight" if c["in_flight"] else "",
                c["faults"],
            )
            for c in faulty
        }
    )
    assert checked, "no toggle cycle got its RX links back to DATA: {}".format(
        {c["cycle"]: c.get("error") or c.get("links_after") for c in cycles}
    )
