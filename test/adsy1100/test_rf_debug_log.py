"""Offline tests of the persistent ADF4030 debug log (no board, no labgrid).

The pre-load command runs on the board over ssh; here it runs under ``sh`` with
fake ``dmesg`` and ``sync`` on PATH and the log in ``tmp_path``, so nothing on
the runner (its kernel log, /root) is read or written. These tests show that
each line reaches the file before the next one is produced and that the ssh
command returns at once; they cannot show that the data survives a power cut.
"""

import os
import stat
import subprocess
import time

import rf_debug

FAKE_DMESG = """#!/bin/sh
# kernel lines, one every 0.3 s, then wait like dmesg -w
for l in "[   57.974213] adf4030 spi5.0: adf4030-dbg: probe: configured: 0x8F=0xE0 0x90=0x00 PLL UNLOCKED" \\
         "[   58.100000] usb 1-1: unrelated line" \\
         "[   61.763802] ad9088 spi6.0: adi_apollo_startup_execute: ADI_APOLLO_STARTUP_SEQ_DP_CONFIG" \\
         "[   63.000000] jesd204: /fpga-vu11p/spi@88030000/ad9084@0,jesd204:8,parent=spi6.0: JESD204[0:0] transition clk_sync_stage3 -> clk_sync_stage4" \\
         "[   63.010000] adf4030 spi5.0: adf4030-dbg: clk_sync_stage4 entry: 0x8F=0xE0 0x90=0x01 PLL locked"; do
    echo "$l"
    sleep 0.3
done
echo "$$" > "$FAKE_DIR/dmesg.done"
sleep 2
"""

FAKE_SYNC = """#!/bin/sh
echo x >> "$FAKE_DIR/sync.calls"
"""


