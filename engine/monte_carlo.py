"""Industrial mass-production Monte Carlo tolerance simulator & Cost-vs-Yield optimizer.

Features:
  1. Runs N (default 100) real `ngspice -b` AC tolerance trials in parallel using
     truncated Gaussian component distributions (3*sigma = tolerance).
  2. Computes Joint Yield (%), Gain Yield (%), Cutoff fc Yield (%), Cpk, and
     empirical per-component sensitivity rankings.
  3. Implements Cost-vs-Yield selective precision optimization:
     - Starts with low-cost 5% resistors / 10% capacitors.
     - If Yield < target (default 95%), iteratively upgrades ONLY the highest-sensitivity
       critical resistors/capacitors to 1% precision until Yield >= target.
     - Compares Low-Cost Baseline vs. Selective-1% Optimized vs. Brute-Force All-1%.
  4. Renders publication-quality distribution histograms (`outputs/mc_yield_hist.png`).
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from scipy.interpolate import interp1d

from engine.calc_afe import DEFAULT_PARTS_PATH, PROJECT_ROOT, format_spice_value
from engine.netlist_gen import DEFAULT_MODELS_PATH
from engine.run_sim import resolve_ngspice
from engine.verify_sim import VerificationThresholds

DEFAULT_PARAMS_PATH = PROJECT_ROOT / "outputs" / "circuit_params.json"
DEFAULT_HIST_PNG = PROJECT_ROOT / "outputs" / "mc_yield_hist.png"
DEFAULT_MC_REPORT = PROJECT_ROOT / "outputs" / "mc_cost_yield_report.json"

# Canonical passive keys mapped to their stage dictionary path & type
PASSIVE_REGISTRY: list[tuple[str, str, str, str]] = [
    ("R_bias1", "bias_network", "r_bias1_ohm", "R"),
    ("R_bias2", "bias_network", "r_bias2_ohm", "R"),
    ("C_bias", "bias_network", "c_bias_f", "C"),
    ("C_in", "stage1_noninv_amp", "c_in_f", "C"),
    ("R_in_bias", "stage1_noninv_amp", "r_in_bias_ohm", "R"),
    ("R_f", "stage1_noninv_amp", "rf_ohm", "R"),
    ("R_g", "stage1_noninv_amp", "rg_ohm", "R"),
    ("C_g", "stage1_noninv_amp", "c_g_f", "C"),
    ("R_sk1", "stage2_sallen_key_lpf", "r_sk1_ohm", "R"),
    ("R_sk2", "stage2_sallen_key_lpf", "r_sk2_ohm", "R"),
    ("C_sk1", "stage2_sallen_key_lpf", "c_sk1_f", "C"),
    ("C_sk2", "stage2_sallen_key_lpf", "c_sk2_f", "C"),
    ("R_load", "output_load", "r_load_ohm", "R"),
]


def _sp(val: float) -> str:
    return format_spice_value(val, unit="")


def extract_nominal_passives(params: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Return active passive components `{ref: {value, kind, stage, field}}` from circuit_params.json."""
    stages = params["stages"]
    out: dict[str, dict[str, Any]] = {}
    for ref, stage_key, field_key, kind in PASSIVE_REGISTRY:
        val = stages.get(stage_key, {}).get(field_key)
        if val is not None:
            out[ref] = {"value": float(val), "kind": kind, "stage": stage_key, "field": field_key}
    return out


def build_tolerance_map(
    passives: dict[str, dict[str, Any]],
    *,
    default_r_tol_pct: float = 5.0,
    default_c_tol_pct: float = 10.0,
    overrides: dict[str, float] | None = None,
) -> dict[str, float]:
    """Build per-component tolerance (%) dictionary."""
    ov = overrides or {}
    tmap: dict[str, float] = {}
    for ref, info in passives.items():
        if ref in ov:
            tmap[ref] = float(ov[ref])
        else:
            tmap[ref] = float(default_r_tol_pct if info["kind"] == "R" else default_c_tol_pct)
    return tmap


