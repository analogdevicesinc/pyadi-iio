"""Boot the board repeatedly and record which RX sides deliver samples.

The dead RX side fault happens at boot, on roughly half of the boots, on a
side that changes from boot to boot, so a single CI run proves nothing either
way. ``--boot-repeats N`` boots the board N times in one session (the first
boot is the session's own) and records, after each boot, the JESD RX link
states and which RX sides deliver samples. With ``--rf-debug-hdl`` every boot
also gets the reset generator experiment of ``test_rx_reset_debug.py``.

The test fails if any boot left an RX side without samples (after the knob,
on the debug bitstream, a revived side still counts as dead at boot: the
statistic is what a fix has to change).
"""

import os
import time
import traceback

import pytest

import rf_debug
import rf_utils

HERE = os.path.dirname(os.path.abspath(__file__))
MAX_FAILED_BOOTS_IN_A_ROW = 2
REPORT_PATH = os.path.join(HERE, "boot_logs", "boot_repeat.json")

pytestmark = pytest.mark.stage(20)


def _one_boot(
    index, board_command, fallback_uri, debug_hdl, baseline=False, adf4030_mode=None
):
    entry = {"boot": index}
    if adf4030_mode:
        entry["adf4030_mode"] = adf4030_mode
    entry["adf4030_after_boot"] = rf_debug.adf4030_state(board_command)
    if adf4030_mode:
        # this boot's log, and the one before it: if that boot hung (or was
        # a retried first attempt), its lines are only on the SD card
        for key, command in (
            ("adf4030_dbg_log", rf_debug.ADF4030_DBG_LOG_COMMAND),
            ("adf4030_dbg_log_prev", rf_debug.ADF4030_DBG_PREV_LOG_COMMAND),
        ):
            try:
                entry[key] = board_command(command)
            except Exception as exc:  # the boot's other records still count
                entry[key] = "{}: {}".format(type(exc).__name__, exc)
    try:
        _boot_checks(entry, board_command, fallback_uri, debug_hdl, baseline)
    finally:
        # again after the checks (a minute or more later): did the PLL unlock?
        entry["adf4030_after_checks"] = rf_debug.adf4030_state(board_command)
    entry["sync"] = rf_debug.sync_state(entry)
    if not entry["sync"]["synced"]:
        # the boot's whole SYSREF / MCS story, for the boots that need it
        try:
            entry["sync_kernel_log"] = board_command(
                rf_debug.LINK_DROP_COMMANDS["sysref_kernel_log"]
            )
        except Exception as exc:  # the boot's other records still count
            entry["sync_kernel_log"] = "{}: {}".format(type(exc).__name__, exc)
    return entry


def _boot_checks(entry, board_command, fallback_uri, debug_hdl, baseline):
    from test_rf_loopback import Bench

    entry["links"] = rf_debug.parse_link_status(
        board_command(rf_debug.LINK_STATUS_COMMAND)
    )
    rx_down = [
        name
        for name, state in rf_debug.rx_links(entry["links"]).items()
        if not rf_debug.link_up(state)
    ]
    if rx_down:
        entry["link_drop_state"] = rf_debug.link_drop_state(board_command)
    elif baseline:
        # the same reads on healthy links, to compare a drop against
        entry["baseline_state"] = rf_debug.link_drop_state(board_command)
    entry["dyndbg"] = board_command(rf_debug.DYNDBG_CHECK_COMMAND)
    uri = rf_debug.board_uri(board_command) or fallback_uri
    entry["uri"] = uri
    error = rf_debug.wait_for_iiod(uri)
    if error:
        entry["error"] = "iiod not ready: {}".format(error)
        return
    devices = rf_debug.wait_for_iio_devices(uri, board_command)
    entry["iio_devices"] = devices
    if devices.get("missing"):
        entry["error"] = "IIO device(s) {} not in the context: {}".format(
            devices["missing"], devices
        )
        return
    bench = Bench(uri)
    try:
        entry.update(rf_debug.boot_check(bench, board_command, debug_hdl))
    finally:
        bench.restore()


def _adf4030_boots(boots, when):
    """Boots whose ADF4030 PLL read unlocked at ``when`` (None: not read)."""
    return [
        b["boot"]
        for b in boots
        if (b.get("adf4030_" + when) or {}).get("pll_locked") is False
    ]


