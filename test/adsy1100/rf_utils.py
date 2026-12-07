"""Signal analysis helpers for the ADSY1100 RF loopback tests.

Nothing in here touches hardware, so everything is covered by synthetic-signal
tests in ``test_rf_utils.py``. The spectral estimate and the SFDR figure come
from ``test/rf/spec.py`` so the numbers line up with the rest of pyadi-iio's
RF tests.

Besides PNGs, results are written in the two forms Prism renders as
interactive figures on a test case's page: a ``frequency,power`` spectrum CSV
and a Plotly figure JSON. :func:`prism_artifact_name` builds the file names
Prism uses to attach a file to its test case.
"""
import importlib.util
import json
import os

import numpy as np

_SPEC_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "rf", "spec.py")
_spec_loader = importlib.util.spec_from_file_location("_adsy1100_rf_spec", _SPEC_PATH)
spec = importlib.util.module_from_spec(_spec_loader)
_spec_loader.loader.exec_module(spec)

FULL_SCALE = 2 ** 15

# spec.spec_est() applies this window when useWindow=True.
_KAISER_BETA = 8.6
# Half width, in bins, of the Kaiser(8.6) main lobe (rounded up).
_MAIN_LOBE_BINS = 4


def coherent_bin(freq, fs, n):
    """Return the frequency nearest ``freq`` that lands exactly on an FFT bin."""
    resolution = fs / float(n)
    return round(freq / resolution) * resolution


def windowed_spectrum(data, fs, ref=FULL_SCALE):
    """Kaiser-windowed spectrum in dB, as returned by ``spec.spec_est``.

    Returns ``(ampl_db, freqs)`` in FFT order. The amplitudes are *not*
    corrected for the window; use :func:`tone_level` for calibrated levels.
    """
    return spec.spec_est(np.asarray(data), fs=fs, ref=ref, plot=False, useWindow=True)


def _lobe_dbfs(power, centre, n, window_power, wrap):
    """Power of the tone whose main lobe is centred on bin ``centre``, in dBFS.

    Summing the main lobe (Parseval) gives the true tone power whether or not
    the tone sits on a bin, which a single-bin peak reading does not.
    """
    idx = np.arange(centre - _MAIN_LOBE_BINS, centre + _MAIN_LOBE_BINS + 1)
    if wrap:
        idx = idx % len(power)
    else:
        idx = idx[(idx >= 0) & (idx < len(power))]
    total = float(np.sum(power[idx])) * n / window_power
    return 10 * np.log10(total + 1e-30), idx


def tone_level(data, fs, f_expected, tol_hz=None, ref=FULL_SCALE):
    """Measure the strongest tone in ``data`` and the level at ``f_expected``.

    parameters:
        data: complex (or real) samples from one RX channel
        fs: sample rate of ``data`` in Hz
        f_expected: frequency in Hz the stimulus should appear at
        tol_hz: half width of the search window around ``f_expected``.
            Default: 1 % of ``f_expected`` or four bins, whichever is larger.

    returns a dict:
        peak_dbfs: level of the strongest tone anywhere in the capture
        peak_hz: its frequency
        freq_err_hz: ``peak_hz - f_expected``
        expected_dbfs: level of whatever is within ``tol_hz`` of ``f_expected``
    """
    data = np.asarray(data)
    n = len(data)
    ampl_db, freqs = windowed_spectrum(data, fs, ref=ref)
    power = 10 ** (ampl_db / 10.0)
    is_complex = np.iscomplexobj(data)
    window_power = float(np.sum(np.kaiser(n, _KAISER_BETA) ** 2))
    if not is_complex:
        # One-sided spectrum of a real signal holds half the tone power.
        window_power /= 2.0

    resolution = fs / float(n)
    if tol_hz is None:
        tol_hz = max(abs(f_expected) * 0.01, _MAIN_LOBE_BINS * resolution)

    peak_bin = int(np.argmax(power))
    peak_dbfs, lobe = _lobe_dbfs(power, peak_bin, n, window_power, is_complex)
    # Power-weighted centroid of the main lobe: finer than one bin.
    lobe_freqs = freqs[lobe]
    if is_complex:
        # Keep the lobe contiguous across the +fs/2 -> -fs/2 seam.
        lobe_freqs = freqs[peak_bin] + (
            (lobe_freqs - freqs[peak_bin] + fs / 2.0) % fs - fs / 2.0
        )
    peak_hz = float(np.sum(lobe_freqs * power[lobe]) / np.sum(power[lobe]))

    near = np.flatnonzero(np.abs(freqs - f_expected) <= tol_hz)
    if len(near) == 0:
        near = np.array([int(np.argmin(np.abs(freqs - f_expected)))])
    expected_bin = int(near[np.argmax(power[near])])
    expected_dbfs, _ = _lobe_dbfs(power, expected_bin, n, window_power, is_complex)

    return {
        "peak_dbfs": float(peak_dbfs),
        "peak_hz": peak_hz,
        "freq_err_hz": float(peak_hz - f_expected),
        "expected_dbfs": float(expected_dbfs),
    }