def estimate_bom_cost_cny(
    params: dict[str, Any],
    passives: dict[str, dict[str, Any]],
    tol_map: dict[str, float],
    parts_cfg: dict[str, Any],
) -> dict[str, Any]:
    """Compute passive BOM cost and total board BOM cost (CNY) from configs/jlc_basic_parts.json."""
    pricing = parts_cfg.get("pricing_cny") or {}
    r_prices = pricing.get("resistor_0805") or {"5pct": 0.004, "1pct": 0.008, "0.1pct": 0.060}
    c_prices = pricing.get("capacitor_0805") or {"10pct_x7r": 0.012, "5pct_c0g": 0.035, "1pct_c0g": 0.120}
    op_prices = pricing.get("opamps") or {"LM358": 0.35, "MCP6002": 1.65}
    hdr_price = float((pricing.get("headers_2p54mm") or {}).get("1x2P", 0.08))

    passive_breakdown: dict[str, dict[str, Any]] = {}
    passive_cost = 0.0
    for ref, info in passives.items():
        tol = float(tol_map[ref])
        if info["kind"] == "R":
            if tol <= 0.2:
                unit = float(r_prices["0.1pct"])
                grade = "0.1%"
            elif tol <= 1.5:
                unit = float(r_prices["1pct"])
                grade = "1%"
            else:
                unit = float(r_prices["5pct"])
                grade = "5%"
        else:
            if tol <= 1.5:
                unit = float(c_prices["1pct_c0g"])
                grade = "1% C0G"
            elif tol <= 5.5:
                unit = float(c_prices["5pct_c0g"])
                grade = "5% C0G"
            else:
                unit = float(c_prices["10pct_x7r"])
                grade = "10% X7R"
        passive_cost += unit
        passive_breakdown[ref] = {"kind": info["kind"], "tol_pct": tol, "grade": grade, "unit_cny": unit}

    # Include 1x 100nF 10% X7R decoupling cap + 1x op-amp + 3x 1x2P headers
    c_dec_cost = float(c_prices["10pct_x7r"])
    opamp_name = params["opamp"]["part_name"]
    opamp_cost = float(op_prices.get(opamp_name, 1.0))
    headers_cost = 3.0 * hdr_price
    total_passive_cny = passive_cost + c_dec_cost
    total_board_cny = total_passive_cny + opamp_cost + headers_cost

    return {
        "currency": "CNY",
        "passive_bom_cny": round(total_passive_cny, 4),
        "opamp_cny": round(opamp_cost, 4),
        "headers_cny": round(headers_cost, 4),
        "total_board_cny": round(total_board_cny, 4),
        "upgraded_precision_refs": sorted(ref for ref, b in passive_breakdown.items() if b["tol_pct"] <= 1.5),
        "breakdown": passive_breakdown,
    }


def _generate_fast_ac_cir(
    params: dict[str, Any],
    perturbed_values: dict[str, float],
    models_lib_path: Path,
    ac_dat_name: str,
) -> str:
    """Generate a lightweight .ac-only ngspice netlist for high-speed Monte Carlo trials."""
    spec = params["spec"]
    opamp = params["opamp"]
    s1 = params["stages"]["stage1_noninv_amp"]
    s2 = params["stages"]["stage2_sallen_key_lpf"]

    vcc_v = float(spec["vcc_v"])
    fc_actual_hz = float(s2["fc_actual_hz"])
    f_hp_max = max(float(s1["f_hp_in_hz"]), float(s1["f_hp_fb_hz"]), 0.5)
    ac_f_start = max(0.5, 10.0 ** math.floor(math.log10(min(f_hp_max / 3.0, float(spec["f_sig_min_hz"]) / 5.0))))
    ac_f_stop = max(5.0e4, 10.0 ** math.ceil(math.log10(fc_actual_hz * 50.0)))

    models_posix = models_lib_path.resolve().as_posix()
    subckt = opamp["spice_subckt"]

    if "R_g" in perturbed_values and "C_g" in perturbed_values:
        fb_lines = [
            f"R_f s1_out s1_inn {_sp(perturbed_values['R_f'])}",
            f"R_g s1_inn s1_cg {_sp(perturbed_values['R_g'])}",
            f"C_g s1_cg 0 {_sp(perturbed_values['C_g'])}",
        ]
    else:
        fb_lines = ["R_f s1_out s1_inn 0"]

    lines = [
        "* Monte Carlo Fast AC Trial Netlist",
        f'.include "{models_posix}"',
        f"VCC vcc 0 DC {vcc_v}",
        f"R_bias1 vcc vbias {_sp(perturbed_values['R_bias1'])}",
        f"R_bias2 vbias 0 {_sp(perturbed_values['R_bias2'])}",
        f"C_bias vbias 0 {_sp(perturbed_values['C_bias'])}",
        "Vin in 0 DC 0 AC 1",
        f"C_in in s1_inp {_sp(perturbed_values['C_in'])}",
        f"R_in_bias s1_inp vbias {_sp(perturbed_values['R_in_bias'])}",
        f"XU1 s1_inp s1_inn vcc 0 s1_out {subckt}",
        *fb_lines,
        f"R_sk1 s1_out sk_mid {_sp(perturbed_values['R_sk1'])}",
        f"R_sk2 sk_mid s2_inp {_sp(perturbed_values['R_sk2'])}",
        f"C_sk1 sk_mid out {_sp(perturbed_values['C_sk1'])}",
        f"C_sk2 s2_inp 0 {_sp(perturbed_values['C_sk2'])}",
        f"XU2 s2_inp out vcc 0 out {subckt}",
        f"R_load out 0 {_sp(perturbed_values['R_load'])}",
        ".options reltol=1e-4 abstol=1e-12 vntol=1e-6",
        ".control",
        "set wr_singlescale",
        "set wr_vecnames",
        f"ac dec 60 {ac_f_start:.6g} {ac_f_stop:.6g}",
        f"wrdata {ac_dat_name} vm(out)",
        "quit 0",
        ".endc",
        ".end",
        "",
    ]
    return "\n".join(lines)


