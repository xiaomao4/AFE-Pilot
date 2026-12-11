"""Precision Noise Budget & Full-Temperature DC Offset / Thermal Drift Analyzer (Phase 9B).

Performs two rigorous precision analog engineering audits:
  1. Stage-by-Stage Noise Budget (cross-checked against real `ngspice-47 .noise`):
     Decomposes total integrated output noise into 4 physical sources:
       - Op-amp input voltage noise (e_n, Stage 1 + Stage 2 noise gain)
       - Op-amp input current noise (i_n across Stage 1/2 source & feedback impedances)
       - Gain-stage resistor Johnson thermal noise (R_f, R_g, R_in_bias)
       - Filter-stage resistor Johnson thermal noise (R_sk1, R_sk2)
     Cross-validates RSS sum against real `ngspice-47 .noise` total output noise,
     identifies the dominant noise bottleneck (e.g. RESISTOR_THERMAL_NOISE_DOMINANT),
     and recommends quantitative impedance scaling or lower-noise op-amp upgrades.
  2. Full-Temperature DC Offset & Thermal Drift Budget (default -20C to +85C vs 25C ref):
     Combines Vos(25C), dVos/dT thermal drift, temperature-doubling Ib*DeltaR drop,
     and resistor TCR gain drift; compares general-purpose (MCP6002) against zero-drift
     chopper (OPA2333, domestic GS8552 / TP5552) and ultra-low-noise (OPA2376) op-amps
     in RTI uV, %FS, and equivalent 16-bit ENOB loss.

Outputs:
  - `outputs/precision_error_budget_report.json`
  - `outputs/precision_error_budget_chart.png`
"""

from __future__ import annotations

import argparse
import copy
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sys
import tempfile
from typing import Any

import numpy as np

from engine.calc_afe import AFESpec, DEFAULT_PARTS_PATH, PROJECT_ROOT, design_afe, load_parts_catalog
from engine.netlist_gen import DEFAULT_MODELS_PATH, generate_netlist_text
from engine.run_sim import run_spice_simulation

DEFAULT_PARAMS_PATH = PROJECT_ROOT / "outputs" / "circuit_params.json"
DEFAULT_BUDGET_JSON = PROJECT_ROOT / "outputs" / "precision_error_budget_report.json"
DEFAULT_BUDGET_PNG = PROJECT_ROOT / "outputs" / "precision_error_budget_chart.png"

K_BOLTZMANN = 1.380649e-23
SPICE_TNOM_K = 300.15  # ngspice default TNOM = 27 C

# Datasheet DC precision & current-noise parameters for whitelisted op-amps
# (supplements `noise_nv_rt_hz` & `vos_mv` already stored in configs/jlc_basic_parts.json)
OPAMP_PRECISION_SPECS: dict[str, dict[str, float]] = {
    "MCP6002": {"vos_25c_uv": 4500.0, "vos_drift_uv_per_c": 2.0, "ib_25c_pa": 1.0, "in_fa_rt_hz": 0.6, "tcr_default_ppm": 100.0},
    "LM358": {"vos_25c_uv": 3000.0, "vos_drift_uv_per_c": 7.0, "ib_25c_pa": 45000.0, "in_fa_rt_hz": 600.0, "tcr_default_ppm": 100.0},
    "LM358_BASIC": {"vos_25c_uv": 3000.0, "vos_drift_uv_per_c": 7.0, "ib_25c_pa": 45000.0, "in_fa_rt_hz": 600.0, "tcr_default_ppm": 100.0},
    "OPA2333": {"vos_25c_uv": 10.0, "vos_drift_uv_per_c": 0.05, "ib_25c_pa": 70.0, "in_fa_rt_hz": 100.0, "tcr_default_ppm": 25.0},
    "GS8552": {"vos_25c_uv": 15.0, "vos_drift_uv_per_c": 0.05, "ib_25c_pa": 50.0, "in_fa_rt_hz": 80.0, "tcr_default_ppm": 25.0},
    "TP5552": {"vos_25c_uv": 5.0, "vos_drift_uv_per_c": 0.05, "ib_25c_pa": 30.0, "in_fa_rt_hz": 50.0, "tcr_default_ppm": 25.0},
    "OPA2376": {"vos_25c_uv": 25.0, "vos_drift_uv_per_c": 0.30, "ib_25c_pa": 0.2, "in_fa_rt_hz": 2.0, "tcr_default_ppm": 25.0},
    "COS722": {"vos_25c_uv": 1000.0, "vos_drift_uv_per_c": 2.5, "ib_25c_pa": 1.0, "in_fa_rt_hz": 1.0, "tcr_default_ppm": 100.0},
    "OPA2350": {"vos_25c_uv": 500.0, "vos_drift_uv_per_c": 4.0, "ib_25c_pa": 0.5, "in_fa_rt_hz": 4.0, "tcr_default_ppm": 50.0},
    "OPA2188": {"vos_25c_uv": 25.0, "vos_drift_uv_per_c": 0.085, "ib_25c_pa": 160.0, "in_fa_rt_hz": 7.0, "tcr_default_ppm": 25.0},
    "TL072": {"vos_25c_uv": 3000.0, "vos_drift_uv_per_c": 18.0, "ib_25c_pa": 65.0, "in_fa_rt_hz": 10.0, "tcr_default_ppm": 100.0},
    "NE5532": {"vos_25c_uv": 500.0, "vos_drift_uv_per_c": 5.0, "ib_25c_pa": 200000.0, "in_fa_rt_hz": 700.0, "tcr_default_ppm": 100.0},
}


