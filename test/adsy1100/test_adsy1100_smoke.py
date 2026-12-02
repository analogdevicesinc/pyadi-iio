def test_board_smoke(board):
    # This test is a smoke test to ensure that the board is reachable and responsive.
    # It checks if the board's shell can execute a simple command and return the expected output.
    # ``board`` is the session-wide boot from conftest.py, shared with the other modules.

    shell = board.get_driver("ADIShellDriver")

    stdout = shell.run_check("cat /proc/version")
    print(f"Test result: {stdout}")

    # Run a simple command to check if the board is responsive
    stdout = shell.run_check('echo "Hello, World!"')
    if isinstance(stdout, list):
        stdout = "\n".join(stdout)
    stdout = str(stdout).strip()
    assert stdout == "Hello, World!", "Board did not respond correctly to echo command"
