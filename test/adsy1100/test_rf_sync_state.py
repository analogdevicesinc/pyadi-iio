"""Offline tests of the boot loop's SYSREF sync check (no board, no labgrid).

The texts are cut from run 49373791731: boot 7 synced, boot 8 kept all links
in DATA but its MCS never finished.
"""

import rf_debug

LINK_STATUS = """== /sys/bus/platform/devices/88070000.axi-jesd204-rx-b/status
Link is enabled
Link status: DATA
SYSREF captured: Yes
SYSREF alignment error: {err}
== /sys/bus/platform/devices/880a0000.axi-jesd204-rx/status
Link is enabled
Link status: DATA
SYSREF captured: Yes
SYSREF alignment error: {err}
"""

STATUS = """== adf4030
REF Status:\tOK
PLL Status:\tLocked
TDC Error:\t{tdc}
Temp Align Error:\tOK
"""

GOOD_LINES = """[  132.860848] ad9088 spi6.0: Total BSYNC path delay 27061 fs
[  135.619913] ad9088 spi6.0: SYSREF_PHASE = 40 (TRY0)"""

TRACK_STATUS = """== axi-ad9084-rx-hpc
errorCode: 0.
percentComplete: 100.
performanceMetric: 0.
iterCount: 12.
updateCount: 3.

foreground_done: 1.
track_state[0]: 2.
track_state[1]: 0.
track_lock[0]: 0.
track_lock[1]: 0.
halt_active: 0.

adf4382_specific_status[0].bleed_pol: 0.
adf4382_specific_status[0].current_coarse_value: 15.
adf4382_specific_status[0].current_fine_value: 511.
adf4382_specific_status[0].EOR_POS: 1.
"""

BOOT8_LINES = "[  137.544654] ad9088 spi6.0: Total BSYNC path delay 4840633 fs"


def _entry(lines, tdc, err):
    commands = {
        "adf4030_status": STATUS.format(tdc=tdc),
        "adf4030_registers": "",
        "sysref_kernel_lines": lines,
        "mcs_track_status": TRACK_STATUS,
    }
    state = rf_debug.adf4030_state(
        lambda command: next(
            v
            for k, v in commands.items()
            if rf_debug.ADF4030_STATE_COMMANDS[k] == command
        )
    )
    return {
        "links": rf_debug.parse_link_status(LINK_STATUS.format(err=err)),
        "adf4030_after_checks": state,
    }


def test_link_status_reads_the_sysref_alignment_error():
    links = rf_debug.parse_link_status(LINK_STATUS.format(err="Yes"))
    assert links["88070000.axi-jesd204-rx-b"]["sysref_align_error"] is True
    links = rf_debug.parse_link_status(LINK_STATUS.format(err="No"))
    assert links["880a0000.axi-jesd204-rx"]["sysref_align_error"] is False
    assert rf_debug.link_up(links["880a0000.axi-jesd204-rx"])


def test_synced_boot():
    sync = rf_debug.sync_state(_entry(GOOD_LINES, "OK", "No"))
    assert sync["synced"] and sync["reasons"] == []
    assert sync["sysref_phase"] == 40


def test_boot8_is_unsynced_although_links_are_in_data():
    sync = rf_debug.sync_state(_entry(BOOT8_LINES, "Error", "Yes"))
    assert not sync["synced"]
    assert sync["reasons"] == [
        "no SYSREF_PHASE line",
        "ADF4030 TDC error",
        "SYSREF alignment error: 88070000.axi-jesd204-rx-b,880a0000.axi-jesd204-rx",
    ]


def test_mcs_initcal_failed_line_counts_as_mcs_failure():
    lines = GOOD_LINES + "\n[  134.0] ad9088 spi6.0: MCS Initcal Status: Failed"
    entry = _entry(lines, "OK", "No")
    assert entry["adf4030_after_checks"]["mcs_cal_failed"]
    assert rf_debug.sync_state(entry)["reasons"] == ["MCS init cal failed"]


def test_after_boot_read_is_the_fallback():
    entry = _entry(GOOD_LINES, "OK", "No")
    entry["adf4030_after_boot"] = entry.pop("adf4030_after_checks")
    assert rf_debug.sync_state(entry)["synced"]


def test_tdc_retries_of_the_0006_kernel_are_counted():
    lines = GOOD_LINES + (
        "\n[  130.1] adf4030 spi5.0: adf4030-dbg: tdc ch1->0 try 0: ret 0 pre 0x8F=0xE0"
        " 0x90=0x81 post 0x8F=0xE0 0x90=0x83 raw 0x0DDC1A result 4840633 fs"
        "\n[  130.2] adf4030 spi5.0: adf4030-dbg: tdc ch1->0 try 1: ret 0 pre 0x8F=0xE0"
        " 0x90=0x83 post 0x8F=0xE0 0x90=0x81 raw 0x001198 result 27061 fs"
    )
    sync = rf_debug.sync_state(_entry(lines, "OK", "No"))
    assert sync["synced"]
    assert sync["tdc_retries"] == 1 and sync["tdc_error_kept"] == 0


def test_mcs_track_status_is_parsed():
    state = _entry(GOOD_LINES, "OK", "No")["adf4030_after_checks"]
    assert state["mcs_track"] == {
        "foreground_done": 1,
        "track_state[0]": 2,
        "track_state[1]": 0,
        "track_lock[0]": 0,
        "track_lock[1]": 0,
        "adf4382_specific_status[0].current_coarse_value": 15,
        "adf4382_specific_status[0].current_fine_value": 511,
        "adf4382_specific_status[0].EOR_POS": 1,
    }
