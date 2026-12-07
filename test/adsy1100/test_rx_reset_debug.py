"""Reset generator experiment on the ADSY1100 reset debug bitstream.

Hardware runs showed RX sides that deliver no samples from boot while their
JESD link is in DATA and their ADC core is configured. The way the data
offload storage behaves after a software reset points at the side's device
clock reset generator never releasing the packer and the offload storage.
The debug bitstream (``DEBUG_RESET_PROBES=1``) makes that reset generator
readable and lets software pulse it (``rf_debug``):

* ``test_reset_probe_readable`` proves the readout path on this boot;
* ``test_reset_generator_knob`` captures every RX side and, for each dead
  side, reads the probe, pulses the side's RX reset generator and captures
  again. A side the pulse revives was held in reset by that generator.

These run before the RF loopback module (``stage`` marker), whose teardown
diagnostics reset the offload and ADC cores of dead sides. Enabled with
``--rf-debug-hdl``.
"""

import os

import pytest

import rf_debug
import rf_utils

HERE = os.path.dirname(os.path.abspath(__file__))
REPORT_PATH = os.path.join(HERE, "boot_logs", "rx_reset_debug.json")

pytestmark = pytest.mark.stage(30)

_report = {}


def _save(key, value):
    _report[key] = value
    rf_utils.write_report(_report, REPORT_PATH)


@pytest.fixture(scope="module")
def debug_shell(request, board_command):
    if not request.config.getoption("--rf-debug-hdl"):
        pytest.skip("reset debug tests need --rf-debug-hdl (reset debug bitstream)")
    if board_command is None:
        pytest.skip("reset debug tests need the labgrid board shell")
    return board_command


def test_reset_probe_readable(debug_shell, record_property):
    probes = rf_debug.read_probes(debug_shell)
    _save("probes_at_start", probes)
    for side, probe in sorted(probes.items()):
        print(
            "[debug] side {} probe {}: {}".format(
                side, probe.get("raw"), probe.get("explanation")
            )
        )
        record_property("probe_{}".format(side), probe.get("explanation"))
    missing = sorted(
        side
        for side, probe in probes.items()
        if probe.get("signature") != rf_debug.PROBE_SIGNATURE
    )
    assert not missing, "no reset debug probe on side(s) {}: {}".format(
        ",".join(missing), {s: probes[s].get("explanation") for s in missing}
    )
    stopped = sorted(
        side for side, probe in probes.items() if not probe.get("heartbeat_moving")
    )
    assert not stopped, "device clock heartbeat not moving on side(s) {}".format(
        ",".join(stopped)
    )


def test_reset_generator_knob(debug_shell, rf_uri, record_property):
    from test_rf_loopback import Bench

    bench = Bench(rf_uri)
    try:
        result = rf_debug.boot_check(bench, debug_shell, debug_hdl=True)
    finally:
        bench.restore()
    _save("boot_check", result)
    summary = rf_debug.summarize(result)
    print("[debug] {}".format(summary))
    record_property("dead_at_boot", ",".join(result["dead_sides"]) or "none")
    record_property(
        "revived_by_knob", ",".join(result.get("revived_by_knob", [])) or "none"
    )
    record_property("summary", summary)
    assert not result.get(
        "broken_by_knob"
    ), "pulsing the RX reset generator stopped a working side: {}".format(summary)
    unrevived = [
        s for s in result["dead_sides"] if s not in result.get("revived_by_knob", [])
    ]
    assert (
        not unrevived
    ), "RX side(s) {} dead and not revived by the reset generator pulse: {}".format(
        ",".join(unrevived), summary
    )
