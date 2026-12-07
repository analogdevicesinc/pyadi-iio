"""Synthetic-signal tests for the ADSY1100 RF analysis helpers.

These need no hardware: they check that the numbers the loopback tests record
(tone level, frequency error, SFDR, cabling decisions) are right for signals
whose answer is known in advance.
"""
import json
import os

import numpy as np
import pytest
import rf_utils

FS = 400e6
N = 2 ** 14
FULL_SCALE = 2 ** 15


def _tone(freq, amplitude, n=N, fs=FS):
    t = np.arange(n) / fs
    return amplitude * FULL_SCALE * np.exp(2j * np.pi * freq * t)


def _noise(level_dbfs, n=N, seed=0):
    rng = np.random.default_rng(seed)
    sigma = FULL_SCALE * 10 ** (level_dbfs / 20) / np.sqrt(2)
    return sigma * (rng.standard_normal(n) + 1j * rng.standard_normal(n))


def test_coherent_bin_is_on_the_fft_grid():
    freq = rf_utils.coherent_bin(40e6, FS, N)
    assert abs(freq - 40e6) <= FS / N
    assert (freq * N / FS) == pytest.approx(round(freq * N / FS))


@pytest.mark.parametrize("amplitude, expected_dbfs", [(1.0, 0.0), (0.5, -6.02)])
def test_tone_level_reads_true_dbfs_off_bin(amplitude, expected_dbfs):
    # 40.0037 MHz is deliberately between bins: the window gain correction
    # must still give the tone's real level.
    data = _tone(40.0037e6, amplitude)
    result = rf_utils.tone_level(data, FS, 40.0037e6)
    assert result["peak_dbfs"] == pytest.approx(expected_dbfs, abs=0.5)
    assert abs(result["freq_err_hz"]) <= 2 * FS / N
    assert result["expected_dbfs"] == pytest.approx(expected_dbfs, abs=0.5)


def test_tone_level_negative_frequency():
    data = _tone(-25e6, 0.25)
    result = rf_utils.tone_level(data, FS, -25e6)
    assert result["peak_hz"] == pytest.approx(-25e6, abs=2 * FS / N)
    assert result["peak_dbfs"] == pytest.approx(-12.04, abs=0.5)


def test_tone_level_reports_miss_when_tone_is_elsewhere():
    data = _tone(90e6, 0.5) + _noise(-80)
    result = rf_utils.tone_level(data, FS, 40e6)
    # The strongest tone is not where we expected it ...
    assert abs(result["freq_err_hz"]) > 40e6
    # ... and only noise sits at the expected frequency.
    assert result["expected_dbfs"] < -60


def test_tone_level_noise_only_is_low():
    result = rf_utils.tone_level(_noise(-70), FS, 40e6)
    assert result["expected_dbfs"] < -70


def test_measure_sfdr_known_spur():
    main = rf_utils.coherent_bin(40e6, FS, N)
    spur = rf_utils.coherent_bin(-120e6, FS, N)
    data = _tone(main, 0.5) + _tone(spur, 0.5 * 10 ** (-60 / 20))
    assert rf_utils.measure_sfdr(data, FS) == pytest.approx(60.0, abs=1.0)


def test_measure_sfdr_clean_tone_is_high():
    main = rf_utils.coherent_bin(40e6, FS, N)
    data = _tone(main, 0.5) + _noise(-90)
    assert rf_utils.measure_sfdr(data, FS) > 80


def test_best_pairs_finds_cabled_channels():
    matrix = {
        "A0": {"A0": -12.0, "A1": -70.0, "B0": -75.0, "B1": -80.0},
        "A1": {"A0": -68.0, "A1": -14.0, "B0": -77.0, "B1": -79.0},
        # crossed cable: B0 comes back on B1
        "B0": {"A0": -80.0, "A1": -81.0, "B0": -72.0, "B1": -11.0},
        # nothing connected: only leakage, no clear winner
        "B1": {"A0": -79.0, "A1": -78.0, "B0": -76.0, "B1": -80.0},
    }
    pairs = {p["tx"]: p for p in rf_utils.best_pairs(matrix)}
    assert pairs["A0"]["rx"] == "A0" and pairs["A0"]["cabled"]
    assert pairs["A1"]["rx"] == "A1" and pairs["A1"]["cabled"]
    assert pairs["B0"]["rx"] == "B1" and pairs["B0"]["cabled"]
    assert not pairs["B1"]["cabled"]
    assert pairs["A0"]["margin_db"] == pytest.approx(58.0)


