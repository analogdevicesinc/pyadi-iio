"""Reset path debug probes of the ADSY1100 debug bitstream.

The debug HDL build (``DEBUG_RESET_PROBES=1``, rx_reset_probe.v in the HDL
repository) puts one probe per converter side behind the general purpose
register pair of that side's RX transport layer core:

* ``0xb8`` (read): device clock reset generator outputs, packer resets, the
  transport layer reset and valid, and two activity counters.
* ``0xbc`` (write): bit 0 holds the side's RX device clock reset generator in
  reset, bit 1 the TX one, bit 2 clears the sticky status bits.

The boards have no ``devmem``; the registers are reached through the IIO
debugfs ``direct_reg_access`` file of the side's ADC core (bit 31 of the
address selects the FPGA core). All board access goes through the labgrid
shell (``board_command``), so every command here is kept short.
"""

import os
import re
import time

PROBE_STATUS = 0x800000B8
PROBE_CONTROL = 0x800000BC
PROBE_SIGNATURE = 0xA

CONTROL_RX_RESET = 0x1
CONTROL_TX_RESET = 0x2
CONTROL_CLEAR = 0x4

SIDES = "AB"
SIDE_PATTERN = {"A": "axi-ad9084-rx*", "B": "axi-ad9084b-rx*"}

# Single status bits, (bit, name).
STATUS_BITS = (
    (0, "rx_rstgen_aresetn"),
    (1, "rx_rstgen_released"),
    (2, "rx_rstgen_interconnect_aresetn"),
    (3, "rx_rstgen_bus_struct_reset"),
    (4, "rx_rstgen_reasserted"),
    (5, "tx_rstgen_aresetn"),
    (6, "tx_rstgen_released"),
    (7, "cpack_reset"),
    (8, "upack_reset"),
    (9, "adc_rst"),
    (10, "adc_valid"),
    (11, "adc_valid_seen"),
)

_FOR_SIDE = (
    "for d in /sys/kernel/debug/iio/iio:device*; do "
    'n=$(cat "/sys/bus/iio/devices/${{d##*/}}/name" 2>/dev/null); '
    'case $n in {pattern}) r="$d/direct_reg_access"; {body};; esac; done'
)

_HEX = re.compile(r"0x[0-9a-fA-F]+")


def _side_command(side, body):
    return _FOR_SIDE.format(pattern=SIDE_PATTERN[side], body=body)


def read_command(side, samples=2, interval_s=1):
    """Shell command printing ``samples`` reads of the side's probe register."""
    steps = []
    for index in range(samples):
        if index:
            steps.append("sleep {}".format(interval_s))
        steps.append(
            'echo {:#x} > "$r"; printf "%s " "$(cat "$r")"'.format(PROBE_STATUS)
        )
    return _side_command(side, "; ".join(steps) + "; echo")


def control_command(side, *values, hold_s=0.2):
    """Shell command writing ``values`` to the control register in order."""
    writes = "; sleep {}; ".format(hold_s).join(
        'echo "{:#x} {:#x}" > "$r"'.format(PROBE_CONTROL, value) for value in values
    )
    return _side_command(side, writes + '; echo "$n: control written"')


def gray_to_binary(value):
    result = value
    shift = value >> 1
    while shift:
        result ^= shift
        shift >>= 1
    return result


def decode(value):
    """Fields of one probe status word."""
    fields = {name: (value >> bit) & 1 for bit, name in STATUS_BITS}
    fields["signature"] = (value >> 12) & 0xF
    fields["heartbeat"] = gray_to_binary((value >> 16) & 0xFF)
    fields["valid_count"] = gray_to_binary((value >> 24) & 0xFF)
    return fields


def parse_reads(output):
    """Register values from the output of :func:`read_command`."""
    return [int(token, 16) for token in _HEX.findall(output or "")]


def explain(probe):
    """One-line reading of a decoded probe, for logs and failure messages."""
    if "error" in probe:
        return "probe not readable: {}".format(probe["error"])
    if probe["signature"] != PROBE_SIGNATURE:
        return "no debug probe (signature {:#x}); not the debug bitstream".format(
            probe["signature"]
        )
    if not probe.get("heartbeat_moving", True):
        return "device clock heartbeat not moving: no device clock on this side"
    if not probe["rx_rstgen_aresetn"]:
        if probe["adc_rst"]:
            return "RX reset generator and ADC transport layer both in reset"
        if probe["cpack_reset"]:
            return (
                "RX device clock reset generator holds the packer and the offload "
                "in reset (device clock running, transport layer out of reset)"
            )
        # RESET_FROM_TPL builds: the generator no longer drives the packer or
        # the offload, so its state does not explain a dead side.
        return (
            "RX reset generator in reset but not driving the packer "
            "(RESET_FROM_TPL build); packer and transport layer out of reset"
        )
    if probe["cpack_reset"]:
        return "packer held in reset by the transport layer (adc_rst)"
    if not probe["adc_valid_seen"]:
        return "reset path released but the transport layer never asserted valid"
    if not probe.get("valid_moving", True):
        return "transport layer valid stopped"
    return "reset path released and transport layer data valid"


def read_probe(board_command, side, samples=2, interval_s=1):
    """Decoded probe of ``side``: the last read, plus whether the counters move."""
    output = board_command(read_command(side, samples, interval_s))
    values = parse_reads(output)
    if not values:
        return {"error": (output or "").strip()[:200]}
    probe = decode(values[-1])
    probe["raw"] = ["{:#010x}".format(v) for v in values]
    if len(values) > 1:
        first = decode(values[0])
        probe["heartbeat_moving"] = first["heartbeat"] != probe["heartbeat"]
        probe["valid_moving"] = first["valid_count"] != probe["valid_count"]
    probe["explanation"] = explain(probe)
    return probe


def read_probes(board_command, samples=2, interval_s=1):
    return {
        side: read_probe(board_command, side, samples, interval_s) for side in SIDES
    }


def clear_sticky(board_command, side):
    return board_command(control_command(side, CONTROL_CLEAR, 0))


