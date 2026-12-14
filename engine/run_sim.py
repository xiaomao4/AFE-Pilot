"""ngspice batch runner and structured .op / .ac / .tran waveform & metric extractor."""

from __future__ import annotations

import argparse
import json
import math
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from scipy.interpolate import interp1d

ERROR_PATTERNS = (
    re.compile(r"\berror\s*:", re.IGNORECASE),
    re.compile(r"\bfatal\b", re.IGNORECASE),
    re.compile(r"singular matrix", re.IGNORECASE),
    re.compile(r"timestep too small", re.IGNORECASE),
    re.compile(r"stepping failed", re.IGNORECASE),
    re.compile(r"meas.*failed", re.IGNORECASE),
)


@dataclass
class SimulationOutput:
    """Container holding JSON-serializable metrics and raw numpy waveform arrays."""

    ngspice_executable: str
    cir_path: str
    returncode: int
    stdout: str
    stderr: str
    op: dict[str, float]
    ac: dict[str, float]
    tran: dict[str, float]
    ac_wave: dict[str, np.ndarray]
    tran_wave: dict[str, np.ndarray]
    noise: dict[str, float] | None = None

    def summary_dict(self) -> dict[str, Any]:
        return {
            "ngspice_executable": self.ngspice_executable,
            "cir_path": self.cir_path,
            "returncode": self.returncode,
            "op": self.op,
            "ac": self.ac,
            "tran": self.tran,
            "noise": self.noise or {},
        }


def resolve_ngspice() -> str:
    exe = shutil.which("ngspice")
    if exe:
        return exe
    fallback = Path.home() / "tools" / "Spice64" / "bin" / "ngspice.exe"
    if fallback.exists():
        return str(fallback)
    raise FileNotFoundError("`ngspice` executable not found on PATH or ~/tools/Spice64/bin/ngspice.exe.")


def _extract_block(text: str, start_marker: str, end_marker: str) -> str:
    m = re.search(rf"{re.escape(start_marker)}(.*?){re.escape(end_marker)}", text, flags=re.DOTALL)
    return m.group(1) if m else text


def _parse_kv_floats(text: str, keys: tuple[str, ...]) -> dict[str, float]:
    out: dict[str, float] = {}
    for k in keys:
        m = re.search(rf"{re.escape(k)}\s*=\s*([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)", text)
        if m:
            out[k] = float(m.group(1))
    return out


def _compute_ac_metrics_from_dat(
    dat_path: Path,
    f_ref_hz: float,
) -> tuple[dict[str, float], dict[str, np.ndarray]]:
    if not dat_path.exists() or dat_path.stat().st_size == 0:
        raise RuntimeError(f"AC sweep output file missing or empty: {dat_path}")

    arr = np.loadtxt(dat_path, skiprows=1)
    if arr.ndim != 2 or arr.shape[1] < 4:
        raise RuntimeError(f"Unexpected ac_sweep.dat shape {arr.shape}")

    freq_hz = arr[:, 0]
    vm_s1_out = np.maximum(arr[:, 1], 1e-30)
    vm_out = np.maximum(arr[:, 2], 1e-30)
    vp_out_deg = np.degrees(arr[:, 3])

    mag_s1_db = 20.0 * np.log10(vm_s1_out)
    mag_out_db = 20.0 * np.log10(vm_out)

    # Interpolate passband gain at reference frequency
    log_f = np.log10(freq_hz)
    f_clamped = min(max(f_ref_hz, float(freq_hz[0])), float(freq_hz[-1]))
    gain_out_pb_db = float(interp1d(log_f, mag_out_db, kind="linear")(math.log10(f_clamped)))
    gain_s1_pb_db = float(interp1d(log_f, mag_s1_db, kind="linear")(math.log10(f_clamped)))

    max_out_db = float(np.max(mag_out_db))
    peaking_db = max(0.0, max_out_db - gain_out_pb_db)

    # Locate -3.0103 dB (1/sqrt(2)) half-power cutoff above passband reference
    ref_mag = float(10.0 ** (gain_out_pb_db / 20.0))
    target_db = gain_out_pb_db - 20.0 * math.log10(math.sqrt(2.0))
    mask = freq_hz >= f_clamped
    sub_f = freq_hz[mask]
    sub_db = mag_out_db[mask]
    below = np.where(sub_db <= target_db)[0]
    fc_interp_hz = float("nan")
    if len(below) > 0 and below[0] > 0:
        idx = int(below[0])
        interp_fn = interp1d(sub_db[idx - 1 : idx + 1], np.log10(sub_f[idx - 1 : idx + 1]), kind="linear")
        fc_interp_hz = float(10.0 ** float(interp_fn(target_db)))

    # Also estimate Stage-1 -3 dB upper cutoff to detect GBW rolloff
    s1_target_db = gain_s1_pb_db - 3.0103
    sub_s1_db = mag_s1_db[mask]
    s1_below = np.where(sub_s1_db <= s1_target_db)[0]
    s1_fc_hz = float("nan")
    if len(s1_below) > 0 and s1_below[0] > 0:
        idx = int(s1_below[0])
        interp_fn = interp1d(sub_s1_db[idx - 1 : idx + 1], np.log10(sub_f[idx - 1 : idx + 1]), kind="linear")
        s1_fc_hz = float(10.0 ** float(interp_fn(s1_target_db)))

    metrics = {
        "gain_s1_pb_db_dat": round(gain_s1_pb_db, 4),
        "gain_out_pb_db_dat": round(gain_out_pb_db, 4),
        "gain_out_pb_vv": round(ref_mag, 6),
        "max_out_db": round(max_out_db, 4),
        "peaking_db": round(peaking_db, 4),
        "f_3db_interp_hz": round(fc_interp_hz, 4) if math.isfinite(fc_interp_hz) else float("nan"),
        "stage1_f_3db_hz": round(s1_fc_hz, 2) if math.isfinite(s1_fc_hz) else float("nan"),
    }
    waves = {
        "freq_hz": freq_hz,
        "mag_s1_db": mag_s1_db,
        "mag_out_db": mag_out_db,
        "phase_out_deg": vp_out_deg,
    }
    return metrics, waves