def _trapz(y: np.ndarray, x: np.ndarray) -> float:
    return float(np.sum(0.5 * (y[:-1] + y[1:]) * np.diff(x)))


def _rel_or_name(path: Path | None) -> str | None:
    if path is None:
        return None
    try:
        return path.resolve().relative_to(PROJECT_ROOT.resolve()).as_posix()
    except Exception:
        return path.name


def _get_opamp_precision(opamp_name: str, catalog: dict[str, Any]) -> dict[str, float]:
    cat_op = (catalog.get("opamps") or {}).get(opamp_name) or {}
    base = dict(
        OPAMP_PRECISION_SPECS.get(
            opamp_name,
            {"vos_25c_uv": float(cat_op.get("vos_mv", 1.0)) * 1000.0, "vos_drift_uv_per_c": 2.0, "ib_25c_pa": 10.0, "in_fa_rt_hz": 5.0, "tcr_default_ppm": 100.0},
        )
    )
    if "noise_nv_rt_hz" in cat_op:
        base["en_nv_rt_hz"] = float(cat_op["noise_nv_rt_hz"])
    else:
        base["en_nv_rt_hz"] = 28.0
    if "vos_mv" in cat_op and opamp_name not in OPAMP_PRECISION_SPECS:
        base["vos_25c_uv"] = float(cat_op["vos_mv"]) * 1000.0
    base["gbw_hz"] = float(cat_op.get("gbw_hz", 1.0e6))
    return base


