import argparse
import fnmatch
import os
import re
import sys
import time
import pytest
import iio

DEFAULT_XML_PATH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "emu", "devices", "adsy1100.xml")
)


def pytest_addoption(parser):
    """Register command line options for IIO attribute testing."""
    def _add_safe(name, **kwargs):
        try:
            parser.addoption(name, **kwargs)
        except (ValueError, argparse.ArgumentError):
            pass

    _add_safe("--uri", default="", help="URI of the IIO context (e.g. ip:192.168.2.1)")
    _add_safe(
        "--iio-uri-override",
        default=os.environ.get("IIO_URI_OVERRIDE", ""),
        help="Bypass labgrid; direct libiio URI to point tests at (e.g. ip:192.168.2.1)",
    )
    _add_safe(
        "--iio-attr-category",
        default="all",
        choices=["all", "context", "device", "channel", "buffer", "debug"],
        help="Filter which attribute category to probe (default: all)",
    )
    _add_safe(
        "--iio-device-filter",
        default="",
        help="Glob/substring pattern to filter devices (e.g. *sniffer* or axi-ad9084*)",
    )
    _add_safe(
        "--iio-skip-attrs",
        default="",
        help="Comma-separated patterns of attribute names to skip (e.g. direct_reg_access,*sniffer*)",
    )
    _add_safe(
        "--iio-health-check",
        action="store_true",
        help="Probe context health after reading each attribute to immediately detect hangs/drops",
    )
    _add_safe(
        "--iio-mock-xml",
        default=DEFAULT_XML_PATH,
        help=f"Path to XML context when no hardware URI is supplied (default: {DEFAULT_XML_PATH})",
    )
    _add_safe(
        "--rf-config",
        default=os.environ.get("HW_TEST_CONFIG", ""),
        help="CI configuration name used to look up RF loopback limits in rf_limits.py "
        "(e.g. uc47_revB). Unknown or empty: RF tests run report-only",
    )
    _add_safe(
        "--rf-debug-hdl",
        action="store_true",
        help="The booted bitstream is the reset debug build (DEBUG_RESET_PROBES=1): "
        "read its probes and run the reset generator experiment",
    )
    _add_safe(
        "--rf-stress",
        action="store_true",
        help="Run the RX/TX buffer stress tests (test_rf_buffer_stress.py)",
    )
    _add_safe(
        "--rf-stress-budget-s",
        type=float,
        default=600.0,
        help="Time budget of the buffer stress tests, in seconds (default 600)",
    )
    _add_safe(
        "--dyndbg-pre-selmap",
        default="",
        help="Comma-separated kernel source files (e.g. ad9088_mcs.c,adf4030.c) "
        "whose dynamic debug messages are switched on before every SelectMAP "
        "boot, through the BootSelMap pre_load_commands (needs the debug kernel)",
    )
    _add_safe(
        "--adf4030-modes",
        default="",
        help="Comma-separated ADF4030 align experiment modes (trace, tdc_first, "
        "skip_align: debug kernel patch 0004; skip_ch9, skip_ch9_norelock, "
        "trace_norelock: patch 0005), one per boot of the session, "
        "cycled; set through the BootSelMap pre_load_commands",
    )
    _add_safe(
        "--boot-repeats",
        type=int,
        default=0,
        help="Boot the board this many times in test_boot_repeat.py and record "
        "which RX sides deliver samples after each boot (0: skip)",
    )
    _add_safe(
        "--link-toggles",
        type=int,
        default=0,
        help="Disable and re-enable the JESD links this many times in "
        "test_link_toggle.py and check the data path after each (0: skip)",
    )


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "run_last: run after every other collected test "
        "(tests that can leave the device in a state other tests cannot use)",
    )
    config.addinivalue_line(
        "markers",
        "stage(n): order of the test in the session, lower first (default "
        f"{DEFAULT_STAGE}; run_last tests come after every stage)",
    )


DEFAULT_STAGE = 50


def _stage(item):
    if item.get_closest_marker("run_last"):
        return float("inf")
    marker = item.get_closest_marker("stage")
    return marker.args[0] if marker else DEFAULT_STAGE


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    """Order the session by ``stage`` marker, ``run_last`` tests at the end.

    The board is booted once per session, so a test that can upset the device
    (the IIO attribute sweep reads every attribute, debug ones included) must
    not run ahead of the tests that need a working datapath, and the reset
    experiment must see the board as the boot left it. The sort is stable:
    tests of one stage keep their collection order.
    """
    items[:] = sorted(items, key=_stage)


