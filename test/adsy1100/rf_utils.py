"""Signal analysis helpers for the ADSY1100 RF loopback tests.

Nothing in here touches hardware, so everything is covered by synthetic-signal
tests in ``test_rf_utils.py``. The spectral estimate and the SFDR figure come
from ``test/rf/spec.py`` so the numbers line up with the rest of pyadi-iio's
RF tests.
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


def measure_sfdr(data, fs):
    """SFDR in dBc: strongest tone against the next strongest peak.

    Thin wrapper over ``spec.sfdr``. The capture should hold a coherent tone
    (see :func:`coherent_bin`) since no window is applied.
    """
    value, _, _ = spec.sfdr(np.asarray(data), fs=fs, plot=False)
    return float(value)


def best_pairs(matrix, min_margin_db=10.0, min_level_dbfs=-50.0):
    """Decide which RX each TX is cabled to from a loopback level matrix.

    parameters:
        matrix: ``{tx_name: {rx_name: level_dbfs or None}}``
        min_margin_db: the strongest RX must beat the runner-up by this much
        min_level_dbfs: and must be at least this strong to count as a cable

    returns one dict per TX: ``tx``, ``rx`` (strongest RX or None),
    ``level_dbfs``, ``margin_db`` (None with fewer than two RX readings) and
    ``cabled``.
    """
    pairs = []
    for tx_name, row in matrix.items():
        levels = sorted(
            ((v, rx) for rx, v in row.items() if v is not None), reverse=True
        )
        if not levels:
            pairs.append(
                dict(tx=tx_name, rx=None, level_dbfs=None, margin_db=None, cabled=False)
            )
            continue
        level, rx_name = levels[0]
        margin = level - levels[1][0] if len(levels) > 1 else None
        cabled = level >= min_level_dbfs and (margin is None or margin >= min_margin_db)
        pairs.append(
            dict(
                tx=tx_name,
                rx=rx_name,
                level_dbfs=float(level),
                margin_db=None if margin is None else float(margin),
                cabled=bool(cabled),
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


def write_report(report, path):
    """Write ``report`` (a dict) as JSON, creating the directory if needed."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w") as handle:
        json.dump(report, handle, indent=2, sort_keys=True, default=_json_default)
        handle.write("\n")


def _pyplot():
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    return plt


def save_spectrum_png(data, fs, title, path, expected_hz=None):
    """Save the windowed spectrum of ``data`` as a PNG."""
    plt = _pyplot()
    data = np.asarray(data)
    ampl_db, freqs = windowed_spectrum(data, fs)
    # Undo the window's coherent gain so the y axis is close to true dBFS.
    ampl_db = ampl_db - 20 * np.log10(np.mean(np.kaiser(len(data), _KAISER_BETA)))
    order = np.argsort(freqs)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    fig, ax = plt.subplots(figsize=(9, 4.5))
    ax.plot(freqs[order] / 1e6, ampl_db[order], linewidth=0.8)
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
