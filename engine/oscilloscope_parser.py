"""Multi-Vendor Oscilloscope CSV Parser & FFT Distortion / Clipping Analyzer (Phase 9A).

Supports real laboratory oscilloscope CSV exports from:
  - Rigol (X, CH1, CH2, ..., Start, Increment + Second/Volt metadata row)
  - Tektronix (Record Length / Sample Interval metadata rows + TIME, CH1, ...)
  - Keysight / Agilent (x-axis, 1, 2, ... + second/Volt unit row)
  - Generic multi-column / two-column CSV or TSV (with or without inline units)

Extracts physical waveform metrics (DC offset, Vpp, Vmax, Vmin, fundamental frequency,
Hann-windowed FFT THD%, top/bottom rail clipping flags, and out-of-band high-frequency
parasitic oscillation flags) and constructs standard `bench_debugger` measurement payloads.
"""

from __future__ import annotations

import csv
import math
from pathlib import Path
import re
from typing import Any

import numpy as np

_TIME_UNIT_SCALES: dict[str, float] = {
    "s": 1.0,
    "sec": 1.0,
    "second": 1.0,
    "seconds": 1.0,
    "ms": 1e-3,
    "msec": 1e-3,
    "millisecond": 1e-3,
    "milliseconds": 1e-3,
    "us": 1e-6,
    "µs": 1e-6,
    "μs": 1e-6,
    "usec": 1e-6,
    "microsecond": 1e-6,
    "microseconds": 1e-6,
    "ns": 1e-9,
    "nsec": 1e-9,
    "nanosecond": 1e-9,
    "nanoseconds": 1e-9,
}

_VOLT_UNIT_SCALES: dict[str, float] = {
    "v": 1.0,
    "volt": 1.0,
    "volts": 1.0,
    "mv": 1e-3,
    "millivolt": 1e-3,
    "millivolts": 1e-3,
    "uv": 1e-6,
    "µv": 1e-6,
    "μv": 1e-6,
    "microvolt": 1e-6,
    "microvolts": 1e-6,
}

_INLINE_UNIT_RE = re.compile(r"[\(\[\s_](s|sec|second|ms|us|µs|μs|ns|v|volt|mv|uv|µv|μv)[\)\]]?$", re.IGNORECASE)


def _try_float(s: str) -> float | None:
    try:
        val = float(s.strip())
        if math.isfinite(val):
            return val
        return None
    except Exception:
        return None


def _extract_unit_scale(label: str, *, is_time: bool) -> float:
    table = _TIME_UNIT_SCALES if is_time else _VOLT_UNIT_SCALES
    low = label.strip().lower()
    if low in table:
        return table[low]
    m = _INLINE_UNIT_RE.search(low)
    if m:
        unit_tok = m.group(1).lower()
        if unit_tok in table:
            return table[unit_tok]
    for tok in re.split(r"[\s\(\)\[\]/,]+", low):
        if tok in table:
            return table[tok]
    return 1.0


def _detect_delimiter(lines: list[str]) -> str:
    sample = "\n".join(lines[:25])
    counts = {d: sample.count(d) for d in (",", "\t", ";")}
    best = max(counts, key=lambda k: counts[k])
    return best if counts[best] > 0 else ","


def _is_numeric_data_row(cells: list[str], min_cols: int = 2) -> bool:
    non_empty = [c.strip() for c in cells if c.strip() != ""]
    if len(non_empty) < min_cols:
        return False
    return _try_float(non_empty[0]) is not None and _try_float(non_empty[1]) is not None


def _clean_channel_name(raw: str, idx: int) -> str:
    s = raw.strip()
    if not s:
        return f"CH{idx}"
    # Strip trailing unit annotations like "(V)" or "[mV]"
    cleaned = re.sub(r"\s*[\(\[][^\)\]]+[\)\]]\s*$", "", s).strip()
    if cleaned.isdigit():
        return f"CH{cleaned}"
    return cleaned or f"CH{idx}"