def _wait_for_iiod_ready(uri: str, timeout: float = 30.0) -> None:
    """Poll until iiod accepts a libiio context."""
    if uri.startswith("xml:"):
        return
    t0 = time.time()
    last_err = None
    while time.time() - t0 < timeout:
        try:
            ctx = iio.Context(uri)
            _ = ctx.name
            del ctx
            return
        except Exception as exc:
            last_err = exc
            time.sleep(1.0)
    print(f"[conftest] Warning: iiod at {uri} not ready after {timeout:.0f}s: {last_err}")


def _labgrid_configured(config) -> bool:
    return bool(
        getattr(getattr(config, "option", None), "lg_env", None)
        or os.environ.get("LG_ENV")
    )


def _add_dyndbg_pre_load(config, strategy):
    """Append the ``--dyndbg-pre-selmap`` command to the strategy's pre-load list.

    The strategy runs ``pre_load_commands`` over ssh right before the SelectMAP
    script programs the FPGA and applies the overlay, i.e. before the drivers
    named here probe; every later boot of the session (test_boot_repeat.py)
    runs them again. Commands the env yaml already has are kept.
    """
    files = [f.strip() for f in config.getoption("--dyndbg-pre-selmap").split(",")]
    files = [f for f in files if f]
    if not files or not hasattr(strategy, "pre_load_commands"):
        return
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    import rf_debug

    command = rf_debug.dyndbg_command(files)
    existing = strategy.pre_load_commands or []
    if isinstance(existing, str):
        existing = [existing]
    if command not in existing:
        strategy.pre_load_commands = list(existing) + [command]
    print("[conftest] pre-load command for dynamic debug: {}".format(command))


def _set_adf4030_mode(config, strategy, index):
    """Pre-load command for boot ``index``'s ``--adf4030-modes`` entry."""
    if not hasattr(strategy, "pre_load_commands"):
        return
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    import rf_debug

    mode = rf_debug.adf4030_mode_for(config.getoption("--adf4030-modes"), index)
    if mode:
        rf_debug.set_adf4030_mode(strategy, mode, index)
        print("[conftest] boot {}: ADF4030 mode {}".format(index, mode))


@pytest.fixture(scope="session")
def board(request):
    """Boot the DUT once for the whole test session and yield the labgrid target.

    Every test that needs the booted board goes through this fixture, so the
    board is power-cycled and programmed a single time no matter how many test
    modules run or in which order. It is shut down when the session ends. A
    boot failure is cached by pytest for the session, so it is not retried.
    """
    if not _labgrid_configured(request.config):
        pytest.skip("No labgrid environment configured (--lg-env or LG_ENV)")
    target = request.getfixturevalue("target")
    strategy = request.getfixturevalue("strategy")
    _add_dyndbg_pre_load(request.config, strategy)
    _set_adf4030_mode(request.config, strategy, 1)
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    import rf_debug

    try:
        strategy.transition("shell")
    except Exception as exc:
        # One retry from a power cycle: a single hung boot (revB1 AD9088
        # startup) must not cost the whole session.
        if not rf_debug.reset_broken_strategy(strategy):
            rf_debug.hard_power_off(strategy)
            raise
        print("[conftest] first boot failed ({}); retrying once".format(exc))
        try:
            strategy.transition("shell")
        except Exception:
            # setup failed: the teardown below never runs, so switch off here
            rf_debug.hard_power_off(strategy)
            raise

    yield target

    # A latched-broken strategy (last boot hung) refuses soft_off, and after a
    # reset soft_off would boot the board first: switch it off directly.
    if getattr(strategy, "broken", None) is not None:
        rf_debug.hard_power_off(strategy)
        return
    try:
        strategy.transition("soft_off")
    except Exception as exc:
        print("[conftest] soft_off failed ({}); powering off".format(exc))
        rf_debug.hard_power_off(strategy)