def compute_stage_noise_budget(
    params: dict[str, Any],
    *,
    catalog: dict[str, Any] | None = None,
    parts_path: Path = DEFAULT_PARTS_PATH,
    models_path: Path = DEFAULT_MODELS_PATH,
    run_spice_crosscheck: bool = True,
) -> dict[str, Any]:
    """Decompose output integrated noise into 4 physical sources and cross-check against ngspice-47 .noise."""
    cat = catalog if catalog is not None else load_parts_catalog(parts_path)
    opamp_name = str(params["opamp"]["part_name"])
    op_spec = _get_opamp_precision(opamp_name, cat)

    spec = params["spec"]
    s1 = params["stages"]["stage1_noninv_amp"]
    s2 = params["stages"]["stage2_sallen_key_lpf"]

    rf = float(s1.get("rf_ohm") or 0.0)
    rg = float(s1.get("rg_ohm") or 1.0e12)
    cg = float(s1.get("c_g_f") or 1.0e-3)
    r_in_bias = float(s1.get("r_in_bias_ohm") or 100e3)
    c_in = float(s1.get("c_in_f") or 470e-9)
    r1 = float(s2["r_sk1_ohm"])
    r2 = float(s2["r_sk2_ohm"])
    c1 = float(s2["c_sk1_f"])
    c2 = float(s2["c_sk2_f"])
    fc_hz = float(s2["fc_actual_hz"])
    gbw_hz = float(params["opamp"].get("gbw_hz", op_spec["gbw_hz"]))
    gain_actual = float(s1["gain_actual_vv"])

    # Exact same integration band as engine/netlist_gen.py `.noise`
    f_start = max(1.0, min(10.0, float(spec["f_sig_min_hz"]) / 10.0))
    f_stop = max(fc_hz * 100.0, 1.0e5)
    freqs = np.logspace(math.log10(f_start), math.log10(f_stop), 2400)
    w = 2.0 * math.pi * freqs
    jw = 1j * w

    # Stage 1 exact frequency-dependent closed-loop gain (with C_g and op-amp single-pole GBW)
    if s1.get("rg_ohm") is not None and s1.get("c_g_f") is not None:
        zg = rg + 1.0 / (jw * cg)
        beta_inv = 1.0 + rf / zg
    else:
        zg = np.full_like(jw, 1.0e12)
        beta_inv = np.ones_like(jw)

    aol1 = gbw_hz / (freqs * 1j)
    g1_tf = beta_inv / (1.0 + beta_inv / aol1)

    # Stage 2 Sallen-Key unity-gain transfer functions (with Stage 2 GBW roll-off)
    aol2 = gbw_hz / (freqs * 1j)
    a2_buf = 1.0 / (1.0 + 1.0 / aol2)
    denom_sk = 1.0 + jw * (r1 + r2) * c2 + (jw ** 2) * r1 * r2 * c1 * c2
    h_sk = (1.0 / denom_sk) * a2_buf
    h_rsk1 = h_sk
    h_rsk2 = ((1.0 + jw * r1 * c1) / denom_sk) * a2_buf
    # Exact Sallen-Key Stage-2 op-amp noise gain
    h_en2 = ((1.0 + jw * (r1 * c1 + (r1 + r2) * c2) + (jw ** 2) * r1 * r2 * c1 * c2) / denom_sk) * a2_buf

    four_kt = 4.0 * K_BOLTZMANN * SPICE_TNOM_K
    en_v = op_spec["en_nv_rt_hz"] * 1e-9
    in_a = op_spec["in_fa_rt_hz"] * 1e-15

    # 1) Op-amp voltage noise PSD (V^2/Hz at output): Stage 1 + Stage 2
    psd_en_s1 = (en_v ** 2) * (np.abs(g1_tf * h_sk) ** 2)
    psd_en_s2 = (en_v ** 2) * (np.abs(h_en2) ** 2)
    psd_opamp_en = psd_en_s1 + psd_en_s2

    # 2) Op-amp current noise PSD (V^2/Hz at output): acting on Stage 1 feedback/input Z & Stage 2 filter R
    z_in_shunt = 1.0 / (1.0 / r_in_bias + jw * c_in)
    z_fb_par = (rf * zg) / (rf + zg) if s1.get("rg_ohm") is not None else np.zeros_like(jw)
    psd_opamp_in = (in_a ** 2) * (
        (np.abs(z_in_shunt * g1_tf * h_sk) ** 2)
        + (np.abs(z_fb_par * g1_tf * h_sk) ** 2)
        + ((r1 + r2) ** 2) * (np.abs(h_sk) ** 2)
    )

    # 3) Gain-stage resistor thermal noise PSD: R_f, R_g, R_in_bias
    h_rg = (rf / zg) / (1.0 + beta_inv / aol1) if s1.get("rg_ohm") is not None else np.zeros_like(jw)
    h_rf = 1.0 / (1.0 + beta_inv / aol1)
    h_rin = (1.0 / (1.0 + jw * c_in * r_in_bias)) * g1_tf
    psd_gain_r = (
        (four_kt * rf) * (np.abs(h_rf * h_sk) ** 2)
        + (four_kt * rg if s1.get("rg_ohm") is not None else 0.0) * (np.abs(h_rg * h_sk) ** 2)
        + (four_kt * r_in_bias) * (np.abs(h_rin * h_sk) ** 2)
    )

    # 4) Filter-stage resistor thermal noise PSD: R_sk1, R_sk2
    psd_filter_r = (four_kt * r1) * (np.abs(h_rsk1) ** 2) + (four_kt * r2) * (np.abs(h_rsk2) ** 2)

    v2_en = _trapz(psd_opamp_en, freqs)
    v2_in = _trapz(psd_opamp_in, freqs)
    v2_gain_r = _trapz(psd_gain_r, freqs)
    v2_filter_r = _trapz(psd_filter_r, freqs)
    v2_total_rss = max(v2_en + v2_in + v2_gain_r + v2_filter_r, 1e-30)

    v_en_uv = math.sqrt(max(v2_en, 0.0)) * 1e6
    v_in_uv = math.sqrt(max(v2_in, 0.0)) * 1e6
    v_gain_r_uv = math.sqrt(max(v2_gain_r, 0.0)) * 1e6
    v_filter_r_uv = math.sqrt(max(v2_filter_r, 0.0)) * 1e6
    v_rss_uv = math.sqrt(v2_total_rss) * 1e6

    # Real ngspice-47 .noise cross-validation
    spice_onoise_uv: float | None = None
    spice_inoise_uv: float | None = None
    crosscheck_err_pct: float | None = None
    if run_spice_crosscheck:
        with tempfile.TemporaryDirectory(prefix="afe_nbudget_") as td:
            cir_p = Path(td) / "noise_check.cir"
            cir_p.write_text(generate_netlist_text(params, models_lib_path=models_path, include_noise=True), encoding="utf-8")
            sim = run_spice_simulation(cir_p, f_ref_hz=float(spec["f_test_hz"]), f_test_hz=float(spec["f_test_hz"]))
            if sim.noise and sim.noise.get("v_noise_out_total_rms_v") is not None:
                spice_onoise_uv = float(sim.noise["v_noise_out_total_rms_v"]) * 1e6
                spice_inoise_uv = (
                    float(sim.noise["v_noise_in_total_rms_v"]) * 1e6
                    if sim.noise.get("v_noise_in_total_rms_v") is not None
                    else spice_onoise_uv / max(gain_actual, 1e-9)
                )
                crosscheck_err_pct = abs(v_rss_uv - spice_onoise_uv) / max(spice_onoise_uv, 1e-9) * 100.0

    # Contribution table & dominant bottleneck diagnosis
    sources = {
        "opamp_voltage_noise_en": {
            "label_cn": "运放电压噪声 (e_n)",
            "output_rms_uv": round(v_en_uv, 3),
            "power_share_pct": round(v2_en / v2_total_rss * 100.0, 2),
        },
        "opamp_current_noise_in": {
            "label_cn": "运放电流噪声 (i_n)",
            "output_rms_uv": round(v_in_uv, 4),
            "power_share_pct": round(v2_in / v2_total_rss * 100.0, 3),
        },
        "gain_resistors_thermal": {
            "label_cn": "增益网络电阻热噪声 (R_F/R_G/R_IN)",
            "output_rms_uv": round(v_gain_r_uv, 3),
            "power_share_pct": round(v2_gain_r / v2_total_rss * 100.0, 2),
        },
        "filter_resistors_thermal": {
            "label_cn": "滤波网络电阻热噪声 (R_SK1/R_SK2)",
            "output_rms_uv": round(v_filter_r_uv, 3),
            "power_share_pct": round(v2_filter_r / v2_total_rss * 100.0, 2),
        },
    }

    resistor_share_pct = (v2_gain_r + v2_filter_r) / v2_total_rss * 100.0
    en_share_pct = v2_en / v2_total_rss * 100.0
    dominant_key = max(sources, key=lambda k: sources[k]["power_share_pct"])

    alerts: list[str] = []
    recommendations: list[str] = []
    if resistor_share_pct > 50.0:
        alerts.append("RESISTOR_THERMAL_NOISE_DOMINANT")
        recommendations.append(
            f"无源电阻热噪声占比高达 {resistor_share_pct:.1f}%（增益网络 {sources['gain_resistors_thermal']['power_share_pct']:.1f}% + 滤波网络 {sources['filter_resistors_thermal']['power_share_pct']:.1f}%）：建议将 R_F/R_G 与 R_SK1/R_SK2 等比缩小 10×（同时将 C_G/C_SK1/C_SK2 增大 10× 保持 fc 不变），可将电阻热噪声电压压降约 3.16×。"
        )
    if en_share_pct > 60.0 and op_spec["en_nv_rt_hz"] > 15.0:
        alerts.append("OPAMP_VOLTAGE_NOISE_DOMINANT")
        recommendations.append(
            f"运放电压噪声占比 {en_share_pct:.1f}%（当前 {opamp_name} en={op_spec['en_nv_rt_hz']} nV/√Hz）：可升级至 OPA2376 (7.5 nV/√Hz) 或国产超低噪零漂 TP5552 (18 nV/√Hz) 显著提升 SNR。"
        )
    if not recommendations:
        recommendations.append("噪声分配均衡：运放本底噪声与电阻热噪声处于合理平衡区间。")

    return {
        "opamp": opamp_name,
        "integration_band_hz": [round(f_start, 3), round(f_stop, 2)],
        "enbw_butterworth2_hz": round(1.11072 * fc_hz, 2),
        "analytical_rss_onoise_uv": round(v_rss_uv, 3),
        "analytical_rss_inoise_uv": round(v_rss_uv / max(gain_actual, 1e-9), 4),
        "ngspice_onoise_uv": round(spice_onoise_uv, 3) if spice_onoise_uv is not None else None,
        "ngspice_inoise_uv": round(spice_inoise_uv, 4) if spice_inoise_uv is not None else None,
        "crosscheck_err_pct": round(crosscheck_err_pct, 2) if crosscheck_err_pct is not None else None,
        "sources": sources,
        "total_resistor_power_share_pct": round(resistor_share_pct, 2),
        "dominant_source": dominant_key,
        "alerts": alerts,
        "recommendations": recommendations,
    }