def parse_oscilloscope_csv(csv_path: Path | str) -> dict[str, Any]:
    """Parse Rigol / Tektronix / Keysight / generic oscilloscope CSV into SI arrays (`time_s`, `channels`)."""
    p = Path(csv_path).expanduser().resolve()
    if not p.exists():
        raise FileNotFoundError(f"Oscilloscope CSV not found: {p}")

    raw_text = p.read_text(encoding="utf-8-sig", errors="replace")
    raw_lines = [ln for ln in raw_text.splitlines() if ln.strip() != ""]
    if len(raw_lines) < 4:
        raise ValueError(f"Oscilloscope CSV has too few rows ({len(raw_lines)}): {p.name}")

    delim = _detect_delimiter(raw_lines)
    rows = [r for r in csv.reader(raw_lines, delimiter=delim)]

    fmt = "generic"
    header_idx: int | None = None
    unit_idx: int | None = None
    data_start_idx: int | None = None
    rigol_start: float | None = None
    rigol_inc: float | None = None
    tek_sample_interval: float | None = None
    tek_h_unit_scale = 1.0
    tek_v_unit_scale = 1.0

    # Scan metadata / header block
    for i, row in enumerate(rows[:60]):
        if unit_idx is not None and i == unit_idx:
            continue
        cells = [c.strip() for c in row]
        non_empty = [c for c in cells if c != ""]
        if not non_empty:
            continue
        low0 = non_empty[0].lower()

        # Rigol signature: X,CH1,...,Start,Increment
        low_all = [c.lower() for c in cells]
        if ("start" in low_all and "increment" in low_all) and (low0 in ("x", "sequence", "time")):
            fmt = "rigol"
            header_idx = i
            if i + 1 < len(rows):
                u_cells = [c.strip() for c in rows[i + 1]]
                if not _is_numeric_data_row(u_cells):
                    unit_idx = i + 1
                    st_col = low_all.index("start")
                    inc_col = low_all.index("increment")
                    if st_col < len(u_cells):
                        rigol_start = _try_float(u_cells[st_col])
                    if inc_col < len(u_cells):
                        rigol_inc = _try_float(u_cells[inc_col])
            continue

        # Keysight / Agilent signature: x-axis,1,2,...
        if low0 == "x-axis":
            fmt = "keysight"
            header_idx = i
            if i + 1 < len(rows) and not _is_numeric_data_row(rows[i + 1]):
                unit_idx = i + 1
            continue

        # Tektronix key/value metadata rows
        if low0 in ("record length", "sample interval", "horizontal units", "vertical units", "trigger point"):
            fmt = "tektronix"
            if low0 == "sample interval" and len(non_empty) >= 2:
                tek_sample_interval = _try_float(non_empty[1])
            elif low0 == "horizontal units" and len(non_empty) >= 2:
                tek_h_unit_scale = _extract_unit_scale(non_empty[1], is_time=True)
            elif low0 == "vertical units" and len(non_empty) >= 2:
                tek_v_unit_scale = _extract_unit_scale(non_empty[1], is_time=False)
            continue

        # Generic header row (e.g., TIME,CH1,CH2 or Time (ms),TP_VOUT (mV))
        if not _is_numeric_data_row(cells):
            if any(k in low0 for k in ("time", "t ", "t(", "t[", "x", "sec", "ms", "us")) and len(non_empty) >= 2:
                header_idx = i
                if i + 1 < len(rows) and not _is_numeric_data_row(rows[i + 1]):
                    # Check if next row is a pure units row
                    next_low = [c.strip().lower() for c in rows[i + 1] if c.strip()]
                    if next_low and any(u in _TIME_UNIT_SCALES or u in _VOLT_UNIT_SCALES for u in next_low):
                        unit_idx = i + 1
            continue

        # First purely numeric row starts the data block
        if _is_numeric_data_row(cells):
            data_start_idx = i
            break

    if data_start_idx is None:
        raise ValueError(f"Could not locate numeric waveform data rows in {p.name}")

    # Determine active columns (exclude Rigol metadata columns Start/Increment)
    if header_idx is not None:
        raw_hdr = [c.strip() for c in rows[header_idx]]
        skip_cols = {idx for idx, h in enumerate(raw_hdr) if h.lower() in ("start", "increment", "")}
        active_cols = [idx for idx in range(len(raw_hdr)) if idx not in skip_cols]
    else:
        first_data = [c.strip() for c in rows[data_start_idx]]
        active_cols = [idx for idx, c in enumerate(first_data) if _try_float(c) is not None]
        raw_hdr = [f"col{idx}" for idx in range(len(first_data))]

    if len(active_cols) < 2:
        raise ValueError(f"Expected at least 1 time column + 1 voltage channel in {p.name}")

    time_col = active_cols[0]
    ch_cols = active_cols[1:]

    # Determine unit scales per column
    time_scale = tek_h_unit_scale
    if header_idx is not None:
        time_scale = _extract_unit_scale(raw_hdr[time_col], is_time=True)
    if unit_idx is not None and time_col < len(rows[unit_idx]):
        u_txt = rows[unit_idx][time_col].strip()
        if u_txt:
            time_scale = _extract_unit_scale(u_txt, is_time=True)

    ch_names: list[str] = []
    ch_scales: list[float] = []
    for pos, col_i in enumerate(ch_cols, start=1):
        h_name = raw_hdr[col_i] if col_i < len(raw_hdr) else f"CH{pos}"
        cname = _clean_channel_name(h_name, pos)
        scale = tek_v_unit_scale
        if header_idx is not None:
            s_hdr = _extract_unit_scale(h_name, is_time=False)
            if s_hdr != 1.0:
                scale = s_hdr
        if unit_idx is not None and col_i < len(rows[unit_idx]):
            u_txt = rows[unit_idx][col_i].strip()
            if u_txt:
                scale = _extract_unit_scale(u_txt, is_time=False)
        ch_names.append(cname)
        ch_scales.append(scale)

    # Parse numeric data rows
    t_vals: list[float] = []
    ch_bufs: list[list[float]] = [[] for _ in ch_cols]
    for row in rows[data_start_idx:]:
        if time_col >= len(row):
            continue
        tv = _try_float(row[time_col])
        if tv is None:
            continue
        vals: list[float] = []
        valid_row = True
        for col_i in ch_cols:
            if col_i >= len(row):
                valid_row = False
                break
            fv = _try_float(row[col_i])
            if fv is None:
                valid_row = False
                break
            vals.append(fv)
        if not valid_row:
            continue
        t_vals.append(tv)
        for buf, fv in zip(ch_bufs, vals):
            buf.append(fv)

    if len(t_vals) < 32:
        raise ValueError(f"Insufficient valid waveform samples ({len(t_vals)} < 32) in {p.name}")

    t_arr = np.asarray(t_vals, dtype=float)

    # Reconstruct Rigol Start + Index * Increment time axis when X column holds sample indices
    if fmt == "rigol" and rigol_inc is not None and rigol_inc > 0:
        diffs = np.diff(t_arr)
        is_index_seq = bool(np.allclose(diffs, 1.0, atol=1e-6))
        if is_index_seq:
            t0 = rigol_start if rigol_start is not None else 0.0
            t_arr = t0 + t_arr * rigol_inc
        else:
            t_arr = t_arr * time_scale
    else:
        t_arr = t_arr * time_scale

    # Tektronix fallback if time column was purely sample indices
    if fmt == "tektronix" and tek_sample_interval is not None and tek_sample_interval > 0:
        diffs = np.diff(t_arr)
        if bool(np.allclose(diffs, 1.0, atol=1e-6)):
            t_arr = t_arr * tek_sample_interval

    # Sort & deduplicate non-monotonic timestamps if needed
    order = np.argsort(t_arr, kind="mergesort")
    t_arr = t_arr[order]
    dt_vals = np.diff(t_arr)
    pos_dt = dt_vals[dt_vals > 0]
    if len(pos_dt) == 0:
        raise ValueError(f"Time axis in {p.name} has zero span / non-increasing timestamps.")
    dt_med = float(np.median(pos_dt))
    fs_hz = 1.0 / dt_med

    channels: dict[str, np.ndarray] = {}
    for cname, scale, buf in zip(ch_names, ch_scales, ch_bufs):
        arr = np.asarray(buf, dtype=float)[order] * scale
        channels[cname] = arr

    return {
        "file_name": p.name,
        "format_detected": fmt,
        "sample_count": int(len(t_arr)),
        "sample_rate_hz": round(fs_hz, 3),
        "duration_s": round(float(t_arr[-1] - t_arr[0]), 9),
        "time_s": t_arr,
        "channels": channels,
        "channel_names": list(channels.keys()),
    }