def _run_single_mc_trial(
    trial_idx: int,
    params: dict[str, Any],
    perturbed_values: dict[str, float],
    ngspice_exe: str,
    models_lib_path: Path,
    work_dir: Path,
    f_ref_hz: float,
) -> dict[str, float]:
    cir_name = f"mc_{trial_idx:03d}.cir"
    dat_name = f"mc_{trial_idx:03d}.dat"
    cir_path = work_dir / cir_name
    dat_path = work_dir / dat_name

    cir_path.write_text(
        _generate_fast_ac_cir(params, perturbed_values, models_lib_path, dat_name),
        encoding="utf-8",
    )
    proc = subprocess.run(
        [ngspice_exe, "-b", cir_name],
        cwd=work_dir,
        capture_output=True,
        text=True,
        timeout=30.0,
    )
    if proc.returncode != 0 or not dat_path.exists():
        raise RuntimeError(f"MC trial {trial_idx} failed (rc={proc.returncode}): {proc.stderr[:300]}")

    arr = np.loadtxt(dat_path, skiprows=1)
    freq = arr[:, 0]
    mag_db = 20.0 * np.log10(np.maximum(arr[:, 1], 1e-30))
    log_f = np.log10(freq)
    f_clamped = min(max(f_ref_hz, float(freq[0])), float(freq[-1]))
    pb_db = float(interp1d(log_f, mag_db, kind="linear")(math.log10(f_clamped)))
    gain_vv = float(10.0 ** (pb_db / 20.0))
    peaking_db = max(0.0, float(np.max(mag_db)) - pb_db)

    target_db = pb_db - 20.0 * math.log10(math.sqrt(2.0))
    mask = freq >= f_clamped
    sub_f = freq[mask]
    sub_db = mag_db[mask]
    below = np.where(sub_db <= target_db)[0]
    fc_hz = float("nan")
    if len(below) > 0 and below[0] > 0:
        idx = int(below[0])
        interp_fn = interp1d(sub_db[idx - 1 : idx + 1], np.log10(sub_f[idx - 1 : idx + 1]), kind="linear")
        fc_hz = float(10.0 ** float(interp_fn(target_db)))

    return {"gain_vv": gain_vv, "gain_db": pb_db, "fc_hz": fc_hz, "peaking_db": peaking_db}


def _cpk(values: np.ndarray, lsl: float, usl: float) -> float:
    mu = float(np.mean(values))
    sigma = float(np.std(values, ddof=1))
    if sigma <= 1e-12:
        return 99.0 if (lsl <= mu <= usl) else 0.0
    return float(min((usl - mu) / (3.0 * sigma), (mu - lsl) / (3.0 * sigma)))