def calibrated_spectrum(data, fs):
    """Windowed spectrum of ``data`` in dBFS, sorted by ascending frequency.

    The window's coherent gain is removed, so a tone reads its true level.
    Returns ``(freqs_hz, level_dbfs)``.
    """
    data = np.asarray(data)
    ampl_db, freqs = windowed_spectrum(data, fs)
    ampl_db = ampl_db - 20 * np.log10(np.mean(np.kaiser(len(data), _KAISER_BETA)))
    order = np.argsort(freqs)
    return freqs[order], ampl_db[order]


def measure_sfdr(data, fs):
    """SFDR in dBc: strongest tone against the next strongest peak.

    Thin wrapper over ``spec.sfdr``. The capture should hold a coherent tone
    (see :func:`coherent_bin`) since no window is applied.

    Returns None when the capture holds no tone to measure (all-zero samples,
    or a spectrum without peaks).
    """
    data = np.asarray(data)
    if not np.any(data):
        return None
    try:
        value, _, _ = spec.sfdr(data, fs=fs, plot=False)
    except IndexError:  # spec.sfdr found no peaks
        return None
    return float(value) if np.isfinite(value) else None


def best_pairs(
    matrix, baseline=None, min_rise_db=20.0, min_margin_db=10.0, min_level_dbfs=-50.0
):
    """Decide which RX each TX is cabled to from a loopback level matrix.

    parameters:
        matrix: ``{tx_name: {rx_name: level_dbfs or None}}``
        baseline: ``{rx_name: level_dbfs}`` seen with every TX tone off. With
            it, an RX counts only if the TX raises its level by
            ``min_rise_db``, so a signal that is there anyway (an interferer,
            a spur) is not taken for a cable, and one TX split to several RX
            is still found.
        min_margin_db: without a baseline, the strongest RX must beat the
            runner-up by this much
        min_level_dbfs: and must be at least this strong to count as a cable

    returns one dict per TX: ``tx``, ``rx`` (strongest RX that qualifies, else
    the strongest RX, else None), ``level_dbfs``, ``margin_db`` over the
    runner-up (None with fewer than two RX readings), ``rise_db`` over the
    baseline (None without one), ``coupled_rx`` (every RX that qualifies,
    strongest first) and ``cabled``.
    """
    pairs = []
    for tx_name, row in matrix.items():
        levels = sorted(
            ((v, rx) for rx, v in row.items() if v is not None), reverse=True
        )
        if not levels:
            pairs.append(
                dict(
                    tx=tx_name,
                    rx=None,
                    level_dbfs=None,
                    margin_db=None,
                    rise_db=None,
                    coupled_rx=[],
                    cabled=False,
                )
            )
            continue
        margin = levels[0][0] - levels[1][0] if len(levels) > 1 else None

        def rise(level, rx_name):
            idle = None if baseline is None else baseline.get(rx_name)
            return None if idle is None else level - idle

        if baseline is None:
            clear = margin is None or margin >= min_margin_db
            coupled = [levels[0][1]] if levels[0][0] >= min_level_dbfs and clear else []
        else:
            coupled = [
                rx_name
                for level, rx_name in levels
                if level >= min_level_dbfs
                and rise(level, rx_name) is not None
                and rise(level, rx_name) >= min_rise_db
            ]
        rx_name = coupled[0] if coupled else levels[0][1]
        level = row[rx_name]
        pair_rise = rise(level, rx_name)
        pairs.append(
            dict(
                tx=tx_name,
                rx=rx_name,
                level_dbfs=float(level),
                margin_db=None if margin is None else float(margin),
                rise_db=None if pair_rise is None else float(pair_rise),
                coupled_rx=coupled,
                cabled=bool(coupled),
            )
        )
    return pairs


def _matrix_axes(matrix):
    tx_names = list(matrix.keys())
    rx_names = []
    for row in matrix.values():
        for rx_name in row:
            if rx_name not in rx_names:
                rx_names.append(rx_name)
    return tx_names, rx_names


def format_matrix(matrix):
    """Render a loopback matrix as a text table (rows TX, columns RX, dBFS)."""
    tx_names, rx_names = _matrix_axes(matrix)
    lines = ["TX\\RX  " + "".join("{:>9}".format(rx) for rx in rx_names)]
    for tx_name in tx_names:
        cells = []
        for rx_name in rx_names:
            value = matrix[tx_name].get(rx_name)
            cells.append("{:>9}".format("--" if value is None else "{:.1f}".format(value)))
        lines.append("{:<7}".format(tx_name) + "".join(cells))
    return "\n".join(lines)