def _fake_bin(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in (("dmesg", FAKE_DMESG), ("sync", FAKE_SYNC)):
        path = bindir / name
        path.write_text(body)
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
    params = tmp_path / "params"
    params.mkdir()
    for name in rf_debug._ADF4030_PARAMS:
        (params / name).write_text("N\n")
    env = dict(os.environ, PATH="{}:{}".format(bindir, os.environ["PATH"]))
    env["FAKE_DIR"] = str(tmp_path)
    return env, str(params)


def _wait_for(predicate, timeout=6.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def _lines(path):
    return path.read_text().splitlines() if path.exists() else []


def test_mode_command_text():
    cmd = rf_debug.adf4030_mode_command("trace", boot=3, session="s1")
    assert rf_debug.ADF4030_MODE_TAG in cmd
    assert rf_debug.ADF4030_DBG_LOG.startswith("/root/")
    assert "mv -f {} {}".format(
        rf_debug.ADF4030_DBG_LOG, rf_debug.ADF4030_DBG_PREV_LOG
    ) in cmd
    assert "rm -f" not in cmd
    assert "session s1 boot 3 mode trace" in cmd
    assert "sync" in cmd
    # the reader must not hold the ssh session's stdout/stderr open
    assert "> /dev/null 2>&1 &" in cmd


def test_set_mode_replaces_by_tag():
    class Strategy:
        pre_load_commands = ["echo other"]

    s = Strategy()
    rf_debug.set_adf4030_mode(s, "trace", 1)
    rf_debug.set_adf4030_mode(s, "skip_align", 2)
    assert len(s.pre_load_commands) == 2
    assert "boot 2 mode skip_align" in s.pre_load_commands[1]
    rf_debug.set_adf4030_mode(s, None, 3)
    assert s.pre_load_commands == ["echo other"]


def test_reader_writes_each_line_before_the_next(tmp_path):
    env, params = _fake_bin(tmp_path)
    log = tmp_path / "adf4030-dbg.log"
    prev = tmp_path / "adf4030-dbg.prev.log"
    log.write_text("adf4030-dbg-log: session old boot 9 mode trace boot_id x\n")
    cmd = rf_debug.adf4030_mode_command(
        "trace", boot=2, session="s1", param_dir=params, log=str(log)
    )
    started = time.monotonic()
    out = subprocess.run(
        ["sh", "-c", cmd], env=env, capture_output=True, text=True, timeout=5
    )
    assert time.monotonic() - started < 2, "ssh command must not wait for the reader"
    assert out.returncode == 0
    assert "adf4030-mode: trace Y N N 0 Y" in out.stdout
    assert "missing" not in out.stdout

    # the old log was kept, not deleted
    assert _lines(prev) == ["adf4030-dbg-log: session old boot 9 mode trace boot_id x"]
    # header first, then the kernel lines one by one while dmesg still runs
    assert _lines(log)[0].startswith("adf4030-dbg-log: session s1 boot 2 mode trace")
    assert _wait_for(lambda: any("probe: configured" in line for line in _lines(log)))
    assert not (tmp_path / "dmesg.done").exists()
    assert not any("DP_CONFIG" in line for line in _lines(log))
    assert _wait_for(lambda: any("DP_CONFIG" in line for line in _lines(log)))
    assert _wait_for(lambda: (tmp_path / "dmesg.done").exists())
    assert _wait_for(lambda: any("stage4 entry" in line for line in _lines(log)))
    lines = _lines(log)
    assert not any("unrelated" in line for line in lines)
    assert any("JESD204[0:0] transition" in line for line in lines)
    # header + 4 kept kernel lines, each followed by a sync
    assert len(lines) == 5
    calls = _lines(tmp_path / "sync.calls")
    assert len(calls) >= 5


def _run_mode(mode, env, params, tmp_path):
    cmd = rf_debug.adf4030_mode_command(
        mode, boot=1, session="s1", param_dir=params, log=str(tmp_path / "x.log")
    )
    out = subprocess.run(
        ["sh", "-c", cmd], env=env, capture_output=True, text=True, timeout=5
    )
    assert out.returncode == 0
    return out.stdout


def test_skip_ch9_modes_write_mask_and_relock(tmp_path):
    env, params = _fake_bin(tmp_path)
    out = _run_mode("skip_ch9_norelock", env, params, tmp_path)
    assert "adf4030-mode: skip_ch9_norelock Y N N 512 N" in out
    assert (tmp_path / "params" / "dbg_skip_align_mask").read_text() == "512\n"
    assert (tmp_path / "params" / "dbg_relock").read_text() == "N\n"
    out = _run_mode("skip_ch9", env, params, tmp_path)
    assert "adf4030-mode: skip_ch9 Y N N 512 Y" in out


def test_mode_on_kernel_without_0005(tmp_path):
    env, params = _fake_bin(tmp_path)
    for name in ("dbg_skip_align_mask", "dbg_relock"):
        (tmp_path / "params" / name).unlink()
    out = _run_mode("skip_ch9", env, params, tmp_path)
    assert "adf4030-mode: skip_ch9 Y N N - - missing: dbg_skip_align_mask dbg_relock" in out
    assert not (tmp_path / "params" / "dbg_skip_align_mask").exists()


def test_log_header_round_trip():
    text = (
        "adf4030-dbg-log: session s1 boot 4 mode skip_align boot_id ab-12\n"
        "[   57.9] adf4030 spi5.0: adf4030-dbg: probe: configured\n"
    )
    assert rf_debug.parse_adf4030_log_header(text) == {
        "session": "s1",
        "boot": 4,
        "mode": "skip_align",
        "boot_id": "ab-12",
    }
    assert rf_debug.parse_adf4030_log_header("no header here") is None


def _hdr(boot, boot_id, session="s1", mode="trace"):
    return "adf4030-dbg-log: session {} boot {} mode {} boot_id {}\n[ 1.0] x\n".format(
        session, boot, mode, boot_id
    )


def test_unread_logs_names_the_hung_boots():
    boots = [
        # boot 1: first attempt hung (id h1), the retry (id b1) booted
        {"boot": 1, "adf4030_dbg_log": _hdr(1, "b1"), "adf4030_dbg_log_prev": _hdr(1, "h1")},
        {"boot": 2, "adf4030_dbg_log": _hdr(2, "b2"), "adf4030_dbg_log_prev": _hdr(1, "b1")},
        {"boot": 3, "error": "Timeout while waiting for ssh connection"},
        {"boot": 4, "adf4030_dbg_log": _hdr(4, "b4"), "adf4030_dbg_log_prev": _hdr(3, "h3")},
        # a log from an older CI job must not be attributed to this session
        {"boot": 5, "adf4030_dbg_log": _hdr(5, "b5"), "adf4030_dbg_log_prev": _hdr(7, "z", session="old")},
    ]
    unread = rf_debug.adf4030_unread_logs(boots)
    assert [(u["boot"], u["boot_id"], u["read_at_boot"]) for u in unread] == [
        (1, "h1", 1),
        (3, "h3", 4),
    ]
    assert "[ 1.0] x" in unread[1]["log"]


def test_unread_logs_without_mode_data():
    assert rf_debug.adf4030_unread_logs([{"boot": 1}, {"boot": 2, "error": "x"}]) == []


def test_unread_logs_without_kernel_boot_id():
    # boot_id unreadable on the board: a hung loop boot is still found
    boots = [
        {"boot": 2, "adf4030_dbg_log": _hdr(2, ""), "adf4030_dbg_log_prev": _hdr(1, "")},
        {"boot": 1, "adf4030_dbg_log": _hdr(1, "")},
        {"boot": 3, "error": "hung"},
        {"boot": 4, "adf4030_dbg_log": _hdr(4, ""), "adf4030_dbg_log_prev": _hdr(3, "")},
    ]
    assert [u["boot"] for u in rf_debug.adf4030_unread_logs(boots)] == [3]