def pulse_rstgen(board_command, side, which=CONTROL_RX_RESET):
    """Hold the side's reset generator(s) in reset, release, clear sticky bits."""
    return board_command(control_command(side, which, 0, CONTROL_CLEAR, 0))


# RX data offload of each side (debugfs directory of the data offload driver).
OFFLOAD_DIR = {
    "A": "/sys/kernel/debug/adi_axi_data_offload/data_offload_rx",
    "B": "/sys/kernel/debug/adi_axi_data_offload/data_offload_rx_b",
}
_OFFLOAD_STATE = (
    'echo "resetn=$(cat {d}/resetn) write=$(cat {d}/fsm_debug_state_write) '
    'read=$(cat {d}/fsm_debug_state_read)"'
)


def offload_state_command(side):
    return _OFFLOAD_STATE.format(d=OFFLOAD_DIR[side])


def offload_reset_command(side):
    """Soft reset of one side's RX data offload, then its state."""
    d = OFFLOAD_DIR[side]
    return "echo 0 > {d}/resetn; sleep 0.1; echo 1 > {d}/resetn; {state}".format(
        d=d, state=offload_state_command(side)
    )


def reset_offload(board_command, side):
    return board_command(offload_reset_command(side))


# The knob experiment, in order. A side held by its reset generator should
# not come back from the offload reset alone (the packer stays in reset), nor
# from the generator pulse alone (the run 47935555290 result: the offload
# write side stays stuck after the packer reset is released), but should come
# back when the offload is reset after the pulse.
KNOB_STEPS = (
    "offload_reset",
    "rstgen_pulse",
    "rstgen_pulse_then_offload_reset",
)
KNOB_REVIVAL_STEPS = ("rstgen_pulse", "rstgen_pulse_then_offload_reset")


def dead_sides(capture_errors):
    """Sides (``"A"``/``"B"``) that delivered no samples, from capture errors."""
    return sorted({name[0] for name in capture_errors})


def capture_status(bench):
    """Capture every RX port once. Returns ``(delivering ports, errors)``."""
    errors = {}
    captured = bench.capture(bench.rx_ports, errors=errors)
    return sorted(captured), errors


def boot_check(bench, board_command, debug_hdl, knob=True):
    """Which RX sides deliver samples, the probes, and the reset generator knob.

    With the debug bitstream, every dead side goes through :data:`KNOB_STEPS`
    with a capture after each step, stopping at the first step that revives
    it: the offload reset alone (control), the RX reset generator pulse alone,
    and the offload reset after the pulse. A side revived by a step that
    includes the pulse, and not by the offload reset alone, was held in reset
    by its generator. One healthy side also gets every step, to show they do
    not break a working side.
    """
    result = {"time": time.strftime("%Y-%m-%dT%H:%M:%S")}
    if debug_hdl and board_command is not None:
        result["probes_before_capture"] = read_probes(board_command)
    delivering, errors = capture_status(bench)
    dead = dead_sides(errors)
    result.update(
        {"rx_delivering": delivering, "rx_capture_errors": errors, "dead_sides": dead}
    )
    if not (debug_hdl and board_command is not None):
        return result
    result["probes_after_capture"] = read_probes(board_command)
    if not knob:
        return result
    healthy = [s for s in SIDES if s not in dead]
    pulsed = dead + healthy[:1]
    knob_results = {}
    for side in pulsed:
        knob_results[side] = knob_steps(bench, board_command, side, side in dead)
    result["knob"] = knob_results
    result["revived_by_knob"] = sorted(
        s for s, e in knob_results.items() if e["revived_by"] in KNOB_REVIVAL_STEPS
    )
    result["revived_by_offload_reset_alone"] = sorted(
        s for s, e in knob_results.items() if e["revived_by"] == "offload_reset"
    )
    result["broken_by_knob"] = sorted(
        s for s, e in knob_results.items() if e["broke_at"] is not None
    )
    return result


def knob_steps(bench, board_command, side, dead_before):
    """Run :data:`KNOB_STEPS` on one side, capturing every RX port after each."""
    entry = {
        "dead_before": dead_before,
        "offload_state_before": board_command(offload_state_command(side)),
        "steps": [],
        "revived_by": None,
        "broke_at": None,
    }
    dead = dead_before
    for step in KNOB_STEPS:
        record = {"step": step}
        if step == "offload_reset":
            record["output"] = reset_offload(board_command, side)
        elif step == "rstgen_pulse":
            record["output"] = pulse_rstgen(board_command, side)
            record["probe_after_pulse"] = read_probe(board_command, side)
            record["offload_state"] = board_command(offload_state_command(side))
        else:
            record["output"] = pulse_rstgen(board_command, side)
            record["offload_reset"] = reset_offload(board_command, side)
        _, errors = capture_status(bench)
        record["dead_after"] = side in dead_sides(errors)
        record["probe_after_capture"] = read_probe(board_command, side, samples=1)
        entry["steps"].append(record)
        if dead and not record["dead_after"]:
            entry["revived_by"] = step
            dead = False
            break  # revived: the later steps would only muddy which one did it
        if not dead_before and record["dead_after"] and entry["broke_at"] is None:
            entry["broke_at"] = step
        dead = record["dead_after"]
    entry["dead_after"] = dead
    return entry


def summarize(result):
    """Short text summary of one :func:`boot_check` result."""
    parts = ["dead: {}".format(",".join(result["dead_sides"]) or "none")]
    for key in ("probes_before_capture", "probes_after_capture"):
        for side, probe in (result.get(key) or {}).items():
            if side in result["dead_sides"]:
                text = probe.get("explanation")
                if text == "reset path released and transport layer data valid":
                    text += " (side dead: the stall is after the transport layer)"
                parts.append("{} {}: {}".format(side, key, text))
    if "knob" in result:
        parts.append(
            "knob revived: {}; offload reset alone revived: {}; knob broke: {}".format(
                ",".join(
                    "{} ({})".format(s, result["knob"][s]["revived_by"])
                    for s in result["revived_by_knob"]
                )
                or "none",
                ",".join(result.get("revived_by_offload_reset_alone", [])) or "none",
                ",".join(result["broken_by_knob"]) or "none",
            )
        )
    return "; ".join(parts)