def _json_default(obj):
    if isinstance(obj, np.generic):
        return obj.item()
    if isinstance(obj, np.ndarray):
        return obj.tolist()
    return str(obj)


def _refine_tone(x, n, w):
    """Least-squares amplitude and a phase-slope correction of ``w``."""
    a = np.mean(x * np.exp(-1j * w * n))
    phase = np.unwrap(np.angle(x * np.exp(-1j * w * n)))
    slope = np.polyfit(n, phase, 1)[0]
    return a, w + slope


def tone_residual(data, blocks=16):
    """How well ``data`` is one continuous complex tone.

    Fits the strongest tone (frequency from a zero-padded FFT, refined on the
    phase slope, then amplitude and phase by least squares) and returns
    ``{"residual_dbc", "worst_block_dbc", "worst_block", "snr_db"}``: the power
    of everything that is not the tone relative to the tone, over the whole
    capture and in the worst of ``blocks`` equal blocks. A dropped, repeated or
    reordered sample shifts the phase of the rest of the capture, which no
    single tone fits, so the residual rises from the noise and spur level
    (about -50 dBc or lower) to within a few dB of the tone.
    """
    x = np.asarray(data, dtype=complex)
    count = len(x)
    if count < 2 * blocks:
        raise ValueError("capture too short: {} samples".format(count))
    n = np.arange(count)
    pad = 8 * count
    spectrum = np.abs(np.fft.fft(x, pad))
    w = 2 * np.pi * np.argmax(spectrum) / pad
    for _ in range(3):
        a, w = _refine_tone(x, n, w)
    a = np.mean(x * np.exp(-1j * w * n))
    tone_power = abs(a) ** 2
    if tone_power == 0:
        return {"residual_dbc": 0.0, "worst_block_dbc": 0.0, "worst_block": 0, "snr_db": float("-inf")}
    residual = np.abs(x - a * np.exp(1j * w * n)) ** 2
    per_block = [np.mean(chunk) for chunk in np.array_split(residual, blocks)]
    worst = int(np.argmax(per_block))
    return {
        "residual_dbc": float(10 * np.log10(max(np.mean(residual), 1e-30) / tone_power)),
        "worst_block_dbc": float(10 * np.log10(max(per_block[worst], 1e-30) / tone_power)),
        "worst_block": worst,
        "snr_db": float(10 * np.log10(tone_power / max(np.median(residual), 1e-30))),
        "frequency_cycles_per_sample": float(w / (2 * np.pi)),
    }


