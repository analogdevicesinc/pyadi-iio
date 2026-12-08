"""ADSY1100 RF loopback and basic SFDR tests.

Every test drives a tone out of one TX port and looks for it on an RX port, so
they need TX->RX loopback cables on the rig:

* ``test_rf_loopback_matrix``   one TX at a time, level seen on every RX. This
  is what shows which ports are cabled together.
* ``test_nco_tone_loopback``    tone from the AD9084's own NCO test-tone generator
* ``test_dds_tone_loopback``    tone from the FPGA DDS (skipped when the build has none)
* ``test_dma_cw_loopback``      tone played from a cyclic DMA buffer
* ``test_sfdr``                 SFDR of that DMA tone

``test_jesd_loopback`` needs no cables: it switches one side of the AD9084 into
its JESD loopback mode (``loopback3_jesd``), plays a DMA tone and checks what
comes back on the RX link. It runs last so the mode switch cannot disturb the
RF measurements above.

The carrier and tone frequencies are derived from the rates the device
reports, so the same tests run on every JESD profile.

Limits come from ``rf_limits.py``, keyed by ``--rf-config``. Without an entry
the run is report-only: values are measured, printed, attached to the JUnit
report and written to ``boot_logs/rf_report.json`` and ``images/``, but only
the captures themselves have to succeed. See ``rf_limits.py`` for calibration.

Each test writes its figures to ``images/`` under a name that ties them to the
test case in Prism: every tone test a spectrum CSV (Prism's interactive
spectrum viewer) and a PNG, the matrix test a Plotly figure JSON and a PNG.

The board is booted once per session by the ``board`` fixture in
``conftest.py``; this module shares that boot with the smoke and IIO
attribute tests. The IIO attribute tests are marked ``run_last`` and run after
this module, because their sweep can leave the device in an unusable state.
"""
import collections
import contextlib
import os
import time

import numpy as np
import pytest
import rf_debug
import rf_utils

HERE = os.path.dirname(os.path.abspath(__file__))
IMAGE_DIR = os.path.join(HERE, "images")
REPORT_PATH = os.path.join(HERE, "boot_logs", "rf_report.json")

N = 2 ** 14  # samples per capture and per DMA tone period
TONE_SCALE = 0.5  # stimulus amplitude relative to full scale
TONE_FRACTION = 0.1  # baseband tone offset as a fraction of the sample rate
SETTLE_S = 0.5  # wait after changing a stimulus
FLUSH = 3  # buffers read per capture; the last one is kept

# Largest layout the tests are parametrised for; ports a build does not have skip.
PORT_NAMES = [side + str(index) for side in "AB" for index in range(4)]

# name:   side + index within the side, e.g. "A0"
# buffer: 1 = rx()/tx() device, 2 = rx2()/tx2() device
# index:  complex channel index within that buffer
# ctrl:   channel id on the control device holding this port's NCO attributes
Port = collections.namedtuple("Port", "name buffer index ctrl output")

JESD_LOOPBACK = "loopback3_jesd"  # value of the per-side "loopback" attribute

_RX_NCO_ATTRS = ["main_nco_frequency", "channel_nco_frequency", "loopback"]
_TX_NCO_ATTRS = [
    "main_nco_frequency",
    "channel_nco_frequency",
    "channel_nco_test_tone_en",
    "channel_nco_test_tone_scale",
    "main_nco_test_tone_en",
]


def pick_carrier(adc_frequency, dac_frequency, limits=None):
    """Main NCO frequency to test at: inside the first Nyquist zone of both converters."""
    if limits and limits.get("carrier_hz"):
        return int(limits["carrier_hz"])
    return int(min(1e9, 0.2 * adc_frequency, 0.2 * dac_frequency))


class CaptureError(RuntimeError):
    """An RX capture did not complete: the RX data path delivered no samples."""