LINK_STATUS_COMMAND = 'for f in /sys/bus/platform/devices/*jesd204*/status; do echo "== $f"; cat "$f"; done'
# Kernel messages of the transceiver / JESD bring-up (dev_dbg included: the debug
# kernel enables it in these drivers), short enough for the 30 s shell timeout.
LINK_DEBUG_LOG_COMMAND = (
    "dmesg | grep -iE 'adxcvr|jesd204|qpll|cpll|xcvr|ad9088' "
    "| grep -v transition | cut -c1-160 | tail -n 80"
)
# Board state for an RX link that is not in DATA (the revB1 WAIT_BS drop): is
# it the AD9084 transmitter (JTX status), the FPGA receive side (lane info,
# transceiver status) or SYSREF (link status SYSREF flags, ADF4030)? Each
# entry is one short shell command (the labgrid shell times out after 30 s).
_IIO_DEBUGFS = (
    "for d in /sys/kernel/debug/iio/iio:device*; do "
    'n=$(cat "/sys/bus/iio/devices/${{d##*/}}/name" 2>/dev/null); '
    'case $n in {pattern}) echo "== $n"; {body};; esac; done'
)
ADXCVR_REGISTERS = (0x10, 0x14, 0x18, 0x20, 0x24)
ADF4030_REGISTER_COUNT = 0xA0
LINK_DROP_COMMANDS = {
    "jesd_status": (
        'for f in /sys/bus/platform/devices/*axi-jesd204*/status; do echo "== $f"; '
        'cat "$f"; done'
    ),
    "jesd_rx_lanes": (
        "for f in /sys/bus/platform/devices/*axi-jesd204-rx*/lane*_info; do "
        'echo "== $f"; cat "$f" 2>&1; done'
    ),
    "xcvr_rx": (
        "for d in /sys/bus/platform/devices/*adxcvr-rx*; do for r in {regs}; do "
        'echo "axi $r" > "$d/reg_access"; echo "${{d##*/}} $r=$(cat "$d/reg_access")"; '
        "done; done"
    ).format(regs=" ".join("0x%02x" % r for r in ADXCVR_REGISTERS)),
    "ad9084_jesd_status": _IIO_DEBUGFS.format(
        pattern="axi-ad9084-rx-hpc", body='cat "$d/status" 2>&1'
    ),
    "adf4030_status": _IIO_DEBUGFS.format(
        pattern="adf4030", body='cat "$d/status" 2>&1'
    ),
    "adf4030_registers": _IIO_DEBUGFS.format(
        pattern="adf4030",
        body=(
            'r="$d/direct_reg_access"; i=0; while [ $i -lt {count} ]; do '
            'echo $i > "$r"; printf "%02x=%s " $i "$(cat "$r")"; i=$((i+1)); '
            "done; echo"
        ).format(count=ADF4030_REGISTER_COUNT),
    ),
    "sysref_kernel_log": (
        "dmesg | grep -iE 'ad9088|adf4030|bsync|sysref|mcs|jesd204-rx|adxcvr-rx' "
        "| grep -v transition | cut -c1-200 | tail -n 150"
    ),
}


def _run_commands(board_command, commands):
    state = {}
    for name, command in commands.items():
        try:
            state[name] = board_command(command)
        except Exception as exc:  # one failed read must not lose the others
            state[name] = "{}: {}".format(type(exc).__name__, exc)
    return state


def link_drop_state(board_command):
    """Output of every :data:`LINK_DROP_COMMANDS` entry; errors become text."""
    return _run_commands(board_command, LINK_DROP_COMMANDS)


# ADF4030 (SYSREF / BSYNC clock) state, read on every boot of the boot loop:
# on revB1 the drop to WAIT_BS came with the ADF4030 PLL unlocked and a TDC
# error, but so did one boot whose links stayed in DATA. Reading it on every
# boot, right after the boot and again after the boot's checks, shows whether
# an unlocked PLL goes with the drop or with every revB1 boot, and whether it
# unlocks later. (The ADF4030 sits behind the FPGA, so there is nothing to
# read before SelectMAP.) The kernel lines are this boot's alignment tries,
# BSYNC delay and MCS calibration result (dmesg starts empty on every boot),
# plus the lock sampler and relock lines of the debug kernel's ADF4030 patch.
ADF4030_STATE_COMMANDS = {
    "adf4030_status": LINK_DROP_COMMANDS["adf4030_status"],
    "adf4030_registers": LINK_DROP_COMMANDS["adf4030_registers"],
    # MCS Initcal / Apollo API / "Failed to" / ad9088-dbg: whether this boot's
    # multi-chip sync completed, and the BSYNC delta-t inputs of the 0006 patch
    "sysref_kernel_lines": (
        "dmesg | grep -E 'try 4|BSYNC path delay|delta_t[01]|init_err_codes|"
        "mcs_cal_init_run|MCS Initcal|Apollo API call|Failed to|"
        "SYSREF_PHASE = .*TRY0|adf4030-dbg|ad9088-dbg' | cut -c1-200 "
        "| tail -n 120"
    ),
    # AD9084 MCS tracking calibration of the ADF4382 delay: whether tracking
    # locked (track_lock) and where it left the delay (coarse / fine,
    # end-of-range flags). With the wrong DELADJ / DELSTR GPIOs (driver
    # defaults 16 / 15, ADSY1100 wires 29 / 30) the firmware runs the delay to
    # the end of its range and never locks. The read takes about 6 s.
    "mcs_track_status": _IIO_DEBUGFS.format(
        pattern="axi-ad9084-rx-hpc", body='cat "$d/mcs_track_status" 2>&1'
    ),
}