@pytest.fixture(scope="session")
def resolved_iio_uri(request):
    """Determine the effective IIO URI across overrides, args, labgrid, and mock XML."""
    # 1. Direct CLI / env override
    override = request.config.getoption("--iio-uri-override") or os.environ.get(
        "IIO_URI_OVERRIDE"
    )
    if override:
        _wait_for_iiod_ready(override, timeout=30.0)
        return override

    # 2. --uri option (from pytest-libiio or conftest)
    try:
        uri = request.config.getoption("--uri")
    except (ValueError, KeyError):
        uri = ""
    if uri:
        _wait_for_iiod_ready(uri, timeout=30.0)
        return uri

    # 3. If labgrid environment is configured, query IP via shell
    if _labgrid_configured(request.config):
        try:
            # Shared session boot: a no-op when another test already booted.
            target = request.getfixturevalue("board")
            try:
                shell = target.get_driver("ADIShellDriver")
            except Exception:
                shell = target.get_driver("ShellDriver")

            for _ in range(30):
                out = shell.run_check(
                    "ip -4 -o addr show eth0 2>/dev/null | awk '{print $4}' | cut -d/ -f1"
                )
                if isinstance(out, list):
                    out = "\n".join(out)
                ip = str(out).strip()
                if ip and "." in ip:
                    uri = f"ip:{ip}"
                    _wait_for_iiod_ready(uri, timeout=30.0)
                    return uri
                time.sleep(1.0)
        except Exception as e:
            print(f"[conftest] Labgrid discovery failed: {e}")

    # 4. Fallback to mock XML if available
    mock_xml = request.config.getoption("--iio-mock-xml")
    if mock_xml and os.path.exists(mock_xml):
        return f"xml:{mock_xml}"

    return ""


@pytest.fixture(scope="module")
def iio_context(resolved_iio_uri):
    """Create and yield an iio.Context from the resolved URI."""
    if not resolved_iio_uri:
        pytest.skip(
            "No IIO URI provided and mock XML not found. Pass --uri, --iio-uri-override, or set LG_ENV."
        )

    uri = resolved_iio_uri
    if uri.startswith("xml:"):
        xml_path = uri[4:]
        ctx = iio.XMLContext(xml_path)
    else:
        ctx = iio.Context(uri)

    yield ctx
    del ctx


@pytest.fixture(scope="module")
def iio_filter_config(request):
    """Parse filtering and skip rules from pytest options."""
    category = request.config.getoption("--iio-attr-category") or "all"
    dev_filter = request.config.getoption("--iio-device-filter") or ""
    skip_raw = request.config.getoption("--iio-skip-attrs") or ""
    health_check = bool(request.config.getoption("--iio-health-check"))

    skip_patterns = [s.strip() for s in skip_raw.split(",") if s.strip()]

    def is_device_match(dev_name: str) -> bool:
        if not dev_filter:
            return True
        return fnmatch.fnmatch(dev_name.lower(), dev_filter.lower()) or (
            dev_filter.lower() in dev_name.lower()
        )

    def is_attr_skipped(attr_name: str) -> bool:
        for pat in skip_patterns:
            if fnmatch.fnmatch(attr_name.lower(), pat.lower()) or (
                pat.lower() in attr_name.lower()
            ):
                return True
        return False

    return {
        "category": category,
        "dev_filter": dev_filter,
        "skip_patterns": skip_patterns,
        "health_check": health_check,
        "is_device_match": is_device_match,
        "is_attr_skipped": is_attr_skipped,
    }


@pytest.fixture(scope="module")
def rf_uri(request, resolved_iio_uri):
    """IIO URI of real hardware for the RF tests.

    The mock XML context cannot stream samples, so RF tests skip on it. When a
    labgrid environment was given the board is expected to be there: falling
    back to the mock is then a failure, not a quiet skip.
    """
    uri = resolved_iio_uri
    if uri and not uri.startswith("xml:"):
        return uri
    if _labgrid_configured(request.config):
        pytest.fail(
            "A labgrid environment is configured but no hardware IIO URI was "
            f"resolved (got {uri!r}); RF loopback tests cannot run"
        )
    pytest.skip("RF loopback tests need real hardware (--uri or --lg-env)")


@pytest.fixture(scope="module")
def board_command(request):
    """Callable running a shell command on the DUT through labgrid, or None.

    ``board_command(cmd)`` returns the command's output as one string. It is
    None when the tests were pointed at a board by URI, without labgrid.
    """
    if not _labgrid_configured(request.config):
        return None
    try:
        target = request.getfixturevalue("board")
        try:
            shell = target.get_driver("ADIShellDriver")
        except Exception:
            shell = target.get_driver("ShellDriver")
    except Exception as exc:
        print(f"[conftest] No board shell for diagnostics: {exc}")
        return None

    def run(command):
        stdout, stderr, _ = shell.run(command, timeout=30)
        return "\n".join(list(stdout) + list(stderr))

    return run


@pytest.fixture(scope="module")
def rf_config(request):
    """CI configuration name the RF limits are keyed by ('' if not given)."""
    return request.config.getoption("--rf-config") or ""


@pytest.fixture(scope="module")
def rf_limits(rf_config):
    """Limits entry for this configuration, or None for a report-only run."""
    import rf_limits as limits_table

    return limits_table.get_limits(rf_config)