def _compute_tran_metrics_from_dat(
    dat_path: Path,
    f_test_hz: float,
) -> tuple[dict[str, float], dict[str, np.ndarray]]:
    if not dat_path.exists() or dat_path.stat().st_size == 0:
        raise RuntimeError(f"Transient output file missing or empty: {dat_path}")

    arr = np.loadtxt(dat_path, skiprows=1)
    if arr.ndim != 2 or arr.shape[1] < 4:
        raise RuntimeError(f"Unexpected tran_wave.dat shape {arr.shape}")

    time_s = arr[:, 0]
    v_in = arr[:, 1]
    v_s1_out = arr[:, 2]
    v_out = arr[:, 3]

    # Resample onto uniform grid spanning an exact integer number of periods for accurate FFT THD
    period_s = 1.0 / f_test_hz
    t_span = float(time_s[-1] - time_s[0])
    n_cycles = max(1, int(math.floor(t_span / period_s + 1e-6)))
    t_end_exact = float(time_s[0]) + n_cycles * period_s
    t_end_exact = min(t_end_exact, float(time_s[-1]))

    n_samples = max(1024, n_cycles * 256)
    t_uni = np.linspace(float(time_s[0]), t_end_exact, n_samples, endpoint=False)
    v_uni = interp1d(time_s, v_out, kind="linear")(t_uni)
    v_ac = v_uni - float(np.mean(v_uni))

    fft_mag = np.abs(np.fft.rfft(v_ac))
    # Fundamental bin is exactly n_cycles (since t_uni spans exact integer n_cycles)
    fund_bin = n_cycles
    if fund_bin >= len(fft_mag) or fft_mag[fund_bin] < 1e-12:
        thd_pct = float("nan")
    else:
        # Sum harmonics 2..15 around their exact integer multiples
        harm_sq = 0.0
        for h in range(2, 16):
            b = h * fund_bin
            if b < len(fft_mag):
                harm_sq += float(fft_mag[b] ** 2)
        thd_pct = math.sqrt(harm_sq) / float(fft_mag[fund_bin]) * 100.0

    vout_max = float(np.max(v_out))
    vout_min = float(np.min(v_out))
    vout_pp = vout_max - vout_min
    vout_avg = float(np.mean(v_uni))
    vin_pp = float(np.max(v_in) - np.min(v_in))

    metrics = {
        "vin_pp_dat_v": round(vin_pp, 6),
        "vout_pp_dat_v": round(vout_pp, 6),
        "vout_max_dat_v": round(vout_max, 6),
        "vout_min_dat_v": round(vout_min, 6),
        "vout_avg_dat_v": round(vout_avg, 6),
        "thd_pct": round(thd_pct, 4) if math.isfinite(thd_pct) else float("nan"),
        "fft_cycles": n_cycles,
    }
    waves = {
        "time_s": time_s,
        "v_in": v_in,
        "v_s1_out": v_s1_out,
        "v_out": v_out,
    }
    return metrics, waves