MCS_TRACK_FIELDS = (
    "track_lock[0]",
    "track_lock[1]",
    "track_state[0]",
    "track_state[1]",
    "foreground_done",
    "adf4382_specific_status[0].current_coarse_value",
    "adf4382_specific_status[0].current_fine_value",
    "adf4382_specific_status[0].EOR_POS",
    "adf4382_specific_status[0].EOR_NEG",
    "adf4382_specific_status[0].EOR_Coarse",
)


def parse_mcs_track_status(text):
    """``{"track_lock[0]": 1, ...}`` for :data:`MCS_TRACK_FIELDS` found in the
    ``mcs_track_status`` debugfs text (``name: value.`` lines)."""
    fields = {}
    for line in (text or "").splitlines():
        key, sep, value = line.partition(":")
        key = key.strip()
        if sep and key in MCS_TRACK_FIELDS:
            try:
                fields[key] = int(value.strip().rstrip("."))
            except ValueError:
                pass
    return fields

SYSREF_PHASE_RE = re.compile(r"SYSREF_PHASE = (-?\d+) \(TRY0\)")


def parse_adf4030_status(text):
    """``{"PLL Status": "Locked", ...}`` from the ADF4030 debugfs status."""
    fields = {}
    for line in (text or "").splitlines():
        key, sep, value = line.partition(":")
        if sep and not key.startswith("=="):
            fields[key.strip()] = value.strip()
    return fields


def adf4030_state(board_command):
    """ADF4030 status, registers and SYSREF kernel lines, plus parsed flags.

    ``pll_locked`` / ``tdc_error`` are None when the status could not be read.
    ``align_try4_count``: auto-align runs that reached their 4th and last try
    (the driver returns success even when that one fails too).
    """
    state = _run_commands(board_command, ADF4030_STATE_COMMANDS)
    fields = parse_adf4030_status(state["adf4030_status"])
    pll = fields.get("PLL Status")
    tdc = fields.get("TDC Error")
    state["pll_locked"] = None if pll is None else pll == "Locked"
    state["tdc_error"] = None if tdc is None else tdc != "OK"
    lines = state["sysref_kernel_lines"]
    state["align_try4_count"] = lines.count("(try 4)")
    state["mcs_cal_failed"] = (
        "mcs_cal_init_run failed" in lines or "MCS Initcal Status: Failed" in lines
    )
    state["mcs_track"] = parse_mcs_track_status(state["mcs_track_status"])
    return state


def sync_state(entry):
    """Did this boot's multi-chip (SYSREF) sync complete?

    Links in DATA do not show it: run 49373791731 boot 8 kept all four links
    in DATA and both RX sides delivering, yet its MCS never finished. Judged
    from the after-checks ADF4030 read (the after-boot read can come before
    MCS has run), falling back to the after-boot one, and the link status.
    Unsynced when any of these holds: MCS init cal failed, no
    ``SYSREF_PHASE (TRY0)`` line (printed at the end of post-setup stage 4),
    ADF4030 TDC error, a JESD link reporting a SYSREF alignment error.
    ``None`` reasons are not judged (status not read).
    """
    state = entry.get("adf4030_after_checks") or entry.get("adf4030_after_boot") or {}
    lines = state.get("sysref_kernel_lines") or ""
    phases = [int(p) for p in SYSREF_PHASE_RE.findall(lines)]
    reasons = []
    if state.get("mcs_cal_failed"):
        reasons.append("MCS init cal failed")
    if not phases:
        reasons.append("no SYSREF_PHASE line")
    if state.get("tdc_error"):
        reasons.append("ADF4030 TDC error")
    align_errors = sorted(
        name
        for name, link in (entry.get("links") or {}).items()
        if link.get("sysref_align_error")
    )
    if align_errors:
        reasons.append("SYSREF alignment error: {}".format(",".join(align_errors)))
    tdc_lines = re.findall(r"adf4030-dbg: tdc ch\d+->\d+ try (\d+):", lines)
    return {
        "synced": not reasons,
        "reasons": reasons,
        "sysref_phase": phases[-1] if phases else None,
        # 0006 debug kernel: TDC measurements that were retried, and those
        # whose error survived every retry
        "tdc_retries": sum(int(t) > 0 for t in tdc_lines),
        "tdc_error_kept": lines.count("TDC error after"),
    }


# Dynamic debug for the SYSREF (BSYNC) measurement and alignment code,
# switched on before the FPGA is programmed (BootSelMap ``pre_load_commands``
# run over ssh just before ``selmap_dtbo.sh``). Needs CONFIG_DYNAMIC_DEBUG
# (the debug kernel). Always exits 0: a failed pre-load command fails the boot.
DYNDBG_CONTROL_FILES = (
    "/proc/dynamic_debug/control",
    "/sys/kernel/debug/dynamic_debug/control",
)


def dyndbg_command(files):
    """Shell command that turns on ``+pfl`` dynamic debug for ``files``."""
    writes = "; ".join("echo 'file {} +pfl' > \"$c\"".format(name) for name in files)
    return (
        'for c in {controls}; do if [ -w "$c" ]; then {writes}; '
        'echo "dynamic debug on via $c: {names}"; break; fi; done; true'
    ).format(
        controls=" ".join(DYNDBG_CONTROL_FILES), writes=writes, names=" ".join(files)
    )