def test_best_pairs_rejects_strong_margin_below_level_floor():
    # Clear winner, but far too weak to be a cable: that is crosstalk.
    matrix = {"A0": {"A0": -65.0, "A1": -95.0}}
    (pair,) = rf_utils.best_pairs(matrix, min_level_dbfs=-50.0)
    assert pair["rx"] == "A0"
    assert not pair["cabled"]


def test_best_pairs_with_baseline_ignores_a_signal_that_is_always_there():
    # Seen on the uc61_revB rig: RX B1 reads -36 dBFS at the tone frequency
    # whether or not any TX is on. That is not a cable.
    baseline = {"A0": -105.0, "B0": -62.0, "B1": -36.6}
    matrix = {"A0": {"A0": -102.0, "B0": -58.7, "B1": -35.3}}
    (pair,) = rf_utils.best_pairs(matrix, baseline=baseline)
    assert not pair["cabled"] and pair["coupled_rx"] == []
    assert pair["rx"] == "B1"
    assert pair["rise_db"] == pytest.approx(1.3)


def test_best_pairs_with_baseline_finds_a_tx_split_to_several_rx():
    # Seen on the revB1 rig: one TX arrives on every RX at the same level, so
    # there is no margin over the runner-up, but each RX rises 55 dB.
    baseline = {"A0": -84.1, "A1": -82.6, "B0": -82.7}
    matrix = {
        "A0": {"A0": -76.0, "A1": -69.3, "B0": -84.7},
        "A1": {"A0": -28.2, "A1": -27.8, "B0": -29.4},
    }
    pairs = {p["tx"]: p for p in rf_utils.best_pairs(matrix, baseline=baseline)}
    assert pairs["A1"]["cabled"] and pairs["A1"]["rx"] == "A1"
    assert pairs["A1"]["coupled_rx"] == ["A1", "A0", "B0"]
    assert pairs["A1"]["rise_db"] == pytest.approx(54.8)
    assert not pairs["A0"]["cabled"]  # rises, but far too weak


def test_measure_sfdr_is_none_without_a_signal():
    assert rf_utils.measure_sfdr(np.zeros(N, dtype=complex), FS) is None


def test_best_pairs_ignores_missing_measurements():
    matrix = {"A0": {"A0": None, "A1": -20.0}, "A1": {}}
    pairs = {p["tx"]: p for p in rf_utils.best_pairs(matrix)}
    assert pairs["A0"]["rx"] == "A1"
    assert pairs["A1"]["rx"] is None and not pairs["A1"]["cabled"]


def test_format_matrix_lists_every_tx_and_rx():
    text = rf_utils.format_matrix({"A0": {"A0": -12.34, "B0": None}})
    assert "A0" in text and "B0" in text
    assert "-12.3" in text


def test_write_report_round_trips(tmp_path):
    path = tmp_path / "logs" / "rf_report.json"
    report = {"config": "uc47_revB", "level": np.float64(-12.5), "n": np.int64(3)}
    rf_utils.write_report(report, str(path))
    assert json.loads(path.read_text()) == {
        "config": "uc47_revB",
        "level": -12.5,
        "n": 3,
    }


def test_plots_are_written(tmp_path):
    data = _tone(40e6, 0.5) + _noise(-80)
    spectrum = str(tmp_path / "img" / "spectrum.png")
    rf_utils.save_spectrum_png(data, FS, "tone", spectrum, expected_hz=40e6)
    assert os.path.getsize(spectrum) > 0

    heatmap = str(tmp_path / "img" / "matrix.png")
    rf_utils.save_matrix_png({"A0": {"A0": -12.0, "A1": None}}, "matrix", heatmap)
    assert os.path.getsize(heatmap) > 0


def test_prism_artifact_name_follows_the_case_convention():
    name = rf_utils.prism_artifact_name("pytest", "test_sfdr[A0]", "spectrum", ".csv")
    assert name == "pytest__test_sfdr[A0]__spectrum.csv"
    # Prism splits the stem on "__": exactly suite, case, label.
    assert name[: -len(".csv")].split("__") == ["pytest", "test_sfdr[A0]", "spectrum"]


def test_prism_artifact_name_rejects_the_separator_in_a_field():
    with pytest.raises(ValueError):
        rf_utils.prism_artifact_name("pytest", "test__odd", "spectrum", ".csv")


