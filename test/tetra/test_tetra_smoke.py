import pathlib

import pytest

# The hw-test template uploads everything in boot_logs/ to Prism and as an artifact.
BOOT_LOGS = pathlib.Path(__file__).parent / "boot_logs"


def capture_dmesg(board, name):
    """Save the board's kernel log to boot_logs/<name>.log; never fails the test."""
    try:
        shell = board.get_driver("ADIShellDriver")
        ssh = board.get_driver("SSHDriver")
        ssh.address = str(shell.get_ip_addresses("eth0")[0].ip)
        output = "\n".join(ssh.run_check("dmesg --color=never"))
        BOOT_LOGS.mkdir(parents=True, exist_ok=True)
        (BOOT_LOGS / f"{name}.log").write_text(output + "\n")
        return output
    except Exception as exc:  # logging must not mask the real result
        print(f"Could not capture dmesg ({name}): {exc}")
        return ""

@pytest.fixture(scope="module")
def board(strategy, target):

    # strategy.stage("shell")
    strategy.transition("shell")

    shell = target.get_driver("ADIShellDriver")

    stdout = shell.run_check('cat /proc/version')
    print(f"Test result: {stdout}")

    capture_dmesg(target, "dmesg-boot")

    yield target

    capture_dmesg(target, "dmesg-final")
    strategy.transition("soft_off")


def test_board_smoke(board):
    # This test is a smoke test to ensure that the board is reachable and responsive.
    # It checks if the board's shell can execute a simple command and return the expected output.

    shell = board.get_driver("ADIShellDriver")

    # Run a simple command to check if the board is responsive
    stdout = shell.run_check('echo "Hello, World!"')
    if isinstance(stdout, list):
        stdout = "\n".join(stdout)
    stdout = str(stdout).strip()
    assert stdout == "Hello, World!", "Board did not respond correctly to echo command"


def test_board_networking(board):

    shell = board.get_driver("ADIShellDriver")
    address = shell.get_ip_addresses("eth0")  # Replace "eth0" with your actual ethernet interface name if different
    ip = str(address[0].ip)
    print(f"Board IP address: {ip}")

    network = board.get_driver("SSHDriver")
    network.address = ip

    stdout = network.run_check('iio_attr -d')
    print(f"Network test result: {stdout}")

def test_drivers(board):

    import iio
    ssh = board.get_driver("SSHDriver")
    ctx = iio.Context(f"ip:{ssh.address}")

    drivers_found = [str(dev.name) for dev in ctx.devices]

    drivers = ["adrv903x-phy", "hmc7044"]

    for driver in drivers:
        assert driver in drivers_found, f"Driver {driver} not found on the board"

    for driver_found in drivers_found:
        print(f"Driver found on the board: {driver_found}")


def _jesd_status_from_libiio(ctx):
    """Return {name: {"enabled": ..., "Link status": ...}} if libiio exposes JESD link status.

    The ADI JESD204 link layers normally live in sysfs rather than IIO, so this
    usually returns None and the caller falls back to the pyadi-iio jesd class.
    """
    found = {}
    for dev in ctx.devices:
        name = str(dev.name)
        if "jesd" not in name or "tpl" in name:
            continue
        for attr in ("status", "link_status"):
            if attr in dev.attrs:
                text = dev.attrs[attr].value
                found[name] = _decode_jesd_status(text)
                break
    return found or None


def _decode_jesd_status(text):
    status = {}
    for line in text.replace(",", "\n").split("\n"):
        if ":" in line:
            key, value = line.split(":", 1)
            status[key.strip().replace("/", "")] = value.strip()
        if "Link is" in line:
            status["enabled"] = line.split(" ")[-1].strip()
    return status


def test_jesd_links_in_data_mode(board):
    import iio

    ssh = board.get_driver("SSHDriver")
    ctx = iio.Context(f"ip:{ssh.address}")

    statuses = _jesd_status_from_libiio(ctx)
    if statuses is None:
        from adi import jesd

        assert jesd is not None, "pyadi-iio jesd support is unavailable (paramiko missing?)"
        service = ssh.networkservice
        link = jesd(
            ssh.address,
            username=getattr(service, "username", None) or "root",
            password=getattr(service, "password", None) or "analog",
        )
        statuses = link.get_all_statuses()

    assert statuses, "No JESD204 links found on the board"

    enabled = {n: s for n, s in statuses.items() if s.get("enabled") == "enabled"}
    assert enabled, f"No JESD204 link is enabled: {statuses}"

    not_data = {n: s.get("Link status") for n, s in enabled.items() if s.get("Link status") != "DATA"}
    for name, st in enabled.items():
        print(f"JESD link {name}: {st.get('Link status')}")
    if not_data:
        for line in capture_dmesg(board, "dmesg-jesd-failure").splitlines():
            if "jesd" in line.lower():
                print(line)
    assert not not_data, f"JESD links not in DATA mode: {not_data}"