# ADF4030 align experiment of debug kernel patch 0004: per boot, the driver's
# module parameters (built-in driver: /sys/module/adf4030/parameters) are set
# by a pre-load command, i.e. before the overlay makes the ADF4030 probe.
#   trace       time PLL_LD loss / TDC_ERR / FSM end inside every align try
#   tdc_first   + one plain TDC measurement per channel before the stage-4 align
#   skip_align  + no stage-4 align (post-setup still aligns channel 1)
# and of patch 0005 (per-channel skip, 0002 relock switch):
#   skip_ch9           stage-4 align of ch2 and ch1 only (0002 relock on)
#   skip_ch9_norelock  same, without the 0002 relock, as the production driver
#   trace_norelock     all stage-4 aligns, without the 0002 relock
# Every mode writes every parameter, so one boot's mode does not depend on the
# defaults; a parameter the kernel lacks is reported as missing.
# The same command starts a kernel log reader into ADF4030_DBG_LOG, so the
# stage-4 lines survive the dmesg ring buffer wrapping on the debug kernel.
# The log is on the ext4 root (not /run, a tmpfs, and not /boot, the FAT boot
# partition) and every kept line is followed by a sync, so a boot that hangs
# (revB1: no ssh after AD9088 startup) leaves its lines on the SD card. The
# next boot's pre-load command moves it to ADF4030_DBG_PREV_LOG, and the boot
# loop reads both; the first line of each log names the session, boot, mode
# and kernel boot_id it belongs to (adf4030_unread_logs()).
ADF4030_PARAM_DIR = "/sys/module/adf4030/parameters"
ADF4030_DBG_LOG = "/root/adf4030-dbg.log"
ADF4030_DBG_PREV_LOG = "/root/adf4030-dbg.prev.log"
ADF4030_LOG_HEADER = "adf4030-dbg-log:"
# one id per pytest session, so a log left by another CI job is not counted
ADF4030_SESSION = "{:x}-{}".format(int(time.time()), os.getpid())
# lines worth a sync: the 0002/0004 trace, the align tries, the AD9088
# startup steps and the JESD FSM, enough to place a hang (tens per boot)
ADF4030_DBG_PATTERN = (
    "adf4030-dbg|Auto-aligning|adf4030 .*(fail|error|Error)|"
    "ADI_APOLLO_STARTUP_SEQ|seq_[a-z_]+: OK|JESD204\\[0:0\\] transition|"
    "BSYNC path delay|init_err_codes|mcs_cal_init_run|MCS Initcal|SYSREF_PHASE"
)
ADF4030_MODE_TAG = "adf4030-mode:"
_ADF4030_PARAMS = (
    "dbg_align_trace",
    "dbg_tdc_first",
    "dbg_skip_align",
    "dbg_skip_align_mask",
    "dbg_relock",
)
_ADF4030_DEFAULTS = {
    "dbg_align_trace": "Y",
    "dbg_tdc_first": "N",
    "dbg_skip_align": "N",
    "dbg_skip_align_mask": "0",
    "dbg_relock": "Y",
}


def _adf4030_mode(**changes):
    values = dict(_ADF4030_DEFAULTS, **changes)
    return tuple(values[name] for name in _ADF4030_PARAMS)


# mode -> value per _ADF4030_PARAMS entry
ADF4030_MODES = {
    "trace": _adf4030_mode(),
    "tdc_first": _adf4030_mode(dbg_tdc_first="Y"),
    "skip_align": _adf4030_mode(dbg_skip_align="Y"),
    "skip_ch9": _adf4030_mode(dbg_skip_align_mask=str(1 << 9)),
    "skip_ch9_norelock": _adf4030_mode(
        dbg_skip_align_mask=str(1 << 9), dbg_relock="N"
    ),
    "trace_norelock": _adf4030_mode(dbg_relock="N"),
}


def _prev_log(log):
    return log[: -len(".log")] + ".prev.log" if log.endswith(".log") else log + ".prev"


def adf4030_mode_command(
    mode, boot=None, session=None, param_dir=ADF4030_PARAM_DIR, log=ADF4030_DBG_LOG
):
    """Pre-load shell command for one :data:`ADF4030_MODES` entry (exits 0).

    Sets the module parameters, keeps the previous boot's log as the
    ``.prev.log``, writes this boot's header and starts the log reader. The
    reader's output goes to /dev/null so the ssh command returns at once.
    """
    values = ADF4030_MODES[mode]
    # a parameter the kernel lacks (no 0005: dbg_skip_align_mask, dbg_relock)
    # is listed as missing; its value prints as "-"
    writes = "; ".join(
        'if [ -w $p/{n} ]; then echo {v} > $p/{n}; else m="$m {n}"; fi'.format(
            n=name, v=value
        )
        for name, value in zip(_ADF4030_PARAMS, values)
    )
    names = " ".join(_ADF4030_PARAMS)
    return (
        "p={dir}; m=; if [ -d $p ]; then {writes}; "
        'echo "{tag} {mode} $(for f in {names}; do cat $p/$f 2>/dev/null '
        '|| echo -; done | tr "\\n" " ")${{m:+missing:$m}}"; '
        'else echo "{tag} {mode} not set: no adf4030 parameters"; fi; '
        "if [ -f {log} ]; then mv -f {log} {prev}; fi; "
        'echo "{header} session {session} boot {boot} mode {mode} boot_id '
        '$(cat /proc/sys/kernel/random/boot_id 2>/dev/null)" > {log}; sync; '
        "setsid sh -c '(dmesg -w 2>/dev/null || cat /dev/kmsg) "
        '| grep --line-buffered -E "{pattern}" '
        '| while IFS= read -r l; do printf "%s\\n" "$l" >> {log}; sync; done\' '
        "< /dev/null > /dev/null 2>&1 & true"
    ).format(
        dir=param_dir, writes=writes, tag=ADF4030_MODE_TAG, mode=mode, names=names,
        log=log, prev=_prev_log(log), header=ADF4030_LOG_HEADER,
        session=session or ADF4030_SESSION, boot=boot if boot else 0,
        pattern=ADF4030_DBG_PATTERN,
    )


def adf4030_mode_for(modes, index):
    """Mode of boot ``index`` (1-based) from the ``--adf4030-modes`` list, cycled."""
    modes = [m.strip() for m in (modes or "").split(",") if m.strip()]
    if not modes:
        return None
    unknown = [m for m in modes if m not in ADF4030_MODES]
    if unknown:
        raise ValueError(
            "unknown --adf4030-modes {}; known: {}".format(
                unknown, sorted(ADF4030_MODES)
            )
        )
    return modes[(index - 1) % len(modes)]