def _compute_noise_metrics(
    stdout: str,
    noise_dat_path: Path,
    *,
    f_pass_low_hz: float,
    f_pass_high_hz: float,
    vout_pp_v: float,
) -> dict[str, float]:
    """Parse ngspice .noise totals & integrate passband output RMS noise and SNR."""
    noise_block = _extract_block(stdout, "=== NOISE_SUMMARY_BEGIN ===", "=== NOISE_SUMMARY_END ===")
    totals = _parse_kv_floats(noise_block, ("onoise_total", "inoise_total"))
    out: dict[str, float] = {}
    if "onoise_total" in totals:
        v_n_tot = float(totals["onoise_total"])
        out["v_noise_out_total_rms_v"] = v_n_tot
        out["v_noise_out_total_rms_uv"] = round(v_n_tot * 1e6, 4)
    if "inoise_total" in totals:
        v_in_tot = float(totals["inoise_total"])
        out["v_noise_in_total_rms_v"] = v_in_tot
        out["v_noise_in_total_rms_uv"] = round(v_in_tot * 1e6, 4)

    if noise_dat_path.exists() and noise_dat_path.stat().st_size > 0:
        arr = np.loadtxt(noise_dat_path, skiprows=1)
        if arr.ndim == 2 and arr.shape[1] >= 3:
            freq = arr[:, 0]
            # ngspice noise1 onoise_spectrum is in V/sqrt(Hz) (or V^2/Hz depending on sqr; check against onoise_total)
            onoise_col = np.maximum(arr[:, 1], 0.0)
            trapz_fn = getattr(np, "trapezoid", getattr(np, "trapz", None))
            integ_from_v_per_rthz = float(math.sqrt(max(0.0, float(trapz_fn(onoise_col ** 2, freq)))))
            integ_from_v2_per_hz = float(math.sqrt(max(0.0, float(trapz_fn(onoise_col, freq)))))
            # Auto-detect whether ngspice emitted V/sqrt(Hz) or V^2/Hz by matching onoise_total
            v_n_ref = out.get("v_noise_out_total_rms_v", integ_from_v_per_rthz)
            is_psd_v2 = abs(integ_from_v2_per_hz - v_n_ref) < abs(integ_from_v_per_rthz - v_n_ref)
            psd_v2 = onoise_col if is_psd_v2 else (onoise_col ** 2)

            mask = (freq >= f_pass_low_hz) & (freq <= f_pass_high_hz)
            if np.count_nonzero(mask) >= 2:
                pb_rms_v = float(math.sqrt(max(0.0, float(trapz_fn(psd_v2[mask], freq[mask])))))
            else:
                pb_rms_v = v_n_ref

            out["passband_low_hz"] = round(f_pass_low_hz, 3)
            out["passband_high_hz"] = round(f_pass_high_hz, 3)
            out["passband_noise_out_rms_v"] = pb_rms_v
            out["passband_noise_out_rms_uv"] = round(pb_rms_v * 1e6, 4)
            out["spot_noise_out_midband_nv_rthz"] = round(
                float(math.sqrt(max(0.0, float(np.median(psd_v2[mask]))))) * 1e9 if np.count_nonzero(mask) >= 1 else 0.0,
                3,
            )

    # Compute RMS signal voltage and SNR (both total integrated and passband integrated)
    v_sig_rms = (vout_pp_v / (2.0 * math.sqrt(2.0))) if (math.isfinite(vout_pp_v) and vout_pp_v > 0) else float("nan")
    if math.isfinite(v_sig_rms):
        out["v_sig_out_rms_v"] = round(v_sig_rms, 6)
        tot_n = out.get("v_noise_out_total_rms_v", float("nan"))
        if math.isfinite(tot_n) and tot_n > 0:
            out["snr_total_db"] = round(20.0 * math.log10(v_sig_rms / tot_n), 3)
        pb_n = out.get("passband_noise_out_rms_v", float("nan"))
        if math.isfinite(pb_n) and pb_n > 0:
            out["snr_passband_db"] = round(20.0 * math.log10(v_sig_rms / pb_n), 3)
    return out


