"""Per-configuration limits for the ADSY1100 RF loopback tests.

``test_rf_loopback.py`` looks the CI configuration up here by the name passed
with ``--rf-config`` (the hw-test job's ``config_name``).

* No entry: the run is **report-only**. Everything is measured and written to
  ``boot_logs/rf_report.json`` and ``images/``, nothing RF is asserted.
* An entry: the run is **enforced** against it.

Entry format::

    "uc47_revB": {
        # TX port -> RX port it is cabled to. Ports are named side + index
        # ("A0", "A1", "B0", ...). TX ports not listed are skipped; an empty
        # list means the rig has no loopback cables at all.
        "pairs": [("A0", "A0"), ("A1", "A1")],
        # TX port -> RX port its samples come back on in the AD9084 JESD
        # loopback mode (no cables involved). TX ports not listed are skipped.
        "jesd_pairs": [("A0", "A0"), ("A1", "A1")],
        # Minimum level of the looped-back tone in dBFS, per stimulus:
        # chip NCO test tone, FPGA DDS tone, DMA (cyclic buffer) tone, and
        # the DMA tone through the JESD loopback.
        "peak_min_dbfs": {"nco": -20.0, "dds": -20.0, "dma": -20.0, "jesd": -8.0},
        # Minimum SFDR in dBc of the DMA tone, over the cable and through
        # the JESD loopback.
        "sfdr_min_dbc": 50.0,
        "jesd_sfdr_min_dbc": 70.0,
        # Optional: main NCO frequency to test at. Default: derived from the
        # converter rates, see test_rf_loopback.pick_carrier().
        # "carrier_hz": 1000000000,
    },

Calibrating a configuration: run it report-only, read ``rf_report.json`` from
the ``log-files-<config>`` artifact, take ``pairs`` from ``matrix_pairs`` and
``jesd_pairs`` from the ``jesd/<port>`` results, and set each floor to the
lowest value measured across those channels minus a margin (6 dB for level,
10 dB for SFDR), rounded down.
"""

LIMITS = {}


def get_limits(config_name):
    """Return the limits entry for ``config_name`` or None (report-only)."""
    if not config_name:
        return None
    return LIMITS.get(config_name)