def set_adf4030_mode(strategy, mode, boot=None):
    """Replace the strategy's ADF4030 mode pre-load command (None: remove it)."""
    existing = strategy.pre_load_commands or []
    if isinstance(existing, str):
        existing = [existing]
    commands = [c for c in existing if ADF4030_MODE_TAG not in c]
    if mode:
        commands.append(adf4030_mode_command(mode, boot=boot))
    strategy.pre_load_commands = commands


def reset_broken_strategy(strategy):
    """Make a latched-broken BootSelMap usable again; True if it was broken.

    The adi_lg_plugins strategies latch their first failure (``never_retry``
    stores it in ``strategy.broken``) and refuse every later transition. A boot
    that hangs (revB1: AD9088 startup stuck after SEQ_DP_CONFIG, ZynqMP gone
    from the network) is a property of that boot, not of the session: clear
    the latch and the status so the next ``transition("shell")`` starts again
    from a power cycle.
    """
    if getattr(strategy, "broken", None) is None:
        return False
    strategy.broken = None
    status = getattr(strategy, "status", None)
    if status is not None:
        strategy.status = type(status)["unknown"]
    return True


def hard_power_off(strategy):
    """Switch the board off through the strategy's power driver; True if done.

    For cleanup after a failed or latched-broken boot, where ``soft_off`` would
    first have to reach a shell (from ``unknown`` that means a full boot).
    """
    try:
        strategy.target.activate(strategy.power)
        strategy.power.off()
    except Exception as exc:  # cleanup must not mask the original failure
        print("[rf_debug] power off failed: {}: {}".format(type(exc).__name__, exc))
        return False
    print("[rf_debug] board powered off")
    return True


ADF4030_DBG_LOG_COMMAND = (
    "cut -c1-260 {} 2>/dev/null | head -n 300; grep -H . {}/dbg_* 2>/dev/null"
).format(ADF4030_DBG_LOG, ADF4030_PARAM_DIR)
ADF4030_DBG_PREV_LOG_COMMAND = "cut -c1-260 {} 2>/dev/null | head -n 300".format(
    ADF4030_DBG_PREV_LOG
)
_HEADER_RE = re.compile(
    re.escape(ADF4030_LOG_HEADER)
    + r" session (\S+) boot (\d+) mode (\S+) boot_id ?(\S*)"
)


def parse_adf4030_log_header(text):
    """Session, boot, mode and kernel boot_id from a log's first line, or None."""
    m = _HEADER_RE.match((text or "").lstrip())
    if not m:
        return None
    return {
        "session": m.group(1),
        "boot": int(m.group(2)),
        "mode": m.group(3),
        "boot_id": m.group(4),
    }


def adf4030_unread_logs(boots):
    """Logs of this session's boots that never reached a shell (hung boots).

    Each boot records its own log (``adf4030_dbg_log``) and the one before it
    (``adf4030_dbg_log_prev``). A previous log whose (session, boot, kernel
    boot_id) matches no boot's own log belongs to a boot that was never read: a
    hung loop boot, or the first attempt of a retried boot. Logs of other
    sessions (older CI jobs) are ignored.
    """
    def key(h):  # boot_id alone if the kernel gave none would merge boots
        return (h["session"], h["boot"], h["boot_id"])

    own = [parse_adf4030_log_header(b.get("adf4030_dbg_log")) for b in boots]
    own = [h for h in own if h]
    sessions = {h["session"] for h in own}
    seen = {key(h) for h in own}
    unread = []
    for b in boots:
        text = b.get("adf4030_dbg_log_prev")
        h = parse_adf4030_log_header(text)
        if not h or h["session"] not in sessions or key(h) in seen:
            continue
        seen.add(key(h))
        unread.append(dict(h, read_at_boot=b.get("boot"), log=text))
    return unread


DYNDBG_CHECK_COMMAND = (
    "grep -E 'ad9088_mcs|ad9088_jesd204_fsm|adf4030' /proc/dynamic_debug/control "
    "2>/dev/null | grep -c '=pfl'"
)