def analyze_waveform_channel(
    time_s: np.ndarray,
    voltage_v: np.ndarray,
    *,
    expected_freq_hz: float | None = None,
) -> dict[str, Any]:
    """Compute time-domain stats, Hann-window FFT THD%, rail clipping flags, and HF oscillation flag."""
    t = np.asarray(time_s, dtype=float)
    v = np.asarray(voltage_v, dtype=float)
    n = len(v)
    if n < 32 or len(t) != n:
        raise ValueError(f"Waveform array length mismatch or too short: len(t)={len(t)}, len(v)={n}")

    # Resample onto a uniform time grid if timestamps are slightly non-uniform (e.g. SPICE adaptive steps)
    dt_arr = np.diff(t)
    dt_med = float(np.median(dt_arr[dt_arr > 0]))
    if float(np.std(dt_arr)) > 0.02 * dt_med:
        n_uni = max(n, 2048)
        t_uni = np.linspace(float(t[0]), float(t[-1]), n_uni)
        v_uni = np.interp(t_uni, t, v)
    else:
        t_uni = t
        v_uni = v

    n_u = len(v_uni)
    dt = float((t_uni[-1] - t_uni[0]) / max(n_u - 1, 1))
    fs_hz = 1.0 / max(dt, 1e-15)

    dc_v = float(np.mean(v_uni))
    vmax_v = float(np.max(v_uni))
    vmin_v = float(np.min(v_uni))
    vpp_v = vmax_v - vmin_v
    vrms_ac_v = float(np.std(v_uni))

    # Pure DC rail / bias node (e.g. TP_VBIAS or TP_GND)
    if vpp_v < 0.03:
        return {
            "is_dc_only": True,
            "dc_v": round(dc_v, 4),
            "vpp_v": round(vpp_v, 4),
            "vmax_v": round(vmax_v, 4),
            "vmin_v": round(vmin_v, 4),
            "vrms_ac_v": round(vrms_ac_v, 5),
            "sample_rate_hz": round(fs_hz, 2),
            "fundamental_hz": 0.0,
            "thd_pct": 0.0,
            "clipping_top": False,
            "clipping_bottom": False,
            "top_plateau_ratio": 0.0,
            "bottom_plateau_ratio": 0.0,
            "hf_energy_ratio": 0.0,
            "high_freq_oscillation": False,
            "harmonics_dbc": [],
            "fft_freq_hz": [],
            "fft_mag_dbc": [],
        }

    # Hann-windowed single-sided FFT on AC-coupled waveform
    x = v_uni - dc_v
    win = np.hanning(n_u)
    spec = np.abs(np.fft.rfft(x * win))
    freqs = np.fft.rfftfreq(n_u, d=dt)
    df = float(freqs[1] - freqs[0]) if len(freqs) > 1 else 1.0

    # Fundamental bin localization
    min_bin = max(2, int(round(5.0 / max(df, 1e-9))))
    max_search_bin = max(min_bin + 1, len(spec) - 2)
    f0_bin = min_bin + int(np.argmax(spec[min_bin:max_search_bin]))
    if expected_freq_hz is not None and expected_freq_hz > 0:
        lo_b = max(min_bin, int(math.floor(expected_freq_hz * 0.85 / max(df, 1e-9))))
        hi_b = min(len(spec) - 2, int(math.ceil(expected_freq_hz * 1.15 / max(df, 1e-9))))
        if hi_b > lo_b:
            cand_bin = lo_b + int(np.argmax(spec[lo_b : hi_b + 1]))
            # Accept expected window peak if it carries meaningful signal (>= 15% of global peak)
            if spec[cand_bin] >= 0.15 * spec[f0_bin]:
                f0_bin = cand_bin

    # 3-point parabolic interpolation for refined fundamental frequency
    if 1 <= f0_bin < len(spec) - 1:
        y0, y1, y2 = float(spec[f0_bin - 1]), float(spec[f0_bin]), float(spec[f0_bin + 1])
        denom = y0 - 2.0 * y1 + y2
        delta = 0.5 * (y0 - y2) / denom if abs(denom) > 1e-18 else 0.0
        delta = float(np.clip(delta, -0.5, 0.5))
        f0_hz = float((f0_bin + delta) * df)
    else:
        f0_hz = float(freqs[f0_bin])

    # Aggregate harmonic powers P_1 .. P_10 using +-2 bin neighborhood (absorbs Hann main lobe)
    half_w = 2 if f0_bin >= 5 else 1
    power = spec ** 2

    def _band_power(center_freq: float) -> float:
        cb = int(round(center_freq / max(df, 1e-9)))
        if cb <= 1 or cb >= len(power) - 1:
            return 0.0
        lo = max(1, cb - half_w)
        hi = min(len(power), cb + half_w + 1)
        return float(np.sum(power[lo:hi]))

    p1 = max(_band_power(f0_hz), 1e-30)
    harm_sum = 0.0
    harmonics_dbc: list[dict[str, Any]] = []
    for k in range(1, 11):
        fk = k * f0_hz
        if fk >= 0.45 * fs_hz:
            break
        pk = _band_power(fk)
        if k >= 2:
            harm_sum += pk
        if k <= 6:
            dbc = 10.0 * math.log10(max(pk, 1e-30) / p1)
            harmonics_dbc.append({"order": k, "freq_hz": round(fk, 2), "level_dbc": round(dbc, 2)})

    thd_pct = 100.0 * math.sqrt(max(harm_sum, 0.0)) / math.sqrt(p1)

    # Top & bottom rail clipping detection (band occupancy + derivative flatness + THD anti-false-positive gate)
    clipping_top = False
    clipping_bottom = False
    top_plateau_ratio = 0.0
    bottom_plateau_ratio = 0.0
    if vpp_v >= 0.20:
        band_tol = max(0.015 * vpp_v, 0.015)
        top_mask = v_uni >= (vmax_v - band_tol)
        bot_mask = v_uni <= (vmin_v + band_tol)
        dv = np.abs(np.diff(v_uni))
        slope_ref = max(math.pi * max(f0_hz, 1.0) * vpp_v * dt, float(np.percentile(dv, 95)), 1e-6)
        flat_mask = dv <= max(0.14 * slope_ref, 0.015)

        top_band_ratio = float(np.mean(top_mask))
        bot_band_ratio = float(np.mean(bot_mask))
        top_plateau_ratio = float(np.mean(top_mask[:-1] & flat_mask))
        bottom_plateau_ratio = float(np.mean(bot_mask[:-1] & flat_mask))

        # Clean sine has top_band_ratio ~0.11 & THD < 1%; clipped rails exhibit elevated plateau & THD >= 3%
        clipping_top = bool(
            (top_band_ratio >= 0.24 and top_plateau_ratio >= 0.10)
            or (thd_pct >= 3.0 and (top_band_ratio >= 0.145 or top_plateau_ratio >= 0.075))
        )
        clipping_bottom = bool(
            (bot_band_ratio >= 0.24 and bottom_plateau_ratio >= 0.10)
            or (thd_pct >= 3.0 and (bot_band_ratio >= 0.145 or bottom_plateau_ratio >= 0.075))
        )

    # High-frequency parasitic oscillation detection (out-of-band energy above max(10*f0, 5kHz))
    hf_cut_hz = max(10.0 * f0_hz, 5000.0)
    hf_mask = (freqs >= hf_cut_hz) & (freqs <= 0.49 * fs_hz)
    p_hf = float(np.sum(power[hf_mask])) if np.any(hf_mask) else 0.0
    hf_energy_ratio = p_hf / p1
    high_freq_oscillation = bool(hf_energy_ratio >= 0.04)

    # Compact FFT spectrum for visualization (up to min(12*f0 or 25kHz, Nyquist))
    f_plot_max = min(max(12.0 * f0_hz, 2000.0), 0.49 * fs_hz)
    if high_freq_oscillation:
        f_plot_max = min(max(f_plot_max, 50_000.0), 0.49 * fs_hz)
    pmask = (freqs >= max(df, 1.0)) & (freqs <= f_plot_max)
    f_sub = freqs[pmask]
    s_sub = spec[pmask]
    ref_mag = max(float(spec[f0_bin]), 1e-12)
    dbc_sub = 20.0 * np.log10(np.maximum(s_sub, 1e-12) / ref_mag)
    # Keep <= 400 points for compact JSON/plot serialization
    if len(f_sub) > 400:
        stride = max(1, len(f_sub) // 400)
        f_sub = f_sub[::stride]
        dbc_sub = dbc_sub[::stride]

    return {
        "is_dc_only": False,
        "dc_v": round(dc_v, 4),
        "vpp_v": round(vpp_v, 4),
        "vmax_v": round(vmax_v, 4),
        "vmin_v": round(vmin_v, 4),
        "vrms_ac_v": round(vrms_ac_v, 5),
        "sample_rate_hz": round(fs_hz, 2),
        "fundamental_hz": round(f0_hz, 3),
        "thd_pct": round(thd_pct, 4),
        "clipping_top": clipping_top,
        "clipping_bottom": clipping_bottom,
        "top_plateau_ratio": round(top_plateau_ratio, 4),
        "bottom_plateau_ratio": round(bottom_plateau_ratio, 4),
        "hf_energy_ratio": round(hf_energy_ratio, 5),
        "high_freq_oscillation": high_freq_oscillation,
        "harmonics_dbc": harmonics_dbc,
        "fft_freq_hz": [round(float(x), 2) for x in f_sub],
        "fft_mag_dbc": [round(float(y), 2) for y in dbc_sub],
    }


def _infer_probe_name(channel_name: str) -> str | None:
    up = channel_name.strip().upper().replace(" ", "_")
    if "VBIAS" in up or "BIAS" in up:
        return "TP_VBIAS"
    if "S1" in up or "STAGE1" in up:
        return "TP_S1"
    if "VOUT" in up or "OUT" in up:
        return "TP_VOUT"
    if "GND" in up:
        return "TP_GND"
    return None


def build_bench_measurements_from_csv(
    *,
    csv_path: Path | str | None = None,
    probe_csvs: dict[str, Path | str] | None = None,
    channel_map: dict[str, str] | None = None,
    vcc_v: float = 5.0,
    vin_pp_v: float = 0.084,
    freq_hz: float = 100.0,
    expected_gain_vv: float | None = 50.0,
) -> dict[str, Any]:
    """Parse oscilloscope CSV(s) and build standard `bench_debugger` measurements + waveform telemetry."""
    if csv_path is None and not probe_csvs:
        raise ValueError("Provide either 'csv_path' or non-empty 'probe_csvs'.")

    parsed_files: list[dict[str, Any]] = []
    probe_waveforms: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    channel_analyses: dict[str, dict[str, Any]] = {}

    if probe_csvs:
        for tp_raw, p_path in probe_csvs.items():
            tp = str(tp_raw).strip().upper()
            parsed = parse_oscilloscope_csv(p_path)
            parsed_files.append(
                {
                    "probe": tp,
                    "file_name": parsed["file_name"],
                    "format_detected": parsed["format_detected"],
                    "sample_count": parsed["sample_count"],
                    "sample_rate_hz": parsed["sample_rate_hz"],
                }
            )
            first_ch = parsed["channel_names"][0]
            probe_waveforms[tp] = (parsed["time_s"], parsed["channels"][first_ch])
    else:
        assert csv_path is not None
        parsed = parse_oscilloscope_csv(csv_path)
        parsed_files.append(
            {
                "file_name": parsed["file_name"],
                "format_detected": parsed["format_detected"],
                "sample_count": parsed["sample_count"],
                "sample_rate_hz": parsed["sample_rate_hz"],
                "channel_names": parsed["channel_names"],
            }
        )
        cmap_norm = {str(k).strip().upper(): str(v).strip().upper() for k, v in (channel_map or {}).items()}
        ch_names = parsed["channel_names"]
        for idx, cname in enumerate(ch_names):
            tp = cmap_norm.get(cname.upper()) or _infer_probe_name(cname)
            if tp is None:
                if len(ch_names) == 1:
                    tp = "TP_VOUT"
                elif len(ch_names) == 2:
                    tp = ("TP_S1", "TP_VOUT")[idx]
                elif len(ch_names) >= 3 and idx < 3:
                    tp = ("TP_VBIAS", "TP_S1", "TP_VOUT")[idx]
            if tp is not None:
                probe_waveforms[tp] = (parsed["time_s"], parsed["channels"][cname])

    if not any(k in probe_waveforms for k in ("TP_VBIAS", "TP_S1", "TP_VOUT")):
        raise ValueError(f"No valid AFE probes mapped (TP_VBIAS/TP_S1/TP_VOUT). Mapped: {list(probe_waveforms.keys())}")

    probes_dict: dict[str, dict[str, Any]] = {}
    symptoms: set[str] = set()

    for tp, (t_arr, v_arr) in probe_waveforms.items():
        if tp == "TP_GND":
            continue
        an = analyze_waveform_channel(t_arr, v_arr, expected_freq_hz=freq_hz)
        channel_analyses[tp] = an
        if tp == "TP_VBIAS":
            probes_dict[tp] = {"dc_v": an["dc_v"]}
            if an["dc_v"] < 0.35 * vcc_v:
                symptoms.add("vbias_low")
            elif an["dc_v"] > 0.65 * vcc_v:
                symptoms.add("vbias_high")
        else:
            probes_dict[tp] = {
                "dc_v": an["dc_v"],
                "vpp_v": an["vpp_v"],
                "vmax_v": an["vmax_v"],
                "vmin_v": an["vmin_v"],
                "clipping_top": an["clipping_top"],
                "clipping_bottom": an["clipping_bottom"],
            }
            if an["clipping_top"] and an["clipping_bottom"]:
                symptoms.add("symmetric_clipping")
            elif an["clipping_top"]:
                symptoms.add("flat_top_clipping")
            elif an["clipping_bottom"]:
                symptoms.add("bottom_clipping")
            if an["high_freq_oscillation"]:
                symptoms.add("high_freq_oscillation")

    # Infer attenuated gain symptom when output is clean but far below expected linear swing
    vout_an = channel_analyses.get("TP_VOUT") or channel_analyses.get("TP_S1")
    if vout_an and expected_gain_vv is not None and expected_gain_vv > 0:
        expected_vpp = vin_pp_v * expected_gain_vv
        if (
            not vout_an["clipping_top"]
            and not vout_an["clipping_bottom"]
            and 0.05 < vout_an["vpp_v"] < 0.30 * expected_vpp
        ):
            symptoms.add("gain_too_low")
        elif vout_an["vpp_v"] <= 0.05 and channel_analyses.get("TP_S1", {}).get("vpp_v", 0.0) > 0.5:
            symptoms.add("stage2_dead")

    measurements = {
        "stimulus": {"vcc_v": float(vcc_v), "vin_pp_v": float(vin_pp_v), "freq_hz": float(freq_hz)},
        "probes": probes_dict,
        "symptoms": sorted(symptoms),
    }

    return {
        "parsed_files": parsed_files,
        "measurements": measurements,
        "channel_analyses": channel_analyses,
        "waveforms": probe_waveforms,
    }