def test_boot_repeat(request, board_command, rf_uri, record_property):
    repeats = request.config.getoption("--boot-repeats")
    if repeats <= 0:
        pytest.skip("boot repeat test needs --boot-repeats N")
    if board_command is None:
        pytest.skip("boot repeat test needs the labgrid board shell")
    debug_hdl = request.config.getoption("--rf-debug-hdl")
    strategy = request.getfixturevalue("strategy")
    modes = request.config.getoption("--adf4030-modes")
    report = {"repeats": repeats, "debug_hdl": debug_hdl, "boots": []}
    if modes:
        report["adf4030_modes"] = modes
    failed_in_a_row = 0
    have_baseline = False
    for index in range(1, repeats + 1):
        if failed_in_a_row >= MAX_FAILED_BOOTS_IN_A_ROW:
            report["stopped"] = "{} boots in a row failed".format(failed_in_a_row)
            break
        mode = rf_debug.adf4030_mode_for(modes, index)
        try:
            if index > 1:
                if mode:
                    rf_debug.set_adf4030_mode(strategy, mode, index)
                # an earlier hung boot latched the strategy broken: boot afresh
                if rf_debug.reset_broken_strategy(strategy):
                    print(
                        "[boot {}] strategy was broken; booting from power off".format(
                            index
                        )
                    )
                started = time.monotonic()
                strategy.transition("soft_off")
                strategy.transition("shell")
                boot_s = round(time.monotonic() - started, 1)
            else:
                boot_s = None
            entry = _one_boot(
                index,
                board_command,
                rf_uri,
                debug_hdl,
                baseline=not have_baseline,
                adf4030_mode=mode,
            )
            have_baseline = have_baseline or "baseline_state" in entry
            entry["boot_s"] = boot_s
        except Exception as exc:  # one bad boot must not lose the others
            entry = {
                "boot": index,
                "adf4030_mode": mode,
                "error": "{}: {}".format(type(exc).__name__, exc),
                "traceback": traceback.format_exc(limit=-6),
            }
        failed_in_a_row = failed_in_a_row + 1 if "error" in entry else 0
        report["boots"].append(entry)
        rf_utils.write_report(report, REPORT_PATH)
        rx_down = sorted(
            name
            for name, state in rf_debug.rx_links(entry.get("links", {})).items()
            if not rf_debug.link_up(state)
        )
        sync = entry.get("sync") or {}
        print(
            "[boot {}/{}] RX links not in DATA: {}; sync: {}; {}".format(
                index,
                repeats,
                ",".join(rx_down) or "none",
                "ok" if sync.get("synced") else ", ".join(sync.get("reasons") or ["-"]),
                entry.get("error") or rf_debug.summarize(entry),
            )
        )

    boots = report["boots"]
    failed = [b["boot"] for b in boots if b.get("error")]
    dead = {b["boot"]: b["dead_sides"] for b in boots if b.get("dead_sides")}
    report["summary"] = {
        "boots": len(boots),
        "boots_with_errors": failed,
        "boots_with_dead_side": sorted(dead),
        "dead_side_count": {
            s: sum(s in d for d in dead.values()) for s in rf_debug.SIDES
        },
        "revived_by_knob": sum(len(b.get("revived_by_knob", [])) for b in boots),
        "revived_by_offload_reset_alone": sum(
            len(b.get("revived_by_offload_reset_alone", [])) for b in boots
        ),
        "boots_with_rx_link_drop": [b["boot"] for b in boots if "link_drop_state" in b],
        "adf4030_pll_unlocked_after_boot": _adf4030_boots(boots, "after_boot"),
        "adf4030_pll_unlocked_after_checks": _adf4030_boots(boots, "after_checks"),
        "adf4030_align_try4_boots": [
            b["boot"]
            for b in boots
            if (b.get("adf4030_after_boot") or {}).get("align_try4_count")
        ],
        "mcs_cal_failed_boots": [
            b["boot"]
            for b in boots
            if (b.get("adf4030_after_boot") or {}).get("mcs_cal_failed")
            or (b.get("adf4030_after_checks") or {}).get("mcs_cal_failed")
        ],
        # links in DATA do not mean the SYSREF sync completed (rf_debug.sync_state)
        "unsynced_boots": {
            b["boot"]: b["sync"]["reasons"]
            for b in boots
            if b.get("sync") and not b["sync"]["synced"]
        },
        # boots whose MCS tracking had not locked at the after-checks read
        "mcs_track_unlocked_boots": [
            b["boot"]
            for b in boots
            if (b.get("adf4030_after_checks") or {}).get("mcs_track")
            and (b["adf4030_after_checks"]["mcs_track"].get("track_lock[0]") != 1)
        ],
        "sysref_phases": sorted(
            {(b.get("sync") or {}).get("sysref_phase") for b in boots} - {None}
        ),
        "tdc_retry_boots": [
            b["boot"] for b in boots if (b.get("sync") or {}).get("tdc_retries")
        ],
        "tdc_error_kept_boots": [
            b["boot"] for b in boots if (b.get("sync") or {}).get("tdc_error_kept")
        ],
        "adf4030_unread_logs": [
            {k: u[k] for k in ("boot", "mode", "boot_id", "read_at_boot")}
            for u in rf_debug.adf4030_unread_logs(boots)
        ],
        "adf4030_mode_boots": {
            m: [b["boot"] for b in boots if b.get("adf4030_mode") == m]
            for m in rf_debug.ADF4030_MODES
            if any(b.get("adf4030_mode") == m for b in boots)
        },
        "knob_steps_that_revived": [
            "{}{}:{}".format(b["boot"], side, knob["revived_by"])
            for b in boots
            for side, knob in sorted((b.get("knob") or {}).items())
            if knob.get("revived_by")
        ],
    }
    rf_utils.write_report(report, REPORT_PATH)
    print("[boot repeat] {}".format(report["summary"]))
    for key, value in report["summary"].items():
        record_property(key, str(value))
    assert not failed, "boot(s) {} could not be checked: {}".format(
        failed, {b["boot"]: b["error"] for b in boots if b.get("error")}
    )
    assert not dead, "{} of {} boots left an RX side without samples: {}".format(
        len(dead), len(boots), dead
    )