def compute_thermal_drift_budget(
    params: dict[str, Any],
    *,
    compare_opamps: list[str] | None = None,
    temp_min_c: float = -20.0,
    temp_max_c: float = 85.0,
    temp_ref_c: float = 25.0,
    resistor_tcr_ppm_per_c: float | None = None,
    catalog: dict[str, Any] | None = None,
    parts_path: Path = DEFAULT_PARTS_PATH,
) -> dict[str, Any]:
    """Compute full-temperature DC offset & thermal drift RTI error budget across candidate op-amps."""
    cat = catalog if catalog is not None else load_parts_catalog(parts_path)
    primary_op = str(params["opamp"]["part_name"])
    candidates = list(compare_opamps) if compare_opamps else [primary_op, "OPA2333", "GS8552", "TP5552", "OPA2376"]
    # Deduplicate preserving order
    ordered_ops: list[str] = []
    for op in candidates:
        if op not in ordered_ops:
            ordered_ops.append(op)

    spec = params["spec"]
    s1 = params["stages"]["stage1_noninv_amp"]
    s2 = params["stages"]["stage2_sallen_key_lpf"]

    gain = float(s1["gain_actual_vv"])
    vcc_v = float(spec["vcc_v"])
    vin_fs_v = float(spec["vin_pp_v"])
    r_in_bias = float(s1.get("r_in_bias_ohm") or 100e3)
    rf = float(s1.get("rf_ohm") or 0.0)
    rg = float(s1.get("rg_ohm") or 1e12)
    r_fb_eq = (rf * rg) / (rf + rg) if s1.get("rg_ohm") is not None else 0.0
    delta_r_s1 = abs(r_in_bias - r_fb_eq)
    r_s2_sum = float(s2["r_sk1_ohm"]) + float(s2["r_sk2_ohm"])

    temps = np.linspace(temp_min_c, temp_max_c, 22)
    comparisons: list[dict[str, Any]] = []

    for op in ordered_ops:
        ospec = _get_opamp_precision(op, cat)
        tcr_ppm = float(resistor_tcr_ppm_per_c) if resistor_tcr_ppm_per_c is not None else float(ospec["tcr_default_ppm"])

        curve_rti_uv: list[float] = []
        worst_breakdown: dict[str, float] = {}
        worst_total_uv = -1.0
        worst_temp_c = temp_ref_c

        for t_c in temps:
            dt_abs = abs(float(t_c) - temp_ref_c)
            # 1) Initial 25C Vos (Stage 1 + Stage 2 referred to input)
            vos_init_uv = ospec["vos_25c_uv"] * (1.0 + 1.0 / max(gain, 1.0))
            # 2) Op-amp thermal drift dVos/dT * |T - 25C|
            vos_drift_uv = ospec["vos_drift_uv_per_c"] * dt_abs * (1.0 + 1.0 / max(gain, 1.0))
            # 3) Input bias current Ib(T) * impedance mismatch (CMOS leakage doubles every 10C above 25C)
            ib_scale = 2.0 ** (max(0.0, float(t_c) - temp_ref_c) / 10.0)
            ib_t_a = ospec["ib_25c_pa"] * 1e-12 * ib_scale
            ib_err_uv = (ib_t_a * delta_r_s1 + (ib_t_a * r_s2_sum) / max(gain, 1.0)) * 1e6
            # 4) Resistor TCR differential gain drift (sqrt(2) * TCR * dT * Vin_fs / 2)
            tcr_err_uv = (math.sqrt(2.0) * (tcr_ppm * 1e-6) * dt_abs * (0.5 * vin_fs_v)) * 1e6

            total_rti_uv = vos_init_uv + vos_drift_uv + ib_err_uv + tcr_err_uv
            curve_rti_uv.append(round(total_rti_uv, 3))
            if total_rti_uv > worst_total_uv:
                worst_total_uv = total_rti_uv
                worst_temp_c = float(t_c)
                worst_breakdown = {
                    "vos_25c_rti_uv": round(vos_init_uv, 3),
                    "vos_thermal_drift_rti_uv": round(vos_drift_uv, 3),
                    "ib_mismatch_rti_uv": round(ib_err_uv, 3),
                    "resistor_tcr_rti_uv": round(tcr_err_uv, 3),
                }

        fs_err_pct = (worst_total_uv * 1e-6) / max(vin_fs_v, 1e-9) * 100.0
        # Equivalent 16-bit ADC LSB referred to input
        lsb_16b_rti_uv = (vcc_v / 65536.0) / max(gain, 1.0) * 1e6
        enob_loss_bits = max(0.0, math.log2(max(worst_total_uv / max(lsb_16b_rti_uv, 1e-9), 1.0)))

        comparisons.append(
            {
                "opamp": op,
                "vos_25c_uv": ospec["vos_25c_uv"],
                "vos_drift_uv_per_c": ospec["vos_drift_uv_per_c"],
                "en_nv_rt_hz": ospec["en_nv_rt_hz"],
                "resistor_tcr_ppm_per_c": tcr_ppm,
                "worst_temp_c": round(worst_temp_c, 1),
                "worst_case_rti_error_uv": round(worst_total_uv, 3),
                "worst_case_fs_error_pct": round(fs_err_pct, 4),
                "enob_loss_vs_16bit": round(enob_loss_bits, 2),
                "worst_case_breakdown": worst_breakdown,
                "curve_rti_uv": curve_rti_uv,
            }
        )

    best_dc = min(comparisons, key=lambda c: c["worst_case_rti_error_uv"])
    return {
        "temp_range_c": [temp_min_c, temp_max_c],
        "temp_ref_c": temp_ref_c,
        "temps_c": [round(float(t), 1) for t in temps],
        "gain_vv": round(gain, 4),
        "vin_full_scale_mv": round(vin_fs_v * 1e3, 3),
        "best_dc_precision_opamp": best_dc["opamp"],
        "comparisons": comparisons,
    }