# ftrace buffer (trace_printk points of the debug kernel in axi_dmac and the
# IIO DMA buffer). Empty / missing on the production kernel.
_TRACE = "/sys/kernel/debug/tracing/trace"
TRACE_CLEAR_COMMAND = "[ -w {0} ] && echo > {0}; echo trace cleared".format(_TRACE)
TRACE_TAIL_COMMAND = "[ -r {0} ] && grep -v '^#' {0} | tail -n 120 | cut -c1-150".format(
    _TRACE
)
# Capture stall tracing (buffer stress). The "Broken pipe" refill failures are
# libiio v0's client timeout (wait_cancellable() returns -EPIPE when poll()
# times out). The kernel trace of one showed the DMA completing every block
# within 0.3 ms and nothing more until the client gave up, so these add the
# block handoff to user space: function trace of the enqueue / dequeue /
# poll entry points, the DMA residue of every completed block (a short or
# empty transfer would show here) and the dequeue result. Debug kernel only
# (CONFIG_FUNCTION_TRACER, CONFIG_KPROBE_EVENTS); each step reports its own
# failure and the command always exits 0.
_TRACEFS = "/sys/kernel/debug/tracing"
STALL_TRACE_FUNCTIONS = (
    "iio_dma_buffer_enqueue_block",
    "iio_dma_buffer_dequeue_block",
    "iio_dma_buffer_query_block",
    "iio_buffer_poll_wrapper",
    "iio_dma_buffer_disable",
)
STALL_TRACE_KPROBES = (
    "p:iio_dma_done iio_dmaengine_buffer_block_done residue=+4($arg2):u32",
    "r:iio_dequeue iio_dma_buffer_dequeue_block ret=$retval:s32",
)
STALL_TRACE_SETUP_COMMAND = (
    "T={t}; if [ ! -d $T ]; then echo 'no tracefs'; exit 0; fi; "
    "echo 4096 > $T/buffer_size_kb || echo 'buffer_size_kb failed'; "
    "echo 0 > $T/events/kprobes/enable 2>/dev/null; echo > $T/kprobe_events; "
    + " ".join(
        "echo '{}' >> $T/kprobe_events || echo 'kprobe failed: {}';".format(
            probe, probe.split()[0]
        )
        for probe in STALL_TRACE_KPROBES
    )
    + " echo 1 > $T/events/kprobes/enable || echo 'kprobe enable failed'; "
    "echo '{funcs}' > $T/set_ftrace_filter || echo 'ftrace filter failed'; "
    "echo function > $T/current_tracer || echo 'function tracer failed'; "
    'echo > $T/trace; echo "tracer=$(cat $T/current_tracer) '
    'kprobes=$(grep -c . $T/kprobe_events) filter=$(grep -c . $T/set_ftrace_filter)"; '
    "true"
).format(t=_TRACEFS, funcs=" ".join(STALL_TRACE_FUNCTIONS))
STALL_TRACE_TEARDOWN_COMMAND = (
    "T={t}; [ -d $T ] || exit 0; echo nop > $T/current_tracer; echo > "
    "$T/set_ftrace_filter; echo 0 > $T/events/kprobes/enable; echo > "
    "$T/kprobe_events; echo 'stall tracing off'; true"
).format(t=_TRACEFS)
# Taken while a capture is still waiting (STALL_SNAPSHOT_AFTER_S into it):
# where every iiod thread is blocked, the iiod TCP queues (data sitting in
# iiod's send queue means the board sent it and the client did not read it)
# and the last 200 trace lines (with nothing else running, they cover the
# whole capture).
IIOD_PORT = 30431
STALL_COMMANDS = {
    "iiod_threads": (
        'p=$(pidof iiod); for t in /proc/$p/task/*; do echo "== ${t##*/} '
        "$(cat $t/comm) state=$(awk '{print $3}' $t/stat) wchan=$(cat $t/wchan)\"; "
        "head -n 8 $t/stack 2>/dev/null; done"
    ),
    # IPv4 and IPv6 sockets of iiod (tx_queue: sent, not yet acknowledged),
    # then the board's TCP counters (RetransSegs: segments sent again)
    "iiod_tcp": (
        "for f in /proc/net/tcp /proc/net/tcp6; do "
        'awk -v f=$f \'NR==1 {{print f ": " $0}} '
        "NR>1 && ($2 ~ /:{port:04X}$/ || $3 ~ /:{port:04X}$/)' $f; done; "
        "grep '^Tcp:' /proc/net/snmp"
    ).format(port=IIOD_PORT),
    "trace": (
        "[ -r {t}/trace ] && grep -v '^#' {t}/trace | tail -n 200 | cut -c1-160"
    ).format(t=_TRACEFS),
}


def stall_state(board_command):
    """Output of every :data:`STALL_COMMANDS` entry; errors become text."""
    return _run_commands(board_command, STALL_COMMANDS)


# Link toggles (test_link_toggle.py). Fix candidate (a) (RESET_FROM_LINK)
# resets each device clock reset generator, and with it the packer, unpacker
# and data offloads, whenever its JESD link core is disabled. Two ways to
# disable a link from user space:
#
# * the AD9084 driver's jesd204_fsm_ctrl attribute: 0 rolls the JESD204 state
#   machine back (every link disabled), 1 runs the whole bring-up again (the
#   state machine's own retry path). The start can take tens of seconds, longer
#   than the 30 s labgrid shell timeout, so it runs detached and is polled.
# * the link core's LINK_DISABLE register (0xc0) through regmap debugfs: set
#   and cleared back to back, as axi_jesd204_rx_irq() does on every frame
#   alignment or lane state error interrupt. Needs a debug kernel with regmap
#   debugfs writes compiled in (registers file mode 600).
FSM_CTRL_GLOB = "/sys/bus/iio/devices/iio:device*/jesd204_fsm_ctrl"
_FSM_FILE = 'f=$(ls {} 2>/dev/null | head -n 1); '.format(FSM_CTRL_GLOB)
FSM_START_RC = "/tmp/link_toggle_fsm_start.rc"
FSM_STOP_COMMAND = _FSM_FILE + (
    'if [ -z "$f" ]; then echo "no jesd204_fsm_ctrl"; '
    'elif echo 0 > "$f"; then echo "fsm stopped: $f"; '
    'else echo "fsm stop failed"; fi'
)
# the subshell keeps the job out of the interactive shell's job table
FSM_START_COMMAND = _FSM_FILE + (
    'rm -f {rc}; if [ -z "$f" ]; then echo "no jesd204_fsm_ctrl"; else '
    '( setsid sh -c "echo 1 > $f; echo rc=\\$? > {rc}" '
    "> /dev/null 2>&1 < /dev/null & ); echo \"fsm start launched: $f\"; fi"
).format(rc=FSM_START_RC)
FSM_START_POLL_COMMAND = "cat {} 2>/dev/null || echo running".format(FSM_START_RC)
FSM_STATE_COMMAND = (
    'for a in jesd204_fsm_state jesd204_fsm_error jesd204_fsm_ctrl; do '
    'for f in /sys/bus/iio/devices/iio:device*/$a; do [ -e "$f" ] && '
    'echo "$a=$(cat "$f" 2>&1)"; done; done'
)

REGMAP_DIR = "/sys/kernel/debug/regmap"
# JESD link cores per side, by device name suffix (the regmap debugfs
# directory is the platform device name, e.g. 880a0000.axi-jesd204-rx).
LINK_CORES = {
    ("rx", "A"): "axi-jesd204-rx",
    ("rx", "B"): "axi-jesd204-rx-b",
    ("tx", "A"): "axi-jesd204-tx",
    ("tx", "B"): "axi-jesd204-tx-b",
}
LINK_DISABLE_REG = 0xC0
REGMAP_MODES_COMMAND = (
    "for r in {}/*.axi-jesd204-*/registers; do "
    '[ -e "$r" ] && stat -c "%a %n" "$r"; done'
).format(REGMAP_DIR)


def regmap_writable(output):
    """Link core names whose regmap debugfs ``registers`` file is writable."""
    names = []
    for line in (output or "").splitlines():
        mode, _, path = line.strip().partition(" ")
        if mode == "600" and path.endswith("/registers"):
            names.append(path.rstrip("/").split("/")[-2].split(".", 1)[-1])
    return sorted(names)