class Bench:
    """One ``adi.ad9084`` instance plus the port bookkeeping the tests need."""

    def __init__(self, uri):
        import adi

        self.dev = adi.ad9084(uri=uri)
        self.rx_ports = self._discover_ports(output=False)
        self.tx_ports = self._discover_ports(output=True)
        self.rx_fs = float(self.dev.rx_sample_rate)
        self.tx_fs = float(self.dev.tx_sample_rate)
        self.adc_frequency = float(self.dev.adc_frequency)
        self.dac_frequency = float(self.dev.dac_frequency)
        self._saved = self._snapshot()

    # -- ports -------------------------------------------------------------

    def _discover_ports(self, output):
        dev = self.dev
        # Without the side B devices adi.ad9084 has no _rx2/_tx2; its side B
        # name lists then must not be used (they are not this context's).
        has_b = hasattr(dev, "_tx2" if output else "_rx2")
        if output:
            buffers = [dev._tx_channel_names, dev._tx2_channel_names if has_b else []]
        else:
            buffers = [dev._rx_channel_names, dev._rx2_channel_names if has_b else []]
        counts = [len(names) // 2 for names in buffers]
        ports = []
        per_side = collections.Counter()
        for buffer_number, count in enumerate(counts, start=1):
            for index in range(count):
                # The control device numbers its channels across both links:
                # buffer 1's channels first, then buffer 2's.
                ctrl_index = index if buffer_number == 1 else counts[0] + index
                ctrl = "voltage{}_i".format(ctrl_index)
                side = "A" if buffer_number == 1 else "B"
                channel = dev._ctrl.find_channel(ctrl, output)
                if channel is None:
                    ctrl = None
                elif "label" in channel.attrs:
                    # e.g. "Side-B:FDDC0->CDDC0->ADC0"
                    label = channel.attrs["label"].value
                    if label.startswith("Side-") and len(label) > 5:
                        side = label[5]
                name = "{}{}".format(side, per_side[side])
                per_side[side] += 1
                ports.append(Port(name, buffer_number, index, ctrl, output))
        return ports

    def rx_port(self, name):
        return next((p for p in self.rx_ports if p.name == name), None)

    def tx_port(self, name):
        return next((p for p in self.tx_ports if p.name == name), None)

    def has_dds(self, port):
        names = (
            self.dev._dds_channel_names
            if port.buffer == 1
            else self.dev._dds2_channel_names
        )
        return len(names) > 0

    # -- NCO attributes ----------------------------------------------------

    def _get(self, port, attr):
        return self.dev._get_iio_attr(port.ctrl, attr, port.output)

    def _set(self, port, attr, value):
        self.dev._set_iio_attr(port.ctrl, attr, port.output, value)

    def _snapshot(self):
        saved = []
        for ports, attrs in ((self.rx_ports, _RX_NCO_ATTRS), (self.tx_ports, _TX_NCO_ATTRS)):
            for port in ports:
                if port.ctrl is None:
                    continue
                channel = self.dev._ctrl.find_channel(port.ctrl, port.output)
                for attr in attrs:
                    if attr not in channel.attrs:  # not on this build
                        continue
                    try:
                        value = self.dev._get_iio_attr_str(port.ctrl, attr, port.output)
                    except Exception as exc:
                        print("[rf] cannot read {} {}: {}".format(port.name, attr, exc))
                        continue
                    saved.append((port, attr, value))
        return saved

    def configure(self, carrier_hz):
        """Put every RX and TX on the same carrier with tones and fine NCOs off.

        Returns ``{"<port> <attr>": error}`` for writes the device rejected
        instead of raising, so one unsupported attribute does not cost the
        whole run its measurements. Expected tone frequencies are computed
        from NCO readbacks, so they stay right even then.
        """
        errors = {}

        def write(port, attr, value):
            try:
                self._set(port, attr, value)
            except Exception as exc:
                key = "{} {} {}".format("tx" if port.output else "rx", port.name, attr)
                errors[key] = "{}: {}".format(type(exc).__name__, exc)

        for port in self.tx_ports:
            if port.ctrl is None:
                continue
            write(port, "channel_nco_test_tone_en", 0)
            write(port, "main_nco_test_tone_en", 0)
            write(port, "channel_nco_frequency", 0)
            write(port, "main_nco_frequency", int(carrier_hz))
        for port in self.rx_ports:
            if port.ctrl is None:
                continue
            write(port, "channel_nco_frequency", 0)
            write(port, "main_nco_frequency", int(carrier_hz))
        return errors

    def restore(self):
        """Stop every stimulus and put the NCO attributes back as found."""
        for prefix in ("tx", "tx2", "rx", "rx2"):
            destroy = getattr(self.dev, prefix + "_destroy_buffer", None)
            if destroy is not None:
                with contextlib.suppress(Exception):
                    destroy()
        with contextlib.suppress(Exception):
            self._dds_off(1)
        with contextlib.suppress(Exception):
            self._dds_off(2)
        for port, attr, value in self._saved:
            try:
                # Skip untouched attributes: some writes (loopback) re-run a
                # sync sequence on the device even when the value is unchanged.
                if self.dev._get_iio_attr_str(port.ctrl, attr, port.output) == value:
                    continue
                self._set(port, attr, value)
            except Exception as exc:
                print("[rf] cannot restore {} {}: {}".format(port.name, attr, exc))

    def nco_frequency(self, port):
        """Total NCO frequency (main + channel) currently set on ``port``, in Hz."""
        if port.ctrl is None:
            return 0.0
        return float(self._get(port, "main_nco_frequency")) + float(
            self._get(port, "channel_nco_frequency")
        )

    def expected_offset(self, tx, rx):
        """Baseband frequency at ``rx`` of an unmodulated carrier from ``tx``."""
        return self.nco_frequency(tx) - self.nco_frequency(rx)

    # -- JESD loopback -----------------------------------------------------

    def side_rx_port(self, tx):
        """An RX port on the same side as ``tx``: the side's loopback control."""
        return next(
            (p for p in self.rx_ports if p.name[0] == tx.name[0] and p.ctrl), None
        )

    def loopback_modes(self, rx):
        """Loopback modes the driver offers on ``rx``'s side ([] if none)."""
        channel = self.dev._ctrl.find_channel(rx.ctrl, False)
        if channel is None or "loopback" not in channel.attrs:
            return []
        if "loopback_available" not in channel.attrs:
            return []
        return channel.attrs["loopback_available"].value.split()

    @contextlib.contextmanager
    def jesd_loopback(self, rx):
        """Put the side ``rx`` is on into JESD loopback for the duration."""
        previous = self.dev._get_iio_attr_str(rx.ctrl, "loopback", False)
        self._set(rx, "loopback", JESD_LOOPBACK)
        try:
            time.sleep(SETTLE_S)
            yield
        finally:
            self._set(rx, "loopback", previous)
            time.sleep(SETTLE_S)

    # -- stimuli -----------------------------------------------------------

    def _dds_off(self, buffer_number):
        if buffer_number == 1:
            self.dev.disable_dds()
        elif getattr(self.dev, "_tx2", None) is not None:
            self.dev._tx2.disable_dds()

    def _tx_prefix(self, port):
        return "tx" if port.buffer == 1 else "tx2"

    @contextlib.contextmanager
    def nco_tone(self, tx, offset_hz, scale=TONE_SCALE):
        """Chip NCO test tone on ``tx``, ``offset_hz`` above the carrier."""
        self._set(tx, "channel_nco_frequency", int(offset_hz))
        self._set(tx, "channel_nco_test_tone_scale", float(scale))
        self._set(tx, "channel_nco_test_tone_en", 1)
        try:
            time.sleep(SETTLE_S)
            yield
        finally:
            self._set(tx, "channel_nco_test_tone_en", 0)
            self._set(tx, "channel_nco_frequency", 0)

    @contextlib.contextmanager
    def dds_tone(self, tx, freq_hz, scale=TONE_SCALE):
        """FPGA DDS single tone on ``tx`` at baseband frequency ``freq_hz``."""
        getattr(self.dev, self._tx_prefix(tx) + "_destroy_buffer")()
        single_tone = (
            self.dev.dds_single_tone if tx.buffer == 1 else self.dev.dds2_single_tone
        )
        single_tone(int(freq_hz), scale, channel=tx.index)
        try:
            time.sleep(SETTLE_S)
            yield
        finally:
            self._dds_off(tx.buffer)

    @contextlib.contextmanager
    def dma_tone(self, tx, freq_hz, scale=TONE_SCALE):
        """Cyclic DMA buffer holding one tone on ``tx`` at baseband ``freq_hz``."""
        prefix = self._tx_prefix(tx)
        t = np.arange(N) / self.tx_fs
        iq = scale * rf_utils.FULL_SCALE * np.exp(2j * np.pi * freq_hz * t)
        getattr(self.dev, prefix + "_destroy_buffer")()
        setattr(self.dev, prefix + "_cyclic_buffer", True)
        setattr(self.dev, prefix + "_enabled_channels", [tx.index])
        try:
            (self.dev.tx if tx.buffer == 1 else self.dev.tx2)(iq)
            time.sleep(SETTLE_S)
            yield
        finally:
            getattr(self.dev, prefix + "_destroy_buffer")()

    # -- capture -----------------------------------------------------------

    def capture(self, ports, errors=None):
        """Capture ``N`` samples from each RX port. Returns ``{port name: samples}``.

        The two sides are separate captures. A side that delivers no samples
        raises :class:`CaptureError`, unless a dict is passed as ``errors``:
        then the failure is noted there under each port name, those ports are
        left out of the result and the other side is still captured.
        """
        captured = {}
        for buffer_number in (1, 2):
            group = sorted(
                (p for p in ports if p.buffer == buffer_number), key=lambda p: p.index
            )
            if not group:
                continue
            prefix = "rx" if buffer_number == 1 else "rx2"
            getattr(self.dev, prefix + "_destroy_buffer")()
            setattr(self.dev, prefix + "_enabled_channels", [p.index for p in group])
            setattr(self.dev, prefix + "_buffer_size", N)
            read = self.dev.rx if buffer_number == 1 else self.dev.rx2
            error = None
            try:
                for _ in range(FLUSH):
                    data = read()
            except OSError as exc:
                error = "{}: {}".format(type(exc).__name__, exc)
            finally:
                getattr(self.dev, prefix + "_destroy_buffer")()
            if error is not None:
                # Raised here and not from the handler: the original traceback
                # holds the libiio buffer, which would stay open on the device
                # and make the next capture fail with "Device or resource busy".
                message = "no samples from RX port(s) {} (side {} capture, {} samples): {}".format(
                    ", ".join(p.name for p in group), group[0].name[0], N, error
                )
                if errors is None:
                    raise CaptureError(message)
                errors.update({p.name: message for p in group})
                continue
            if len(group) == 1:
                data = [data]
            for port, samples in zip(group, data):
                captured[port.name] = np.asarray(samples)
        return captured


class Run:
    """State shared by the tests of one run: limits, results and the report."""

    def __init__(self, bench, config, limits):
        self.bench = bench
        self.config = config or "unknown"
        self.limits = limits
        self.carrier_hz = pick_carrier(bench.adc_frequency, bench.dac_frequency, limits)
        self.matrix_pairs = {}
        self.report = {
            "config": self.config,
            "mode": "enforced" if limits is not None else "report-only",
            "limits": limits,
            "device": {
                "rx_sample_rate": bench.rx_fs,
                "tx_sample_rate": bench.tx_fs,
                "adc_frequency": bench.adc_frequency,
                "dac_frequency": bench.dac_frequency,
                "carrier_hz": self.carrier_hz,
                "rx_ports": [p._asdict() for p in bench.rx_ports],
                "tx_ports": [p._asdict() for p in bench.tx_ports],
                "dds": {p.name: bench.has_dds(p) for p in bench.tx_ports},
            },
            "tests": {},
        }

    @property
    def enforced(self):
        return self.limits is not None

    def save(self):
        rf_utils.write_report(self.report, REPORT_PATH)

    def artifact_path(self, request, label, ext):
        """Path in ``images/`` for a plot or figure of the running test.

        The file name ties the file to this test case when the run is uploaded
        to Prism (see ``rf_utils.prism_artifact_name``).
        """
        try:
            suite = request.config.getini("junit_suite_name")
        except (ValueError, KeyError):
            suite = "pytest"
        name = rf_utils.prism_artifact_name(suite, request.node.name, label, ext)
        return os.path.join(IMAGE_DIR, name)

    def limit_pairs(self):
        return dict(self.limits.get("pairs", [])) if self.enforced else {}

    def jesd_pairs(self):
        return dict(self.limits.get("jesd_pairs", [])) if self.enforced else {}

    def peak_floor(self, kind):
        floor = self.limits["peak_min_dbfs"]
        return floor[kind] if isinstance(floor, dict) else floor

    def target(self, tx_name):
        """Return ``(tx, rx)`` ports to test for ``tx_name``, or skip the test."""
        bench = self.bench
        tx = bench.tx_port(tx_name)
        if tx is None:
            pytest.skip("this build has no TX port {}".format(tx_name))
        if tx.ctrl is None:
            pytest.skip("no control channel found for TX port {}".format(tx_name))
        if self.enforced:
            rx_name = self.limit_pairs().get(tx_name)
            if rx_name is None:
                pytest.skip(
                    "TX {} has no loopback cable on {}".format(tx_name, self.config)
                )
            rx = bench.rx_port(rx_name)
            assert rx is not None, "rf_limits names RX {} but the build has {}".format(
                rx_name, [p.name for p in bench.rx_ports]
            )
            return tx, rx
        # Report-only: measure wherever the matrix saw this TX best, falling
        # back to the same-named RX port.
        rx = bench.rx_port(self.matrix_pairs.get(tx_name) or tx_name)
        if rx is None and bench.rx_ports:
            rx = bench.rx_ports[0]
        if rx is None:
            pytest.skip("this build has no RX ports")
        return tx, rx


@pytest.fixture(scope="module")
def bench(rf_uri):
    instance = Bench(rf_uri)
    yield instance
    instance.restore()


# Read-only views of the RX data path on the board, from the JESD link down to
# the DMA: link layer, the data offload FIFO between the link and the DMA, the
# DMA and JESD interrupt counts and the registers of the ADC cores.
BOARD_STATE_COMMANDS = {
    "link_status": (
        'for f in /sys/bus/platform/devices/*jesd204*/status; do echo "== $f"; cat "$f"; done'
    ),
    "data_offload": (
        "for d in /sys/kernel/debug/adi*offload*/*/; do "
        'echo "== $d"; '
        "for f in synthesis_tx_rxn resetn control_bypass control_oneshot sync_config "
        "transfer_length phy_calib_complete fsm_debug_state_write fsm_debug_state_read; do "
        'echo "$f=$(cat "$d$f" 2>&1)"; done; done'
    ),
    "interrupts": "grep -E '88[0-9a-f]+\\.(dma|axi-jesd)' /proc/interrupts",
    # ADC transport-layer core of each RX side, through the IIO debugfs register
    # window (bit 31 selects the FPGA core): reset, control, measured clock,
    # status, then control and status of the first four converters.
    "adc_core_registers": (
        "for d in /sys/kernel/debug/iio/iio:device*; do "
        'n=$(cat "/sys/bus/iio/devices/${d##*/}/name" 2>/dev/null); '
        "case $n in axi-ad9084*rx*) "
        'echo "== $n"; '
        "for o in 040 044 048 054 058 05c 068 400 404 440 444 480 484 4c0 4c4; do "
        'echo "0x80000$o" > "$d/direct_reg_access"; '
        'echo "0x$o=$(cat "$d/direct_reg_access" 2>&1)"; done;; esac; done'
    ),
}
# Driver messages of the boot, without the routine JESD state machine transitions.
KERNEL_LOG_COMMAND = (
    "dmesg | grep -iE 'ad908|jesd|dma|offload|cf_axi|adxcvr|sysref' "
    "| grep -v transition | cut -c1-160 | tail -n 60"
)
# The steps below only run as last diagnostics on an RX side that is already
# dead. They act on the RX data offloads (synthesis_tx_rxn is 0 on an RX one).
_RX_OFFLOADS = (
    "for d in /sys/kernel/debug/adi*offload*/*/; do "
    'if [ "$(cat "${d}synthesis_tx_rxn" 2>/dev/null)" = 0 ]; then '
)
RX_OFFLOAD_STATE_COMMAND = _RX_OFFLOADS + (
    'echo "$d resetn=$(cat "${d}resetn") write=$(cat "${d}fsm_debug_state_write") '
    'read=$(cat "${d}fsm_debug_state_read")"; fi; done'
)
RX_OFFLOAD_RESET_STEPS = (
    ("hold in reset", _RX_OFFLOADS + 'echo 0 > "${d}resetn"; fi; done'),
    ("release reset", _RX_OFFLOADS + 'echo 1 > "${d}resetn"; fi; done'),
)
# Pulse the reset of the ADC transport-layer core of one RX side (register
# 0x40 through the IIO debugfs register window), restoring the value it had.
# The same reset also clears the channel packer behind the core.
ADC_CORE_NAME_PATTERN = {"A": "axi-ad9084-rx*", "B": "axi-ad9084b-rx*"}
ADC_CORE_RESET_COMMAND = (
    "for d in /sys/kernel/debug/iio/iio:device*; do "
    'n=$(cat "/sys/bus/iio/devices/${{d##*/}}/name" 2>/dev/null); '
    "case $n in {pattern}) "
    'r="$d/direct_reg_access"; echo 0x80000040 > "$r"; v=$(cat "$r"); '
    'echo "0x80000040 0x0" > "$r"; echo "0x80000040 $v" > "$r"; '
    'echo "$n: reset pulsed, register 0x40 restored to $v";; esac; done'
)


def _board_run(board_command, command):
    try:
        return board_command(command)
    except Exception as exc:  # diagnostics must not cost the run its results
        return "{}: {}".format(type(exc).__name__, exc)


def _board_state(board_command):
    """Output of every ``BOARD_STATE_COMMANDS`` entry, or {} without a board shell."""
    if board_command is None:
        return {}
    return {
        name: _board_run(board_command, command)
        for name, command in BOARD_STATE_COMMANDS.items()
    }


def _print_board_state(when, state):
    for name, text in state.items():
        print("[rf] {} {}:\n{}".format(name, when, text))


def _snapshot(run, board_command, when):
    """Record whether each RX side delivers samples, and the board's RX data path state.

    Taken before the tests touch the device, after the ports are configured
    and at the end, so an RX side that stops delivering samples can be dated:
    dead since boot, or stopped by something the tests did.
    """
    bench = run.bench
    errors = {}
    captured = bench.capture(bench.rx_ports, errors=errors)
    entry = {
        "when": when,
        "rx_delivering": sorted(captured),
        "rx_capture_errors": errors,
        "board": _board_state(board_command),
    }
    run.report.setdefault("snapshots", []).append(entry)
    run.save()
    print(
        "[rf] {}: RX delivering samples: {}; not delivering: {}".format(
            when, entry["rx_delivering"] or "none", sorted(errors) or "none"
        )
    )
    if errors:
        _print_board_state(when, entry["board"])
    return entry


def _try_rx_offload_reset(run, board_command):
    """Does resetting the RX data offloads revive a dead side?

    The offload state is read while the reset is held and again after it is
    released, before any capture: a write side that does not return to idle is
    not being clocked or reset. Returns the snapshot taken afterwards.
    """
    steps = []
    for name, command in RX_OFFLOAD_RESET_STEPS:
        output = _board_run(board_command, command)
        state = _board_run(board_command, RX_OFFLOAD_STATE_COMMAND)
        steps.append({"step": name, "output": output, "offload_state": state})
        print("[rf] RX data offload, {}:\n{}".format(name, state))
    entry = _snapshot(run, board_command, "after RX data offload reset")
    entry["offload_reset_steps"] = steps
    run.save()
    return entry


def _try_adc_core_reset(run, board_command, dead_ports):
    """Does resetting the ADC core and channel packer of a dead side revive it?"""
    outputs = {}
    for side in sorted({name[0] for name in dead_ports}):
        pattern = ADC_CORE_NAME_PATTERN.get(side)
        if pattern is None:
            continue
        outputs[side] = _board_run(
            board_command, ADC_CORE_RESET_COMMAND.format(pattern=pattern)
        )
        print("[rf] ADC core reset, side {}:\n{}".format(side, outputs[side]))
    entry = _snapshot(run, board_command, "after ADC core reset")
    entry["adc_core_reset_output"] = outputs
    run.save()


def _diagnose_dead_rx(run, board_command):
    """Last diagnostic steps, only when an RX side delivers no samples at the end.

    Which reset revives the side, if any, says where the samples stop: in the
    data offload, or in the ADC core and channel packer before it.
    """
    if board_command is None:
        return
    entry = _try_rx_offload_reset(run, board_command)
    if entry["rx_capture_errors"]:
        _try_adc_core_reset(run, board_command, entry["rx_capture_errors"])


def _rx_links_down(board_command):
    """RX JESD links not enabled or not in DATA, ``{name: state}`` ({} without a shell)."""
    if board_command is None:
        return {}, {}
    links = rf_debug.rx_links(
        rf_debug.parse_link_status(_board_run(board_command, rf_debug.LINK_STATUS_COMMAND))
    )
    down = {name: state for name, state in links.items() if not rf_debug.link_up(state)}
    return links, down


@pytest.fixture(scope="module")
def rf_run(bench, rf_config, rf_limits, board_command):
    links, down = _rx_links_down(board_command)
    if links and len(down) == len(links):
        pytest.skip(
            "no RX JESD link is in DATA ({}); see test_rf_link_state".format(down)
        )
    run = Run(bench, rf_config, rf_limits)
    # The board as the boot left it, before the first capture is requested.
    run.report["board_at_start"] = _board_state(board_command)
    if board_command is not None:
        run.report["kernel_log"] = _board_run(board_command, KERNEL_LOG_COMMAND)
    _print_board_state("before the first capture", run.report["board_at_start"])
    _snapshot(run, board_command, "before RF setup")
    run.report["configure_errors"] = bench.configure(run.carrier_hz)
    _snapshot(run, board_command, "after RF setup")
    for key, error in run.report["configure_errors"].items():
        print("[rf] configure failed: {}: {}".format(key, error))
    run.report["device"]["nco_readback_hz"] = {
        "rx": {p.name: bench.nco_frequency(p) for p in bench.rx_ports},
        "tx": {p.name: bench.nco_frequency(p) for p in bench.tx_ports},
    }
    print(
        "[rf] config={} mode={} carrier={:.3f} MHz rx_fs={:.3f} MSPS tx_fs={:.3f} MSPS".format(
            run.config,
            run.report["mode"],
            run.carrier_hz / 1e6,
            bench.rx_fs / 1e6,
            bench.tx_fs / 1e6,
        )
    )
    print("[rf] rx ports: {}".format([p.name for p in bench.rx_ports]))
    print("[rf] tx ports: {}".format([p.name for p in bench.tx_ports]))
    run.save()
    yield run
    try:
        if _snapshot(run, board_command, "after RF tests")["rx_capture_errors"]:
            _diagnose_dead_rx(run, board_command)
    finally:
        run.save()


def _frequency_tolerance(expected_hz, fs):
    return max(abs(expected_hz) * 0.01, 2 * fs / N)


def _finish_tone(
    request,
    rf_run,
    record_property,
    label,
    kind,
    tx,
    rx,
    data,
    expected,
    sfdr_limit_key=None,
    extra=None,
):
    """Measure a captured tone, record it everywhere and apply limits if enforced.

    ``label`` names the result in the report and plots, ``kind`` selects the
    level floor (``peak_min_dbfs[kind]``). With ``sfdr_limit_key`` the SFDR is
    measured too and held against that entry of the limits.
    """
    bench = rf_run.bench
    result = rf_utils.tone_level(data, bench.rx_fs, expected)
    result.update(tx=tx.name, rx=rx.name, expected_hz=expected, stimulus=kind)
    if sfdr_limit_key:
        result["sfdr_dbc"] = rf_utils.measure_sfdr(data, bench.rx_fs)
    if extra:
        result.update(extra)

    title = "{} {} TX {} -> RX {}: {:.1f} dBFS @ {:.3f} MHz".format(
        rf_run.config, label, tx.name, rx.name, result["peak_dbfs"], result["peak_hz"] / 1e6
    )
    if sfdr_limit_key:
        if result["sfdr_dbc"] is None:
            title += ", no signal to take an SFDR from"
        else:
            title += ", SFDR {:.1f} dBc".format(result["sfdr_dbc"])
    print("[rf] " + title)
    # CSV: plotted by Prism as an interactive spectrum on this test's page.
    rf_utils.save_spectrum_csv(
        data, bench.rx_fs, rf_run.artifact_path(request, "spectrum", ".csv"), title=title
    )
    rf_utils.save_spectrum_png(
        data,
        bench.rx_fs,
        title,
        rf_run.artifact_path(request, "spectrum", ".png"),
        expected_hz=expected,
    )
    for key in ("peak_dbfs", "peak_hz", "freq_err_hz", "expected_hz", "sfdr_dbc"):
        if result.get(key) is not None:
            record_property("rf_" + key, round(result[key], 3))
    record_property("rf_rx", rx.name)
    rf_run.report["tests"]["{}/{}".format(label, tx.name)] = result
    rf_run.save()

    if not rf_run.enforced:
        return result

    tolerance = _frequency_tolerance(expected, bench.rx_fs)
    assert abs(result["freq_err_hz"]) <= tolerance, (
        "{} tone from TX {} expected at {:.0f} Hz on RX {}, strongest tone is at "
        "{:.0f} Hz ({:.1f} dBFS)".format(
            kind, tx.name, expected, rx.name, result["peak_hz"], result["peak_dbfs"]
        )
    )
    floor = rf_run.peak_floor(kind)
    assert result["peak_dbfs"] >= floor, (
        "{} tone from TX {} is {:.1f} dBFS on RX {}, limit is {:.1f} dBFS".format(
            kind, tx.name, result["peak_dbfs"], rx.name, floor
        )
    )
    if sfdr_limit_key:
        sfdr_min = rf_run.limits[sfdr_limit_key]
        assert result["sfdr_dbc"] is not None, (
            "{} capture from TX {} on RX {} holds no signal to take an SFDR from".format(
                label, tx.name, rx.name
            )
        )
        assert result["sfdr_dbc"] >= sfdr_min, (
            "{} SFDR from TX {} on RX {} is {:.1f} dBc, limit is {:.1f} dBc".format(
                label, tx.name, rx.name, result["sfdr_dbc"], sfdr_min
            )
        )
    return result


def _tone_test(kind, tx_name, request, rf_run, record_property, with_sfdr=False):
    """Drive one stimulus from ``tx_name``, measure it on its RX, record, enforce."""
    bench = rf_run.bench
    tx, rx = rf_run.target(tx_name)

    if kind == "nco":
        offset = int(bench.rx_fs * TONE_FRACTION)
        stimulus = bench.nco_tone(tx, offset)
        baseband = 0.0
    else:
        baseband = rf_utils.coherent_bin(
            min(bench.rx_fs, bench.tx_fs) * TONE_FRACTION, bench.tx_fs, N
        )
        if kind == "dds":
            if not bench.has_dds(tx):
                pytest.skip("this build has no FPGA DDS on TX {}".format(tx_name))
            stimulus = bench.dds_tone(tx, baseband)
        else:
            stimulus = bench.dma_tone(tx, baseband)

    with stimulus:
        expected = bench.expected_offset(tx, rx) + baseband
        data = bench.capture([rx])[rx.name]

    return _finish_tone(
        request,
        rf_run,
        record_property,
        "sfdr" if with_sfdr else kind,
        kind,
        tx,
        rx,
        data,
        expected,
        sfdr_limit_key="sfdr_min_dbc" if with_sfdr else None,
    )


def test_rf_link_state(board_command, record_property):
    """Every RX JESD link is enabled and in DATA.

    Runs first in the module, without capturing. A link that never came up
    (e.g. its transceiver PLL did not lock) otherwise shows up only as capture
    timeouts in every RF test.
    """
    if board_command is None:
        pytest.skip("JESD link state needs the labgrid board shell")
    links, down = _rx_links_down(board_command)
    record_property("rx_links", str(links))
    report = {"rx_links": links}
    if down:
        log = _board_run(board_command, rf_debug.LINK_DEBUG_LOG_COMMAND)
        print("[rf] RX link(s) down; transceiver/JESD kernel log:\n{}".format(log))
        report["kernel_log"] = log
        report["link_drop_state"] = rf_debug.link_drop_state(board_command)
        _print_board_state("at RX link drop", report["link_drop_state"])
    else:
        # the same reads on healthy links, to compare a drop against
        report["baseline_state"] = rf_debug.link_drop_state(board_command)
    report["dyndbg"] = _board_run(board_command, rf_debug.DYNDBG_CHECK_COMMAND)
    rf_utils.write_report(report, os.path.join(HERE, "boot_logs", "rx_link_debug.json"))
    assert links, "no RX JESD link status found on the board"
    assert not down, "RX JESD link(s) not in DATA: {}".format(down)


def test_rf_loopback_matrix(request, rf_run, record_property):
    """Level of each TX's NCO test tone on every RX: shows what is cabled to what."""
    bench = rf_run.bench
    assert bench.tx_ports and bench.rx_ports, "no TX or RX ports found on the device"
    offset = int(bench.rx_fs * TONE_FRACTION)

    # Reference: what every RX sees at the tone frequency with all tones off.
    # A side that delivers no samples is noted and fails the test at the end;
    # the other side is still measured.
    capture_errors = {}
    idle = bench.capture(bench.rx_ports, errors=capture_errors)
    baseline = {
        rx.name: rf_utils.tone_level(idle[rx.name], bench.rx_fs, offset)["expected_dbfs"]
        for rx in bench.rx_ports
        if rx.name in idle
    }

    matrix = {}
    errors = {}
    # TX ports without an NCO control channel (B2/B3 on the uc47 builds) cannot
    # send the test tone; the per-port tests skip them, so the matrix does too.
    no_control = sorted(tx.name for tx in bench.tx_ports if tx.ctrl is None)
    if no_control:
        print("[rf] matrix skips TX without a control channel: {}".format(no_control))
    for tx in bench.tx_ports:
        if tx.ctrl is None:
            continue
        row = {rx.name: None for rx in bench.rx_ports}
        try:
            with bench.nco_tone(tx, offset):
                expected = {
                    rx.name: bench.expected_offset(tx, rx) for rx in bench.rx_ports
                }
                data = bench.capture(bench.rx_ports, errors=capture_errors)
            for rx in bench.rx_ports:
                if rx.name in data:
                    row[rx.name] = rf_utils.tone_level(
                        data[rx.name], bench.rx_fs, expected[rx.name]
                    )["expected_dbfs"]
        except Exception as exc:  # keep going: the other rows are still useful
            errors[tx.name] = "{}: {}".format(type(exc).__name__, exc)
        matrix[tx.name] = row

    pairs = rf_utils.best_pairs(matrix, baseline=baseline)
    rf_run.matrix_pairs = {p["tx"]: p["rx"] for p in pairs if p["rx"] is not None}
    rf_run.report.update(
        matrix_dbfs=matrix,
        matrix_baseline_dbfs=baseline,
        matrix_pairs=pairs,
        matrix_errors=errors,
        matrix_skipped_no_control=no_control,
        matrix_capture_errors=capture_errors,
        matrix_tone_offset_hz=offset,
    )
    rf_run.save()
    title = "{}: NCO test tone level, TX -> RX (dBFS)".format(rf_run.config)
    # Prism draws a case's JSON as a Plotly figure only when "spectrum" is in
    # its file name.
    rf_utils.save_matrix_figure(
        matrix, title, rf_run.artifact_path(request, "spectrum_level_matrix", ".json")
    )
    rf_utils.save_matrix_png(
        matrix, title, rf_run.artifact_path(request, "level_matrix", ".png")
    )
    print("[rf] loopback matrix (dBFS), rows TX, columns RX")
    print(rf_utils.format_matrix(dict(matrix, idle=baseline)))
    for pair in pairs:
        print("[rf] pair {}".format(pair))
        record_property(
            "rf_pair_" + pair["tx"],
            "{} ({})".format(pair["rx"], "cabled" if pair["cabled"] else "not cabled"),
        )

    assert not capture_errors, "RX capture failed: {}".format(
        sorted(set(capture_errors.values()))
    )
    assert not errors, "stimulus or capture failed for TX ports: {}".format(errors)
    assert not rf_run.report["configure_errors"], (
        "could not put every port on the test carrier: {}".format(
            rf_run.report["configure_errors"]
        )
    )
    if not rf_run.enforced:
        return
    by_tx = {p["tx"]: p for p in pairs}
    floor = rf_run.peak_floor("nco")
    for tx_name, rx_name in rf_run.limit_pairs().items():
        pair = by_tx.get(tx_name)
        assert pair is not None, "TX {} is in rf_limits but not on this build".format(
            tx_name
        )
        level = matrix[tx_name].get(rx_name)
        assert rx_name in pair["coupled_rx"], (
            "TX {} should loop back to RX {} but its tone is not seen there "
            "({} dBFS, {} dBFS with the tone off); it is seen on {}".format(
                tx_name,
                rx_name,
                "no reading" if level is None else round(level, 1),
                baseline.get(rx_name) and round(baseline[rx_name], 1),
                pair["coupled_rx"] or "no RX",
            )
        )
        assert level >= floor, (
            "TX {} -> RX {} is {:.1f} dBFS, limit is {:.1f} dBFS".format(
                tx_name, rx_name, level, floor
            )
        )


@pytest.mark.parametrize("tx_name", PORT_NAMES)
def test_nco_tone_loopback(tx_name, request, rf_run, record_property):
    """AD9084 NCO test tone from one TX arrives on its RX at the right frequency and level."""
    _tone_test("nco", tx_name, request, rf_run, record_property)


@pytest.mark.parametrize("tx_name", PORT_NAMES)
def test_dds_tone_loopback(tx_name, request, rf_run, record_property):
    """FPGA DDS tone from one TX arrives on its RX at the right frequency and level."""
    _tone_test("dds", tx_name, request, rf_run, record_property)


@pytest.mark.parametrize("tx_name", PORT_NAMES)
def test_dma_cw_loopback(tx_name, request, rf_run, record_property):
    """Tone played from a cyclic DMA buffer arrives on its RX at the right frequency and level."""
    _tone_test("dma", tx_name, request, rf_run, record_property)


@pytest.mark.parametrize("tx_name", PORT_NAMES)
def test_sfdr(tx_name, request, rf_run, record_property):
    """SFDR of a half-scale DMA tone looped from one TX to its RX."""
    _tone_test("dma", tx_name, request, rf_run, record_property, with_sfdr=True)


@pytest.mark.parametrize("tx_name", PORT_NAMES)
def test_jesd_loopback(tx_name, request, rf_run, record_property):
    """DMA tone through the AD9084 JESD loopback comes back on the RX link.

    No cables involved. Every RX port is captured so the report shows where
    the looped data lands; the level, frequency and SFDR of the tone are held
    against the ``jesd`` limits.
    """
    bench = rf_run.bench
    tx = bench.tx_port(tx_name)
    if tx is None:
        pytest.skip("this build has no TX port {}".format(tx_name))
    control = bench.side_rx_port(tx)
    if control is None:
        pytest.skip("no RX control channel on the side of TX {}".format(tx_name))
    if JESD_LOOPBACK not in bench.loopback_modes(control):
        pytest.skip("driver offers no {} mode on side {}".format(JESD_LOOPBACK, tx_name[0]))
    rx = None
    if rf_run.enforced:
        rx_name = rf_run.jesd_pairs().get(tx_name)
        if rx_name is None:
            pytest.skip(
                "JESD loopback of TX {} is not enforced on {}".format(tx_name, rf_run.config)
            )
        rx = bench.rx_port(rx_name)
        assert rx is not None, "rf_limits names RX {} but the build has {}".format(
            rx_name, [p.name for p in bench.rx_ports]
        )

    baseband = rf_utils.coherent_bin(
        min(bench.rx_fs, bench.tx_fs) * TONE_FRACTION, bench.tx_fs, N
    )
    with bench.jesd_loopback(control):
        with bench.dma_tone(tx, baseband):
            expected = {
                p.name: bench.expected_offset(tx, p) + baseband for p in bench.rx_ports
            }
            # Only the RX the tone is measured on has to capture; a dead
            # side elsewhere is reported by the tests that need it.
            capture_errors = {}
            data = bench.capture(bench.rx_ports, errors=capture_errors)
    assert data, "RX capture failed: {}".format(sorted(set(capture_errors.values())))

    levels = {
        p.name: rf_utils.tone_level(data[p.name], bench.rx_fs, expected[p.name])[
            "expected_dbfs"
        ]
        for p in bench.rx_ports
        if p.name in data
    }
    print(
        "[rf] jesd loopback TX {} level on each RX (dBFS): {}".format(
            tx.name, {name: round(level, 1) for name, level in levels.items()}
        )
    )
    if rx is None:  # report-only: follow the data
        rx = bench.rx_port(max(levels, key=levels.get))
    assert rx.name in data, capture_errors[rx.name]

    _finish_tone(
        request,
        rf_run,
        record_property,
        "jesd",
        "jesd",
        tx,
        rx,
        data[rx.name],
        expected[rx.name],
        sfdr_limit_key="jesd_sfdr_min_dbc",
        extra={"levels_dbfs": levels, "capture_errors": capture_errors},
    )