def write_report(report, path):
    """Write ``report`` (a dict) as JSON, creating the directory if needed."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w") as handle:
        json.dump(report, handle, indent=2, sort_keys=True, default=_json_default)
        handle.write("\n")


def prism_artifact_name(suite, case, label, ext):
    """File name that makes Prism attach an uploaded file to one test case.

    Prism reads ``<suite>__<case>__<label><ext>`` and matches ``suite`` and
    ``case`` against the JUnit report (pytest: suite ``pytest``, case the test
    name including its parameter id, e.g. ``test_sfdr[A0]``). Files named any
    other way end up on the run as plain downloads.
    """
    parts = [str(suite), str(case), str(label)]
    for part in parts:
        if "__" in part:
            raise ValueError("'__' separates the fields, it cannot be in {!r}".format(part))
    return "__".join(p.replace("/", "_").replace(os.sep, "_") for p in parts) + ext


# Levels below this are written as this value: keeps -inf out of the files.
_FLOOR_DBFS = -200.0


def save_spectrum_csv(data, fs, path, title=None):
    """Save the calibrated spectrum of ``data`` as a ``frequency,power`` CSV.

    This is the instrument-style spectrum format Prism plots natively (zoom,
    spur markers, masks): ``# key=value`` comment lines, then one
    ``frequency_hz,level_dbfs`` row per FFT bin, lowest frequency first.
    Frequencies are baseband offsets from the RX NCO.
    """
    data = np.asarray(data)
    n = len(data)
    freqs, level = calibrated_spectrum(data, fs)
    window = np.kaiser(n, _KAISER_BETA)
    # Equivalent noise bandwidth of the window: the resolution bandwidth.
    rbw = fs * float(np.sum(window ** 2)) / float(np.sum(window)) ** 2
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w") as handle:
        if title:
            # '=' would make Prism read the title as metadata.
            handle.write("# {}\n".format(" ".join(str(title).replace("=", ":").split())))
        handle.write("# unit=dBFS\n")
        # The bins tile [first, first + span): complex data is centred on 0.
        span = len(freqs) * fs / float(n)
        handle.write("# center={:.1f}\n".format(freqs[0] + span / 2.0))
        handle.write("# span={:.1f}\n".format(span))
        handle.write("# rbw={:.3f}\n".format(rbw))
        for freq, value in zip(freqs, np.maximum(level, _FLOOR_DBFS)):
            handle.write("{:.0f},{:.2f}\n".format(freq, value))


def matrix_figure(matrix, title):
    """TX x RX loopback level matrix as a Plotly figure (a plain dict).

    Drawn as a grid of coloured squares with a scatter trace: Prism bundles
    the basic Plotly build, which has no heatmap trace.
    """
    tx_names, rx_names = _matrix_axes(matrix)
    xs, ys, values = [], [], []
    for tx_name in tx_names:
        for rx_name in rx_names:
            value = matrix[tx_name].get(rx_name)
            if value is not None:
                xs.append(rx_name)
                ys.append(tx_name)
                values.append(round(float(value), 2))
    trace = {
        "type": "scatter",
        "mode": "markers+text",
        "x": xs,
        "y": ys,
        "customdata": values,
        "text": ["{:.0f}".format(v) for v in values],
        "textfont": {
            "size": 12,
            "color": ["#ffffff" if v < -40 else "#000000" for v in values],
        },
        "hovertemplate": "TX %{y} to RX %{x}<br>%{customdata:.1f} dBFS<extra></extra>",
        "cliponaxis": False,
        "marker": {
            "symbol": "square",
            "size": 46,
            "color": values,
            "colorscale": "Viridis",
            "cmin": -100,
            "cmax": 0,
            "showscale": True,
            "colorbar": {"title": {"text": "dBFS"}},
        },
    }
    layout = {
        "title": {"text": title},
        "height": 170 + 58 * max(len(tx_names), 1),
        "xaxis": {
            "title": {"text": "RX channel"},
            "type": "category",
            "categoryorder": "array",
            "categoryarray": rx_names,
            "range": [-0.5, len(rx_names) - 0.5],
            "showgrid": False,
        },
        "yaxis": {
            "title": {"text": "TX stimulus"},
            "type": "category",
            "categoryorder": "array",
            "categoryarray": tx_names,
            # first TX on the top row, like the text table and the PNG
            "range": [len(tx_names) - 0.5, -0.5],
            "showgrid": False,
        },
    }
    return {"data": [trace], "layout": layout}


def save_matrix_figure(matrix, title, path):
    """Save :func:`matrix_figure` as Plotly figure JSON."""
    write_report(matrix_figure(matrix, title), path)


def _pyplot():
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    return plt


def save_spectrum_png(data, fs, title, path, expected_hz=None):
    """Save the windowed spectrum of ``data`` as a PNG."""
    plt = _pyplot()
    freqs, level = calibrated_spectrum(data, fs)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    fig, ax = plt.subplots(figsize=(9, 4.5))
    ax.plot(freqs / 1e6, level, linewidth=0.8)
    if expected_hz is not None:
        ax.axvline(expected_hz / 1e6, color="tab:red", linestyle=":", linewidth=1)
    ax.set_xlabel("Frequency (MHz)")
    ax.set_ylabel("Amplitude (dBFS)")
    ax.set_ylim(-140, 5)
    ax.set_title(title)
    ax.grid(True, alpha=0.3)
    fig.tight_layout()
    fig.savefig(path, dpi=110)
    plt.close(fig)


def save_matrix_png(matrix, title, path):
    """Save a TX x RX loopback level matrix as an annotated heatmap PNG."""
    plt = _pyplot()
    tx_names, rx_names = _matrix_axes(matrix)
    grid = np.full((len(tx_names), len(rx_names)), np.nan)
    for i, tx_name in enumerate(tx_names):
        for j, rx_name in enumerate(rx_names):
            value = matrix[tx_name].get(rx_name)
            if value is not None:
                grid[i, j] = value
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    fig, ax = plt.subplots(figsize=(1.2 * len(rx_names) + 3, 0.7 * len(tx_names) + 2))
    image = ax.imshow(grid, cmap="viridis", vmin=-100, vmax=0, aspect="auto")
    ax.set_xticks(range(len(rx_names)))
    ax.set_xticklabels(rx_names)
    ax.set_yticks(range(len(tx_names)))
    ax.set_yticklabels(tx_names)
    ax.set_xlabel("RX channel")
    ax.set_ylabel("TX stimulus")
    for i in range(len(tx_names)):
        for j in range(len(rx_names)):
            if not np.isnan(grid[i, j]):
                ax.text(
                    j,
                    i,
                    "{:.0f}".format(grid[i, j]),
                    ha="center",
                    va="center",
                    color="white" if grid[i, j] < -40 else "black",
                    fontsize=8,
                )
    fig.colorbar(image, ax=ax, label="dBFS")
    ax.set_title(title)
    fig.tight_layout()
    fig.savefig(path, dpi=110)
    plt.close(fig)