def link_disable_pulse_command(core):
    """Set and clear LINK_DISABLE of one link core, back to back."""
    return (
        'r=$(ls {d}/*.{core}/registers 2>/dev/null | head -n 1); '
        'if [ -z "$r" ]; then echo "no regmap for {core}"; '
        'elif echo "{reg:x} 1" > "$r" && echo "{reg:x} 0" > "$r"; '
        'then echo "{core}: link disable pulsed"; '
        'else echo "{core}: link disable write failed"; fi'
    ).format(d=REGMAP_DIR, core=core, reg=LINK_DISABLE_REG)


JESD_IRQ_COMMAND = "grep -E 'axi-jesd204' /proc/interrupts"


def parse_irq_counts(text):
    """``{device name: interrupt count over all CPUs}`` from /proc/interrupts lines."""
    counts = {}
    for line in (text or "").splitlines():
        fields = line.split()
        if len(fields) < 3 or not fields[0].endswith(":"):
            continue
        total = 0
        for field in fields[1:]:
            if not field.isdigit():
                break
            total += int(field)
        counts[fields[-1]] = total
    return counts


UPTIME_COMMAND = "cut -d' ' -f1 /proc/uptime"


def kernel_lines_since_command(uptime_s):
    """Kernel messages from ``uptime_s`` on that matter for a link toggle."""
    return (
        "dmesg | awk -v t={t} '{{s=$0; sub(/^[^[]*\\[ */, \"\", s); "
        "split(s, a, \"]\"); if (a[1] + 0 >= t) print}}' "
        "| grep -iE 'jesd|adf4030|ad9088|offload|dmac|sysref' "
        "| grep -v transition | cut -c1-160 | tail -n 60"
    ).format(t=uptime_s)


BOARD_IP_COMMAND = (
    "ip -4 -o addr show eth0 2>/dev/null | awk '{print $4}' | cut -d/ -f1"
)


def parse_link_status(text):
    """``{link device: {"enabled": bool, "status": str}}`` from the JESD status files."""
    links = {}
    current = None
    for line in (text or "").splitlines():
        line = line.strip()
        if line.startswith("== "):
            path = line[3:].strip()
            current = path.rstrip("/").split("/")[-2] if "/" in path else path
            links[current] = {"enabled": None, "status": None}
        elif current is None:
            continue
        elif line.startswith("Link is "):
            links[current]["enabled"] = line == "Link is enabled"
        elif line.startswith("Link status:"):
            links[current]["status"] = line.split(":", 1)[1].strip()
        elif line.startswith("SYSREF alignment error:"):
            links[current]["sysref_align_error"] = (
                line.split(":", 1)[1].strip() == "Yes"
            )
    return links


def rx_links(links):
    return {name: state for name, state in links.items() if "jesd204-rx" in name}


def link_up(state):
    return bool(state.get("enabled")) and state.get("status") == "DATA"


def board_uri(board_command):
    """``ip:<address>`` of the board's eth0, or None."""
    output = board_command(BOARD_IP_COMMAND) or ""
    for token in output.split():
        if token.count(".") == 3:
            return "ip:" + token
    return None


# Buffer devices adi.ad9084 needs for both sides. Without the side B ones it
# falls back to a single link and has no ``_rx2``/``_tx2`` (runs 47878944902
# and 47935555290 lost boots to "'ad9084' object has no attribute '_rx2'").
REQUIRED_IIO_DEVICES = (
    "axi-ad9084-rx-hpc",
    "axi-ad9084-tx-hpc",
    "axi-ad9084b-rx-b",
    "axi-ad9084-tx-b",
)
IIO_DEVICE_LIST_COMMAND = "cat /sys/bus/iio/devices/iio:device*/name 2>/dev/null"
IIOD_RESTART_COMMAND = "systemctl restart iiod.service; sleep 3; echo iiod restarted"


def context_devices(uri):
    """Names of the IIO devices a fresh context at ``uri`` lists."""
    import iio

    ctx = iio.Context(uri)
    try:
        return sorted(d.name or d.id for d in ctx.devices)
    finally:
        del ctx


def wait_for_iio_devices(uri, board_command=None, timeout_s=30.0):
    """Wait until a context at ``uri`` has every :data:`REQUIRED_IIO_DEVICES`.

    If they are still missing after ``timeout_s``, records what the kernel
    has (sysfs), restarts iiod once and checks again. Returns a dict with the
    context's devices, what is ``missing`` (empty when all are there) and what
    was done.
    """
    result = {"attempts": 0}
    for restart in (False, True):
        if restart:
            if board_command is None:
                break
            result["sysfs_devices"] = board_command(IIO_DEVICE_LIST_COMMAND)
            result["iiod_restart"] = board_command(IIOD_RESTART_COMMAND)
            error = wait_for_iiod(uri)
            if error:
                result["missing"] = list(REQUIRED_IIO_DEVICES)
                result["error"] = "iiod not ready after restart: {}".format(error)
                return result
        deadline = time.time() + timeout_s
        while True:
            result["attempts"] += 1
            try:
                names = context_devices(uri)
            except Exception as exc:
                names = []
                result["error"] = "{}: {}".format(type(exc).__name__, exc)
            missing = [n for n in REQUIRED_IIO_DEVICES if n not in names]
            result.update({"devices": names, "missing": missing})
            if not missing or time.time() >= deadline:
                break
            time.sleep(2.0)
        if not missing:
            result.pop("error", None)
            return result
    return result


def wait_for_iiod(uri, timeout_s=60.0):
    """Wait until iiod at ``uri`` accepts a context. Returns the last error or None."""
    import iio

    deadline = time.time() + timeout_s
    error = None
    while time.time() < deadline:
        try:
            ctx = iio.Context(uri)
            _ = ctx.name
            del ctx
            return None
        except Exception as exc:
            error = exc
            time.sleep(1.0)
    return "{}: {}".format(type(error).__name__, error)