def _read_spectrum_csv(path):
    meta, rows = {}, []
    for line in path.read_text().splitlines():
        if line.startswith("#"):
            key, sep, value = line.lstrip("# ").partition("=")
            if sep:
                meta[key] = value
            continue
        freq, level = line.split(",")
        rows.append((float(freq), float(level)))
    return meta, np.array(rows)


def test_spectrum_csv_holds_the_calibrated_spectrum(tmp_path):
    tone = rf_utils.coherent_bin(40e6, FS, N)
    path = tmp_path / "img" / "spectrum.csv"
    rf_utils.save_spectrum_csv(
        _tone(tone, 0.5) + _noise(-90), FS, str(path), title="cfg sfdr: x = 1, y"
    )
    meta, rows = _read_spectrum_csv(path)

    # Two numeric columns, one row per bin, lowest frequency first.
    assert rows.shape == (N, 2)
    assert np.all(np.diff(rows[:, 0]) > 0)
    assert rows[0, 0] == pytest.approx(-FS / 2, abs=FS / N)
    # The tone is where it was put and reads its real level.
    peak = rows[np.argmax(rows[:, 1])]
    assert peak[0] == pytest.approx(tone, abs=FS / N)
    assert peak[1] == pytest.approx(-6.02, abs=0.5)
    # Metadata Prism understands; the title must not add keys of its own.
    assert set(meta) == {"unit", "center", "span", "rbw"}
    assert meta["unit"] == "dBFS"
    assert float(meta["span"]) == pytest.approx(FS)
    assert float(meta["center"]) == pytest.approx(0.0, abs=1.0)
    assert FS / N < float(meta["rbw"]) < 3 * FS / N


def test_spectrum_csv_has_no_infinite_levels(tmp_path):
    path = tmp_path / "zeros.csv"
    rf_utils.save_spectrum_csv(np.zeros(N, dtype=complex), FS, str(path))
    _, rows = _read_spectrum_csv(path)
    assert np.all(np.isfinite(rows))
    assert rows[:, 1].min() >= -200.0


def test_matrix_figure_is_a_basic_plotly_figure(tmp_path):
    matrix = {
        "A0": {"A0": -12.34, "A1": -70.0},
        "A1": {"A0": None, "A1": -14.0},
    }
    path = tmp_path / "img" / "matrix.json"
    rf_utils.save_matrix_figure(matrix, "levels", str(path))
    figure = json.loads(path.read_text())

    assert set(figure) == {"data", "layout"}
    (trace,) = figure["data"]
    # plotly.js-basic-dist only draws scatter, bar and pie.
    assert trace["type"] == "scatter"
    # One square per measured cell; the missing one is left out.
    cells = dict(zip(zip(trace["y"], trace["x"]), trace["customdata"]))
    assert cells == {("A0", "A0"): -12.34, ("A0", "A1"): -70.0, ("A1", "A1"): -14.0}
    assert trace["marker"]["color"] == trace["customdata"]
    assert figure["layout"]["xaxis"]["categoryarray"] == ["A0", "A1"]
    assert figure["layout"]["yaxis"]["categoryarray"] == ["A0", "A1"]
    assert figure["layout"]["title"]["text"] == "levels"


def test_tone_residual_clean_tone():
    n = np.arange(2 ** 14)
    rng = np.random.default_rng(1)
    x = 1e4 * np.exp(2j * np.pi * 0.0731 * n + 0.4j) + rng.normal(0, 3, n.size)
    result = rf_utils.tone_residual(x)
    assert result["residual_dbc"] < -60
    assert result["worst_block_dbc"] < -55
    assert abs(result["frequency_cycles_per_sample"] - 0.0731) < 1e-6


def test_tone_residual_dropped_sample():
    n = np.arange(2 ** 14 + 1)
    x = 1e4 * np.exp(2j * np.pi * 0.0731 * n)
    x = np.delete(x, 9000)  # one sample lost by the data path
    result = rf_utils.tone_residual(x)
    assert result["residual_dbc"] > -20
    assert result["worst_block_dbc"] > -20


def test_tone_residual_repeated_block():
    n = np.arange(2 ** 14)
    x = 1e4 * np.exp(2j * np.pi * 0.0731 * n)
    x[5000:5256] = x[4744:5000]  # a stale burst of 256 samples
    result = rf_utils.tone_residual(x)
    assert result["worst_block_dbc"] > -10