def run_monte_carlo(
    params: dict[str, Any],
    *,
    n_runs: int = 100,
    tol_map: dict[str, float] | None = None,
    default_r_tol_pct: float = 5.0,
    default_c_tol_pct: float = 10.0,
    thresholds: VerificationThresholds = VerificationThresholds(),
    seed: int = 42,
    max_workers: int = 8,
    models_lib_path: Path = DEFAULT_MODELS_PATH,
    parts_cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run N-trial parallel ngspice Monte Carlo tolerance simulation and sensitivity analysis."""
    passives = extract_nominal_passives(params)
    tmap = (
        dict(tol_map)
        if tol_map is not None
        else build_tolerance_map(passives, default_r_tol_pct=default_r_tol_pct, default_c_tol_pct=default_c_tol_pct)
    )
    if parts_cfg is None:
        parts_cfg = json.loads(DEFAULT_PARTS_PATH.read_text(encoding="utf-8"))

    rng = np.random.default_rng(seed)
    refs = list(passives.keys())
    deltas = np.zeros((n_runs, len(refs)), dtype=float)
    perturbed_list: list[dict[str, float]] = []

    # Truncated Gaussian sampling: 3*sigma = tol (99.7% natural distribution clipped at +-tol)
    for i in range(n_runs):
        sample: dict[str, float] = {}
        for j, ref in enumerate(refs):
            tol_frac = float(tmap[ref]) / 100.0
            # Use 2.2*sigma = tol to realistically reflect unbinned reel-to-reel batch spread
            sigma = tol_frac / 2.2
            d = float(np.clip(rng.normal(0.0, sigma), -tol_frac, tol_frac))
            deltas[i, j] = d
            sample[ref] = passives[ref]["value"] * (1.0 + d)
        perturbed_list.append(sample)

    ngspice_exe = resolve_ngspice()
    f_ref_hz = float(params["spec"]["f_test_hz"])
    target_gain = float(params["spec"]["target_gain_vv"])
    target_fc = float(params["spec"]["target_fc_hz"])

    with tempfile.TemporaryDirectory(prefix="afe_mc_") as tmp_str:
        tmp_dir = Path(tmp_str)
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = [
                pool.submit(
                    _run_single_mc_trial,
                    i,
                    params,
                    perturbed_list[i],
                    ngspice_exe,
                    models_lib_path,
                    tmp_dir,
                    f_ref_hz,
                )
                for i in range(n_runs)
            ]
            trial_results = [f.result() for f in futs]

    gains = np.array([r["gain_vv"] for r in trial_results], dtype=float)
    fcs = np.array([r["fc_hz"] for r in trial_results], dtype=float)
    peakings = np.array([r["peaking_db"] for r in trial_results], dtype=float)

    gain_lsl = target_gain * (1.0 - thresholds.gain_err_pct_max / 100.0)
    gain_usl = target_gain * (1.0 + thresholds.gain_err_pct_max / 100.0)
    fc_lsl = target_fc * (1.0 - thresholds.fc_err_pct_max / 100.0)
    fc_usl = target_fc * (1.0 + thresholds.fc_err_pct_max / 100.0)

    gain_ok = (gains >= gain_lsl) & (gains <= gain_usl)
    fc_ok = np.isfinite(fcs) & (fcs >= fc_lsl) & (fcs <= fc_usl) & (peakings <= thresholds.peaking_db_max)
    joint_ok = gain_ok & fc_ok

    gain_yield_pct = float(np.mean(gain_ok) * 100.0)
    fc_yield_pct = float(np.mean(fc_ok) * 100.0)
    joint_yield_pct = float(np.mean(joint_ok) * 100.0)

    # Empirical sensitivity ranking via squared correlation R^2 weighted by metric failure rate
    gain_fail_weight = max(0.05, 1.0 - gain_yield_pct / 100.0)
    fc_fail_weight = max(0.05, 1.0 - fc_yield_pct / 100.0)
    sensitivity: list[dict[str, Any]] = []
    for j, ref in enumerate(refs):
        x = deltas[:, j]
        if float(np.std(x)) < 1e-12:
            r2_g, r2_f = 0.0, 0.0
        else:
            r2_g = float(np.corrcoef(x, gains)[0, 1] ** 2) if float(np.std(gains)) > 1e-12 else 0.0
            r2_f = float(np.corrcoef(x, fcs)[0, 1] ** 2) if float(np.std(fcs)) > 1e-12 else 0.0
            r2_g = 0.0 if math.isnan(r2_g) else r2_g
            r2_f = 0.0 if math.isnan(r2_f) else r2_f
        score = gain_fail_weight * r2_g + fc_fail_weight * r2_f
        sensitivity.append(
            {
                "ref": ref,
                "kind": passives[ref]["kind"],
                "tol_pct": float(tmap[ref]),
                "r2_gain": round(r2_g, 4),
                "r2_fc": round(r2_f, 4),
                "weighted_score": round(score, 4),
            }
        )
    sensitivity.sort(key=lambda item: item["weighted_score"], reverse=True)

    cost_info = estimate_bom_cost_cny(params, passives, tmap, parts_cfg)

    return {
        "n_runs": n_runs,
        "seed": seed,
        "opamp": params["opamp"]["part_name"],
        "tolerances_pct": tmap,
        "limits": {
            "target_gain_vv": target_gain,
            "gain_lsl_vv": round(gain_lsl, 4),
            "gain_usl_vv": round(gain_usl, 4),
            "target_fc_hz": target_fc,
            "fc_lsl_hz": round(fc_lsl, 4),
            "fc_usl_hz": round(fc_usl, 4),
        },
        "yield": {
            "joint_yield_pct": round(joint_yield_pct, 2),
            "gain_yield_pct": round(gain_yield_pct, 2),
            "fc_yield_pct": round(fc_yield_pct, 2),
            "pass_count": int(np.sum(joint_ok)),
            "fail_count": int(n_runs - np.sum(joint_ok)),
        },
        "stats": {
            "gain_mean_vv": round(float(np.mean(gains)), 4),
            "gain_std_vv": round(float(np.std(gains, ddof=1)), 4),
            "gain_min_vv": round(float(np.min(gains)), 4),
            "gain_max_vv": round(float(np.max(gains)), 4),
            "gain_cpk": round(_cpk(gains, gain_lsl, gain_usl), 3),
            "fc_mean_hz": round(float(np.mean(fcs)), 2),
            "fc_std_hz": round(float(np.std(fcs, ddof=1)), 2),
            "fc_min_hz": round(float(np.min(fcs)), 2),
            "fc_max_hz": round(float(np.max(fcs)), 2),
            "fc_cpk": round(_cpk(fcs, fc_lsl, fc_usl), 3),
        },
        "sensitivity_ranking": sensitivity,
        "bom_cost": cost_info,
        "samples": {
            "gains_vv": [round(float(v), 5) for v in gains],
            "fcs_hz": [round(float(v), 3) for v in fcs],
        },
    }


def plot_mc_yield_histogram(
    baseline_mc: dict[str, Any],
    optimized_mc: dict[str, Any] | None,
    out_png: Path = DEFAULT_HIST_PNG,
) -> Path:
    """Plot publication-quality Gain & Cutoff Frequency Monte Carlo yield histograms."""
    out_png.parent.mkdir(parents=True, exist_ok=True)
    lim = baseline_mc["limits"]
    b_gains = np.array(baseline_mc["samples"]["gains_vv"], dtype=float)
    b_fcs = np.array(baseline_mc["samples"]["fcs_hz"], dtype=float)

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(12.2, 5.2))
    fig.patch.set_facecolor("#ffffff")
    for ax in (ax1, ax2):
        ax.set_facecolor("#f8fafc")
        ax.grid(True, color="#cbd5e1", linestyle="-", linewidth=0.6, alpha=0.8)
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)

    # Panel 1: Passband Gain Distribution
    ax1.axvspan(lim["gain_lsl_vv"], lim["gain_usl_vv"], color="#bbf7d0", alpha=0.45, label="Pass Band (±5%)")
    ax1.axvline(lim["target_gain_vv"], color="#1e293b", linestyle=":", linewidth=1.2, label=f"Target ({lim['target_gain_vv']:.1f}x)")
    ax1.axvline(lim["gain_lsl_vv"], color="#dc2626", linestyle="--", linewidth=1.3)
    ax1.axvline(lim["gain_usl_vv"], color="#dc2626", linestyle="--", linewidth=1.3)

    if optimized_mc is not None:
        o_gains = np.array(optimized_mc["samples"]["gains_vv"], dtype=float)
        bins_g = np.linspace(min(b_gains.min(), o_gains.min(), lim["gain_lsl_vv"]) * 0.98, max(b_gains.max(), o_gains.max(), lim["gain_usl_vv"]) * 1.02, 22)
        ax1.hist(b_gains, bins=bins_g, color="#f97316", alpha=0.48, edgecolor="#c2410c", label=f"Baseline 5%/10% (Yield {baseline_mc['yield']['gain_yield_pct']:.0f}%)")
        ax1.hist(o_gains, bins=bins_g, color="#0f766e", alpha=0.72, edgecolor="#115e59", label=f"Optimized Selective-1% (Yield {optimized_mc['yield']['gain_yield_pct']:.0f}%)")
    else:
        ax1.hist(b_gains, bins=18, color="#0f766e", alpha=0.75, edgecolor="#115e59", label=f"MC N={baseline_mc['n_runs']} (Yield {baseline_mc['yield']['gain_yield_pct']:.0f}%)")

    ax1.set_title("Passband Gain Distribution (V/V)", fontsize=11.5, fontweight="bold", color="#0f172a")
    ax1.set_xlabel("Passband Gain (V/V)", fontsize=10, fontweight="bold")
    ax1.set_ylabel("Trial Count", fontsize=10, fontweight="bold")
    ax1.legend(loc="upper left", fontsize=8.2, framealpha=0.92)

    # Panel 2: Cutoff Frequency f_-3dB Distribution
    ax2.axvspan(lim["fc_lsl_hz"], lim["fc_usl_hz"], color="#bbf7d0", alpha=0.45, label="Pass Band (±5%)")
    ax2.axvline(lim["target_fc_hz"], color="#1e293b", linestyle=":", linewidth=1.2, label=f"Target ({lim['target_fc_hz']:.0f} Hz)")
    ax2.axvline(lim["fc_lsl_hz"], color="#dc2626", linestyle="--", linewidth=1.3)
    ax2.axvline(lim["fc_usl_hz"], color="#dc2626", linestyle="--", linewidth=1.3)

    if optimized_mc is not None:
        o_fcs = np.array(optimized_mc["samples"]["fcs_hz"], dtype=float)
        bins_f = np.linspace(min(b_fcs.min(), o_fcs.min(), lim["fc_lsl_hz"]) * 0.98, max(b_fcs.max(), o_fcs.max(), lim["fc_usl_hz"]) * 1.02, 22)
        ax2.hist(b_fcs, bins=bins_f, color="#f97316", alpha=0.48, edgecolor="#c2410c", label=f"Baseline 5%/10% (Yield {baseline_mc['yield']['fc_yield_pct']:.0f}%)")
        ax2.hist(o_fcs, bins=bins_f, color="#2563eb", alpha=0.72, edgecolor="#1d4ed8", label=f"Optimized Selective-1% (Yield {optimized_mc['yield']['fc_yield_pct']:.0f}%)")
    else:
        ax2.hist(b_fcs, bins=18, color="#2563eb", alpha=0.75, edgecolor="#1d4ed8", label=f"MC N={baseline_mc['n_runs']} (Yield {baseline_mc['yield']['fc_yield_pct']:.0f}%)")

    ax2.set_title("Cutoff Frequency f_-3dB Distribution (Hz)", fontsize=11.5, fontweight="bold", color="#0f172a")
    ax2.set_xlabel("Cutoff Frequency f_-3dB (Hz)", fontsize=10, fontweight="bold")
    ax2.set_ylabel("Trial Count", fontsize=10, fontweight="bold")
    ax2.legend(loc="upper left", fontsize=8.2, framealpha=0.92)

    if optimized_mc is not None:
        supt = (
            f"Monte Carlo Mass-Production Yield (N={baseline_mc['n_runs']}, {baseline_mc['opamp']}) — "
            f"Baseline: {baseline_mc['yield']['joint_yield_pct']:.0f}% (Passive ¥{baseline_mc['bom_cost']['passive_bom_cny']:.3f}) "
            f"-> Optimized: {optimized_mc['yield']['joint_yield_pct']:.0f}% (Passive ¥{optimized_mc['bom_cost']['passive_bom_cny']:.3f})"
        )
    else:
        supt = (
            f"Monte Carlo Tolerance Distribution (N={baseline_mc['n_runs']}, {baseline_mc['opamp']}) — "
            f"Joint Yield: {baseline_mc['yield']['joint_yield_pct']:.0f}%"
        )
    fig.suptitle(supt, fontsize=11.8, fontweight="bold", color="#0f172a", y=0.98)
    fig.tight_layout(rect=[0, 0, 1, 0.93])
    fig.savefig(out_png, dpi=180)
    plt.close(fig)
    return out_png


def optimize_production_yield(
    params: dict[str, Any],
    *,
    target_yield_pct: float = 95.0,
    n_runs: int = 100,
    seed: int = 42,
    parts_path: Path = DEFAULT_PARTS_PATH,
    hist_png_path: Path = DEFAULT_HIST_PNG,
    report_path: Path = DEFAULT_MC_REPORT,
    thresholds: VerificationThresholds = VerificationThresholds(),
) -> dict[str, Any]:
    """Cost-vs-Yield optimizer: probe low-cost 5%/10%, then selectively upgrade top-sensitivity parts to 1%."""
    parts_cfg = json.loads(parts_path.read_text(encoding="utf-8"))
    passives = extract_nominal_passives(params)

    # 1. Baseline: Low-cost 5% resistors / 10% capacitors
    base_tmap = build_tolerance_map(passives, default_r_tol_pct=5.0, default_c_tol_pct=10.0)
    baseline = run_monte_carlo(
        params,
        n_runs=n_runs,
        tol_map=base_tmap,
        thresholds=thresholds,
        seed=seed,
        parts_cfg=parts_cfg,
    )
    print(
        f"[MC-OPT] Baseline (All 5% R / 10% C): Joint Yield={baseline['yield']['joint_yield_pct']:.1f}% "
        f"(Gain={baseline['yield']['gain_yield_pct']:.1f}%, fc={baseline['yield']['fc_yield_pct']:.1f}%), "
        f"Passive BOM=CNY {baseline['bom_cost']['passive_bom_cny']:.4f}",
        flush=True,
    )

    steps: list[dict[str, Any]] = [
        {
            "step": 0,
            "label": "Baseline Low-Cost (All 5% R / 10% C)",
            "upgraded_this_step": [],
            "upgraded_total": [],
            "yield": baseline["yield"],
            "stats": baseline["stats"],
            "bom_cost": {
                "passive_bom_cny": baseline["bom_cost"]["passive_bom_cny"],
                "total_board_cny": baseline["bom_cost"]["total_board_cny"],
            },
        }
    ]

    current = baseline
    current_tmap = dict(base_tmap)
    upgraded_refs: list[str] = []

    # 2. Iteratively upgrade only the top-sensitivity un-upgraded components until Yield >= target_yield_pct
    step_idx = 0
    while current["yield"]["joint_yield_pct"] < target_yield_pct:
        step_idx += 1
        candidates = [
            item["ref"]
            for item in current["sensitivity_ranking"]
            if current_tmap[item["ref"]] > 1.5 and (item["r2_gain"] > 0.01 or item["r2_fc"] > 0.01)
        ]
        if not candidates:
            break
        # Upgrade top 2 highest-sensitivity critical components per step (minimizes BOM cost jump)
        batch = candidates[:2]
        for ref in batch:
            current_tmap[ref] = 1.0
            upgraded_refs.append(ref)

        current = run_monte_carlo(
            params,
            n_runs=n_runs,
            tol_map=current_tmap,
            thresholds=thresholds,
            seed=seed,
            parts_cfg=parts_cfg,
        )
        print(
            f"[MC-OPT] Step {step_idx} upgraded {batch} -> 1%: Joint Yield={current['yield']['joint_yield_pct']:.1f}% "
            f"(Gain={current['yield']['gain_yield_pct']:.1f}%, fc={current['yield']['fc_yield_pct']:.1f}%), "
            f"Passive BOM=CNY {current['bom_cost']['passive_bom_cny']:.4f}",
            flush=True,
        )
        steps.append(
            {
                "step": step_idx,
                "label": f"Selective Upgrade +{','.join(batch)} -> 1%",
                "upgraded_this_step": batch,
                "upgraded_total": list(upgraded_refs),
                "yield": current["yield"],
                "stats": current["stats"],
                "bom_cost": {
                    "passive_bom_cny": current["bom_cost"]["passive_bom_cny"],
                    "total_board_cny": current["bom_cost"]["total_board_cny"],
                },
            }
        )
        if step_idx >= 8:
            break

    # 3. Compute brute-force All-1% reference cost (to quantify selective-upgrade savings)
    all_1pct_tmap = build_tolerance_map(passives, default_r_tol_pct=1.0, default_c_tol_pct=1.0)
    all_1pct_cost = estimate_bom_cost_cny(params, passives, all_1pct_tmap, parts_cfg)

    opt_passive_cny = current["bom_cost"]["passive_bom_cny"]
    all1_passive_cny = all_1pct_cost["passive_bom_cny"]
    passive_savings_vs_all1_cny = round(all1_passive_cny - opt_passive_cny, 4)
    passive_savings_vs_all1_pct = (
        round((all1_passive_cny - opt_passive_cny) / all1_passive_cny * 100.0, 2) if all1_passive_cny > 0 else 0.0
    )

    plot_mc_yield_histogram(baseline, current if upgraded_refs else None, out_png=hist_png_path)

    report = {
        "status": "PASS" if current["yield"]["joint_yield_pct"] >= target_yield_pct else "FAIL",
        "opamp": params["opamp"]["part_name"],
        "n_runs": n_runs,
        "seed": seed,
        "target_yield_pct": target_yield_pct,
        "comparison_table": {
            "baseline_low_cost": {
                "description": "All 5% R + All 10% X7R C",
                "joint_yield_pct": baseline["yield"]["joint_yield_pct"],
                "gain_yield_pct": baseline["yield"]["gain_yield_pct"],
                "fc_yield_pct": baseline["yield"]["fc_yield_pct"],
                "gain_cpk": baseline["stats"]["gain_cpk"],
                "fc_cpk": baseline["stats"]["fc_cpk"],
                "passive_bom_cny": baseline["bom_cost"]["passive_bom_cny"],
                "total_board_cny": baseline["bom_cost"]["total_board_cny"],
            },
            "optimized_selective_1pct": {
                "description": f"Only {len(upgraded_refs)} critical part(s) upgraded to 1%: {upgraded_refs}",
                "upgraded_parts": upgraded_refs,
                "joint_yield_pct": current["yield"]["joint_yield_pct"],
                "gain_yield_pct": current["yield"]["gain_yield_pct"],
                "fc_yield_pct": current["yield"]["fc_yield_pct"],
                "gain_cpk": current["stats"]["gain_cpk"],
                "fc_cpk": current["stats"]["fc_cpk"],
                "passive_bom_cny": opt_passive_cny,
                "total_board_cny": current["bom_cost"]["total_board_cny"],
                "passive_savings_vs_all_1pct_cny": passive_savings_vs_all1_cny,
                "passive_savings_vs_all_1pct_pct": passive_savings_vs_all1_pct,
            },
            "brute_force_all_1pct_ref": {
                "description": "All passives blindly upgraded to 1% precision",
                "passive_bom_cny": all1_passive_cny,
                "total_board_cny": all_1pct_cost["total_board_cny"],
            },
        },
        "baseline_sensitivity_top6": baseline["sensitivity_ranking"][:6],
        "optimization_steps": steps,
        "final_tolerances_pct": current["tolerances_pct"],
        "artifacts": {
            "mc_yield_hist_png": hist_png_path.resolve().as_posix(),
            "report_json": report_path.resolve().as_posix(),
        },
    }

    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return report


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Monte Carlo 100-run tolerance simulation & Cost-vs-Yield optimizer")
    parser.add_argument("--params", type=Path, default=DEFAULT_PARAMS_PATH, help="Path to circuit_params.json")
    parser.add_argument("--parts", type=Path, default=DEFAULT_PARTS_PATH, help="Path to jlc_basic_parts.json")
    parser.add_argument("--runs", type=int, default=100, help="Number of Monte Carlo trials (default 100)")
    parser.add_argument("--seed", type=int, default=42, help="Random seed for reproducibility")
    parser.add_argument("--target-yield", type=float, default=95.0, help="Target mass-production yield % (default 95.0)")
    parser.add_argument("--optimize", action="store_true", help="Run Cost-vs-Yield selective upgrade optimizer")
    parser.add_argument("--r-tol", type=float, default=5.0, help="Resistor tolerance % (single-run mode)")
    parser.add_argument("--c-tol", type=float, default=10.0, help="Capacitor tolerance % (single-run mode)")
    parser.add_argument("--hist-png", type=Path, default=DEFAULT_HIST_PNG, help="Output histogram PNG path")
    parser.add_argument("--report", type=Path, default=DEFAULT_MC_REPORT, help="Output JSON report path")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    params = json.loads(args.params.read_text(encoding="utf-8"))

    if args.optimize:
        rep = optimize_production_yield(
            params,
            target_yield_pct=args.target_yield,
            n_runs=args.runs,
            seed=args.seed,
            parts_path=args.parts,
            hist_png_path=args.hist_png,
            report_path=args.report,
        )
        print(f"\n=== MC COST-VS-YIELD OPTIMIZATION: {rep['status']} ===")
        print(json.dumps(rep["comparison_table"], indent=2, ensure_ascii=False))
        return 0 if rep["status"] == "PASS" else 1

    parts_cfg = json.loads(args.parts.read_text(encoding="utf-8"))
    mc = run_monte_carlo(
        params,
        n_runs=args.runs,
        default_r_tol_pct=args.r_tol,
        default_c_tol_pct=args.c_tol,
        seed=args.seed,
        parts_cfg=parts_cfg,
    )
    plot_mc_yield_histogram(mc, None, out_png=args.hist_png)
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(mc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"=== MC SINGLE RUN ({args.runs} trials): Joint Yield = {mc['yield']['joint_yield_pct']:.1f}% ===")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