def run_spice_simulation(
    cir_path: Path,
    f_ref_hz: float = 100.0,
    f_test_hz: float = 100.0,
    ac_dat_name: str = "ac_sweep.dat",
    tran_dat_name: str = "tran_wave.dat",
    noise_dat_name: str = "noise_spec.dat",
    f_noise_pass_low_hz: float = 10.0,
    f_noise_pass_high_hz: float = 1000.0,
    timeout_s: float = 60.0,
) -> SimulationOutput:
    """Execute ngspice -b on a generated AFE .cir file and extract all .op/.ac/.noise/.tran results."""
    cir_path = cir_path.resolve()
    work_dir = cir_path.parent
    ac_dat_path = work_dir / ac_dat_name
    tran_dat_path = work_dir / tran_dat_name
    noise_dat_path = work_dir / noise_dat_name

    for stale in (ac_dat_path, tran_dat_path, noise_dat_path):
        if stale.exists():
            stale.unlink()

    ngspice_exe = resolve_ngspice()
    proc = subprocess.run(
        [ngspice_exe, "-b", cir_path.name],
        cwd=work_dir,
        capture_output=True,
        text=True,
        timeout=timeout_s,
    )

    stdout = proc.stdout or ""
    stderr = proc.stderr or ""
    combined = stdout + "\n" + stderr

    if proc.returncode != 0:
        raise RuntimeError(f"ngspice exited with code {proc.returncode}:\n{combined}")

    for pat in ERROR_PATTERNS:
        m = pat.search(combined)
        if m:
            low_comb = combined.lower()
            if "stepping failed" in m.group(0).lower() and (
                "source stepping completed" in low_comb or "transient op finished successfully" in low_comb
            ):
                continue
            raise RuntimeError(f"ngspice reported error/convergence issue `{m.group(0)}`:\n{combined}")

    op_block = _extract_block(stdout, "=== OP_SUMMARY_BEGIN ===", "=== OP_SUMMARY_END ===")
    ac_block = _extract_block(stdout, "=== AC_SUMMARY_BEGIN ===", "=== AC_SUMMARY_END ===")
    tran_block = _extract_block(stdout, "=== TRAN_SUMMARY_BEGIN ===", "=== TRAN_SUMMARY_END ===")

    op_vals = _parse_kv_floats(op_block, ("v(vcc)", "v(vbias)", "v(s1_inp)", "v(s1_out)", "v(out)"))
    ac_meas = _parse_kv_floats(ac_block, ("gain_s1_pb_db", "gain_out_pb_db", "f_3db_hz"))
    tran_meas = _parse_kv_floats(
        tran_block, ("vin_pp", "s1_out_pp", "vout_pp", "vout_max", "vout_min", "vout_avg")
    )

    ac_dat_metrics, ac_wave = _compute_ac_metrics_from_dat(ac_dat_path, f_ref_hz=f_ref_hz)
    tran_dat_metrics, tran_wave = _compute_tran_metrics_from_dat(tran_dat_path, f_test_hz=f_test_hz)

    ac_merged = {**ac_dat_metrics, **ac_meas}
    tran_merged = {**tran_dat_metrics, **tran_meas}

    vout_pp_for_snr = float(tran_merged.get("vout_pp", tran_merged.get("vout_pp_dat_v", float("nan"))))
    noise_metrics = (
        _compute_noise_metrics(
            stdout,
            noise_dat_path,
            f_pass_low_hz=f_noise_pass_low_hz,
            f_pass_high_hz=f_noise_pass_high_hz,
            vout_pp_v=vout_pp_for_snr,
        )
        if ("=== NOISE_SUMMARY_BEGIN ===" in stdout or noise_dat_path.exists())
        else {}
    )

    return SimulationOutput(
        ngspice_executable=ngspice_exe,
        cir_path=str(cir_path),
        returncode=proc.returncode,
        stdout=stdout,
        stderr=stderr,
        op=op_vals,
        ac=ac_merged,
        tran=tran_merged,
        ac_wave=ac_wave,
        tran_wave=tran_wave,
        noise=noise_metrics,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Run ngspice -b on AFE netlist and print parsed metrics")
    parser.add_argument("--cir", type=Path, required=True, help="Path to .cir netlist")
    parser.add_argument("--f-test", type=float, default=100.0, help="Transient sine frequency (Hz)")
    parser.add_argument("--out", type=Path, default=None, help="Optional JSON output path")
    args = parser.parse_args()

    res = run_spice_simulation(args.cir, f_ref_hz=args.f_test, f_test_hz=args.f_test)
    summary = res.summary_dict()
    text = json.dumps(summary, indent=2, ensure_ascii=False)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