def plot_precision_error_budget(
    noise_budget: dict[str, Any],
    drift_budget: dict[str, Any],
    out_png: Path = DEFAULT_BUDGET_PNG,
) -> Path:
    """Render clean dual-panel chart: Left = 4-Source Noise Power Breakdown; Right = Full-Temp RTI Drift Curves."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(14.2, 5.8), dpi=200)
    fig.patch.set_facecolor("#F8FAFC")

    # --- Left Panel: 4-Source Output Noise Breakdown (Horizontal Bar: RMS uV & Power Share %) ---
    ax1.set_facecolor("#FFFFFF")
    src_keys = [
        ("opamp_voltage_noise_en", "Op-Amp Voltage (e_n)", "#2563EB"),
        ("gain_resistors_thermal", "Gain Resistors (R_F/R_G)", "#D97706"),
        ("filter_resistors_thermal", "Filter Resistors (R_SK)", "#059669"),
        ("opamp_current_noise_in", "Op-Amp Current (i_n)", "#7C3AED"),
    ]
    labels = [s[1] for s in src_keys]
    shares = [float(noise_budget["sources"][s[0]]["power_share_pct"]) for s in src_keys]
    uvs = [float(noise_budget["sources"][s[0]]["output_rms_uv"]) for s in src_keys]
    colors = [s[2] for s in src_keys]

    y = np.arange(len(labels))
    ax1.barh(y, shares, height=0.52, color=colors, alpha=0.90)
    for i, (sh, uv) in enumerate(zip(shares, uvs)):
        ax1.text(sh + 1.8, i, f"{sh:.1f}%  ({uv:.2f} uVrms)", va="center", ha="left", fontsize=8.8, fontweight="bold", color="#0F172A")

    ax1.set_yticks(y)
    ax1.set_yticklabels(labels, fontsize=9.3, fontweight="bold")
    ax1.invert_yaxis()
    ax1.set_xlim(0, 125)
    ax1.set_xlabel("Noise Power Contribution (%)", fontsize=9.6)
    ax1.set_title(
        f"Stage Noise Budget ({noise_budget['opamp']} | RSS={noise_budget['analytical_rss_onoise_uv']:.2f} vs SPICE={noise_budget['ngspice_onoise_uv']} uVrms)",
        fontsize=10.2,
        fontweight="bold",
        pad=10,
    )
    ax1.grid(True, axis="x", linestyle="--", alpha=0.35)

    note_txt = (
        f"ngspice-47 .noise Cross-Check: err = {noise_budget['crosscheck_err_pct']}%\n"
        f"Band: {noise_budget['integration_band_hz'][0]:.0f} Hz - {noise_budget['integration_band_hz'][1]/1e3:.0f} kHz | "
        f"ENBW = {noise_budget['enbw_butterworth2_hz']:.0f} Hz"
    )
    ax1.text(
        0.5,
        -0.21,
        note_txt,
        transform=ax1.transAxes,
        ha="center",
        va="top",
        fontsize=8.3,
        color="#334155",
        bbox=dict(boxstyle="round,pad=0.3", facecolor="#EFF6FF", edgecolor="#93C5FD"),
    )

    # --- Right Panel: Full-Temperature RTI DC Error Curves (-20C to +85C, log scale) ---
    ax2.set_facecolor("#FFFFFF")
    temps = np.asarray(drift_budget["temps_c"], dtype=float)
    line_styles = [
        ("#DC2626", "-", "o"),
        ("#059669", "-", "s"),
        ("#2563EB", "--", "^"),
        ("#7C3AED", "-.", "D"),
        ("#D97706", ":", "v"),
    ]
    for idx, comp in enumerate(drift_budget["comparisons"]):
        col, ls, mk = line_styles[idx % len(line_styles)]
        curve = np.asarray(comp["curve_rti_uv"], dtype=float)
        lbl = f"{comp['opamp']} (worst={comp['worst_case_rti_error_uv']:.1f} uV | {comp['worst_case_fs_error_pct']:.3f}%FS)"
        ax2.semilogy(temps, np.maximum(curve, 1.0), color=col, linestyle=ls, marker=mk, markersize=4.2, markevery=3, linewidth=1.8, label=lbl)

    ax2.axvline(drift_budget["temp_ref_c"], color="#64748B", linestyle=":", linewidth=1.1, alpha=0.8)
    ax2.set_xlabel("Ambient Temperature (°C)", fontsize=9.6)
    ax2.set_ylabel("Total Input-Referred DC Error (uV, log scale)", fontsize=9.6)
    ax2.set_title(
        f"Full-Temp DC Offset & Drift Budget ({drift_budget['temp_range_c'][0]:.0f}°C to +{drift_budget['temp_range_c'][1]:.0f}°C)",
        fontsize=10.4,
        fontweight="bold",
        pad=10,
    )
    ax2.grid(True, which="both", linestyle="--", alpha=0.32)
    ax2.legend(loc="upper center", bbox_to_anchor=(0.5, -0.17), ncol=1, fontsize=8.0, framealpha=0.95)

    fig.suptitle(
        "AFE-Pilot v2.0 Phase 9B — Precision Stage Noise & Full-Temperature DC Drift Error Budget",
        fontsize=12.0,
        fontweight="bold",
        y=0.98,
    )
    plt.tight_layout(rect=[0, 0.06, 1, 0.94])
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=200)
    plt.close(fig)
    return out_png


def analyze_precision_error_budget(
    *,
    params: dict[str, Any] | None = None,
    params_path: Path = DEFAULT_PARAMS_PATH,
    opamp_override: str | None = None,
    r_scale_factor: float = 1.0,
    temp_min_c: float = -20.0,
    temp_max_c: float = 85.0,
    compare_opamps: list[str] | None = None,
    parts_path: Path = DEFAULT_PARTS_PATH,
    out_json: Path | None = DEFAULT_BUDGET_JSON,
    out_png: Path | None = DEFAULT_BUDGET_PNG,
) -> dict[str, Any]:
    """Run complete Noise Budget (with ngspice-47 .noise cross-check) + Full-Temp DC Drift Budget."""
    catalog = load_parts_catalog(parts_path)
    p = copy.deepcopy(params) if params is not None else json.loads(params_path.read_text(encoding="utf-8"))

    if opamp_override:
        spec_d = dict(p["spec"])
        spec_d["opamp"] = opamp_override
        p = design_afe(AFESpec(**spec_d), parts_path=parts_path)

    # Optional resistor impedance scaling (keeps gain & fc constant by inversely scaling capacitors)
    if abs(r_scale_factor - 1.0) > 1e-6:
        s1 = p["stages"]["stage1_noninv_amp"]
        s2 = p["stages"]["stage2_sallen_key_lpf"]
        s1["rf_ohm"] = float(s1["rf_ohm"]) * r_scale_factor
        if s1.get("rg_ohm") is not None:
            s1["rg_ohm"] = float(s1["rg_ohm"]) * r_scale_factor
        if s1.get("c_g_f") is not None:
            s1["c_g_f"] = float(s1["c_g_f"]) / r_scale_factor
        s1["r_in_bias_ohm"] = float(s1["r_in_bias_ohm"]) * r_scale_factor
        s1["c_in_f"] = float(s1["c_in_f"]) / r_scale_factor
        s2["r_sk1_ohm"] = float(s2["r_sk1_ohm"]) * r_scale_factor
        s2["r_sk2_ohm"] = float(s2["r_sk2_ohm"]) * r_scale_factor
        s2["c_sk1_f"] = float(s2["c_sk1_f"]) / r_scale_factor
        s2["c_sk2_f"] = float(s2["c_sk2_f"]) / r_scale_factor

    noise_rep = compute_stage_noise_budget(p, catalog=catalog, parts_path=parts_path, run_spice_crosscheck=True)
    drift_rep = compute_thermal_drift_budget(
        p,
        compare_opamps=compare_opamps,
        temp_min_c=temp_min_c,
        temp_max_c=temp_max_c,
        catalog=catalog,
        parts_path=parts_path,
    )

    saved_png: Path | None = None
    if out_png is not None:
        saved_png = plot_precision_error_budget(noise_rep, drift_rep, out_png=out_png)

    # Compact drift output (omit verbose curve arrays in summary if desired? keep them for dashboard/audit)
    report = {
        "schema_version": "1.0.0",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "opamp": p["opamp"]["part_name"],
        "r_scale_factor": r_scale_factor,
        "noise_budget": noise_rep,
        "thermal_drift_budget": drift_rep,
        "artifacts": {
            "report_json": _rel_or_name(out_json),
            "chart_png": _rel_or_name(saved_png),
        },
    }
    if out_json is not None:
        out_json.parent.mkdir(parents=True, exist_ok=True)
        out_json.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="AFE-Pilot Precision Stage Noise & Thermal Drift Error Budget Analyzer.")
    parser.add_argument("--params", type=Path, default=DEFAULT_PARAMS_PATH)
    parser.add_argument("--opamp", type=str, default=None)
    parser.add_argument("--r-scale", type=float, default=1.0)
    parser.add_argument("--temp-min", type=float, default=-20.0)
    parser.add_argument("--temp-max", type=float, default=85.0)
    parser.add_argument("--out-json", type=Path, default=DEFAULT_BUDGET_JSON)
    parser.add_argument("--out-png", type=Path, default=DEFAULT_BUDGET_PNG)
    args = parser.parse_args(argv)

    rep = analyze_precision_error_budget(
        params_path=args.params,
        opamp_override=args.opamp,
        r_scale_factor=args.r_scale,
        temp_min_c=args.temp_min,
        temp_max_c=args.temp_max,
        out_json=args.out_json,
        out_png=args.out_png,
    )
    nb = rep["noise_budget"]
    db = rep["thermal_drift_budget"]
    print(
        f"[ERROR-BUDGET] OpAmp={rep['opamp']} | RSS={nb['analytical_rss_onoise_uv']} uVrms vs "
        f"ngspice={nb['ngspice_onoise_uv']} uVrms (err={nb['crosscheck_err_pct']}%) | "
        f"Dominant={nb['dominant_source']} | BestDC={db['best_dc_precision_opamp']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
