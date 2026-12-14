"""Independent Closed-Form Physics Oracles & Deterministic Python AST Code Mutation Auditor (Phase 11D / S3).

Why AST in-memory mutation instead of `mutmut` on Windows:
  - Verified on `win32` (`Python 3.11.9`): `hasattr(os, "fork") == False` and `mutmut` depends on
    POSIX `fork`/signals.
  - This auditor parses core physical calculation & engineering gate functions via Python's
    standard `ast` module, injects deterministic operator/comparison/constant mutations strictly
    in memory (`try ... finally` restoration, ZERO disk modification of `engine/*.py`), and runs
    independent closed-form mathematical / datasheet oracles to compute genuine Mutation Kill Rates.

Outputs:
  - `outputs/s3_mutation_audit_report.json`
"""

from __future__ import annotations

import argparse
import ast
import copy
from datetime import datetime, timezone
import hashlib
import importlib
import inspect
import json
import math
from pathlib import Path
import sys
import time
from typing import Any, Callable

import numpy as np

from engine import (
    adc_driver_loop,
    calc_afe,
    error_budget_analyzer,
    oscilloscope_parser,
    parasitic_backannotator,
    red_team_critic,
    stability_analyzer,
    verify_sim,
)
from engine.calc_afe import AFESpec, DEFAULT_PARTS_PATH, PROJECT_ROOT, design_afe, load_parts_catalog
from engine.eda_bridge import plan_zoned_layout
from engine.run_sim import SimulationOutput

DEFAULT_MUTATION_AUDIT_JSON = PROJECT_ROOT / "outputs" / "s3_mutation_audit_report.json"

_BINOP_SWAPS: dict[type[ast.operator], type[ast.operator]] = {
    ast.Add: ast.Sub,
    ast.Sub: ast.Add,
    ast.Mult: ast.Div,
    ast.Div: ast.Mult,
}

_CMP_SWAPS: dict[type[ast.cmpop], type[ast.cmpop]] = {
    ast.Lt: ast.GtE,
    ast.LtE: ast.Gt,
    ast.Gt: ast.LtE,
    ast.GtE: ast.Lt,
    ast.Eq: ast.NotEq,
    ast.NotEq: ast.Eq,
}

_BOOL_SWAPS: dict[type[ast.boolop], type[ast.boolop]] = {
    ast.And: ast.Or,
    ast.Or: ast.And,
}


# ============================================================================
# Part A: 6-Module Independent Closed-Form Physics & Datasheet Oracles
# ============================================================================

def oracle_calc_afe_closed_form() -> dict[str, Any]:
    """Verify `calc_afe` directly from raw E24 component values using independent closed-form formulas."""
    # Case 1: 5V, G=50x, fc=1kHz, Vbias=2.5V
    spec1 = AFESpec(
        vin_pp_v=0.084, f_sig_min_hz=10.0, f_sig_max_hz=300.0, f_test_hz=100.0,
        target_gain_vv=50.0, target_fc_hz=1000.0, vcc_v=5.0, target_vbias_v=2.5, opamp="MCP6002",
    )
    p1 = design_afe(spec1, parts_path=DEFAULT_PARTS_PATH)
    b1 = p1["stages"]["bias_network"]
    s1 = p1["stages"]["stage1_noninv_amp"]
    s2 = p1["stages"]["stage2_sallen_key_lpf"]

    vbias_hand = 5.0 * b1["r_bias2_ohm"] / (b1["r_bias1_ohm"] + b1["r_bias2_ohm"])
    rth_hand = (b1["r_bias1_ohm"] * b1["r_bias2_ohm"]) / (b1["r_bias1_ohm"] + b1["r_bias2_ohm"])
    gain_hand = 1.0 + s1["rf_ohm"] / s1["rg_ohm"]
    fc_hand = 1.0 / (2.0 * math.pi * math.sqrt(s2["r_sk1_ohm"] * s2["r_sk2_ohm"] * s2["c_sk1_f"] * s2["c_sk2_f"]))
    q_hand = math.sqrt(s2["r_sk1_ohm"] * s2["r_sk2_ohm"] * s2["c_sk1_f"] * s2["c_sk2_f"]) / (
        (s2["r_sk1_ohm"] + s2["r_sk2_ohm"]) * s2["c_sk2_f"]
    )

    assert abs(b1["vbias_actual_v"] - vbias_hand) < 1e-4, f"vbias mismatch: {b1['vbias_actual_v']} vs {vbias_hand}"
    assert b1["r_bias1_ohm"] == 10_000.0 and b1["r_bias2_ohm"] == 10_000.0, "Mid-rail fast path must choose 10k/10k"
    assert abs(b1["r_thevenin_ohm"] - rth_hand) < 0.05, f"r_th mismatch: {b1['r_thevenin_ohm']} vs {rth_hand}"
    assert abs(s1["gain_actual_vv"] - gain_hand) < 1e-4, f"gain mismatch: {s1['gain_actual_vv']} vs {gain_hand}"
    assert abs(s1["rf_theoretical_ohm"] - s1["rg_ohm"] * (50.0 - 1.0)) < 1.0, "rf_theoretical_ohm mismatch"
    assert abs(gain_hand - 50.0) / 50.0 < 0.02, f"gain too far from 50x: {gain_hand}"
    assert abs(s2["fc_actual_hz"] - fc_hand) < 0.05, f"fc mismatch: {s2['fc_actual_hz']} vs {fc_hand}"
    assert abs(fc_hand - 1000.0) / 1000.0 < 0.005, f"fc not optimal E24 match: {fc_hand}"
    assert abs(s2["q_actual"] - q_hand) < 1e-4, f"Q mismatch: {s2['q_actual']} vs {q_hand}"
    assert abs(q_hand - (1.0 / math.sqrt(2.0))) < 0.005, f"Q far from Butterworth: {q_hand}"
    assert 2_000.0 <= s2["r_sk1_ohm"] <= 100_000.0 and 2_000.0 <= s2["r_sk2_ohm"] <= 100_000.0

    # Case 2: Non-mid-rail 3.3V, Vbias=1.2V, G=15x, fc=2.5kHz (exercises general divider loop & impedance penalty)
    spec2 = AFESpec(
        vin_pp_v=0.05, f_sig_min_hz=20.0, f_sig_max_hz=500.0, f_test_hz=100.0,
        target_gain_vv=15.0, target_fc_hz=2500.0, vcc_v=3.3, target_vbias_v=1.2, opamp="OPA2333",
    )
    p2 = design_afe(spec2, parts_path=DEFAULT_PARTS_PATH)
    b2 = p2["stages"]["bias_network"]
    vb2_hand = 3.3 * b2["r_bias2_ohm"] / (b2["r_bias1_ohm"] + b2["r_bias2_ohm"])
    assert abs(vb2_hand - 1.2) / 1.2 < 0.005, f"Asymmetric divider not optimal: {vb2_hand}"
    assert 5_000.0 <= (b2["r_bias1_ohm"] + b2["r_bias2_ohm"]) <= 60_000.0, "Divider impedance penalty violated"
    assert abs(b2["vbias_actual_v"] - vb2_hand) < 1e-4

    # Case 3: Unity-gain buffer path
    cat = load_parts_catalog(DEFAULT_PARTS_PATH)
    e24 = calc_afe.build_e24_resistor_table(cat)
    u1 = calc_afe.select_stage1_gain_resistors(1.0, e24)
    assert abs(u1["gain_actual_vv"] - 1.0) < 1e-6 and u1["rf_ohm"] == 0.0

    return {
        "module": "engine.calc_afe",
        "passed": True,
        "hand_gain_vv": round(gain_hand, 4),
        "hand_fc_hz": round(fc_hand, 3),
        "hand_q": round(q_hand, 5),
        "hand_vbias_asym_v": round(vb2_hand, 4),
    }


def oracle_error_budget_closed_form() -> dict[str, Any]:
    """Verify 4-source noise RSS & full-temp DC thermal drift against independent closed-form hand equations."""
    spec = AFESpec(
        vin_pp_v=0.084, f_sig_min_hz=100.0, f_sig_max_hz=100.0, f_test_hz=100.0,
        target_gain_vv=50.0, target_fc_hz=1000.0, vcc_v=5.0, target_vbias_v=2.5, opamp="MCP6002",
    )
    params = design_afe(spec, parts_path=DEFAULT_PARTS_PATH)
    nb = error_budget_analyzer.compute_stage_noise_budget(params, run_spice_crosscheck=False)

    fc = float(params["stages"]["stage2_sallen_key_lpf"]["fc_actual_hz"])
    enbw_hand = (math.pi / (2.0 * math.sqrt(2.0))) * fc
    assert abs(nb["enbw_butterworth2_hz"] - enbw_hand) / enbw_hand < 0.002

    # Independent RSS identity check across 4 decomposed sources
    srcs = nb["sources"]
    rss_from_parts = math.sqrt(sum(float(srcs[k]["output_rms_uv"]) ** 2 for k in srcs))
    assert abs(nb["analytical_rss_onoise_uv"] - rss_from_parts) / rss_from_parts < 0.002

    # First-principles flat-band estimate: en * G * sqrt(ENBW)
    gain = float(params["stages"]["stage1_noninv_amp"]["gain_actual_vv"])
    en_hand_uv = 28.0e-9 * gain * math.sqrt(enbw_hand) * 1e6
    assert abs(srcs["opamp_voltage_noise_en"]["output_rms_uv"] - en_hand_uv) / en_hand_uv < 0.03

    # Exact closed-form thermal drift verification at T=85C vs Tref=25C (dT=60C)
    td = error_budget_analyzer.compute_thermal_drift_budget(
        params, compare_opamps=["MCP6002", "OPA2333", "OPA2376"], temp_min_c=-20.0, temp_max_c=85.0
    )
    by_op = {c["opamp"]: c for c in td["comparisons"]}
    s1 = params["stages"]["stage1_noninv_amp"]
    s2 = params["stages"]["stage2_sallen_key_lpf"]
    r_fb_eq = (s1["rf_ohm"] * s1["rg_ohm"]) / (s1["rf_ohm"] + s1["rg_ohm"])
    delta_r_s1 = abs(s1["r_in_bias_ohm"] - r_fb_eq)
    r_s2_sum = s2["r_sk1_ohm"] + s2["r_sk2_ohm"]

    for op_name, vos25, dvos, ib25_pa, tcr_ppm in [
        ("MCP6002", 4500.0, 2.0, 1.0, 100.0),
        ("OPA2333", 10.0, 0.05, 70.0, 25.0),
        ("OPA2376", 25.0, 0.30, 0.2, 25.0),
    ]:
        dt = 60.0
        vos_init = vos25 * (1.0 + 1.0 / gain)
        vos_drift = dvos * dt * (1.0 + 1.0 / gain)
        ib_85 = ib25_pa * 1e-12 * (2.0 ** (dt / 10.0))
        ib_err = (ib_85 * delta_r_s1 + (ib_85 * r_s2_sum) / gain) * 1e6
        tcr_err = math.sqrt(2.0) * (tcr_ppm * 1e-6) * dt * (0.5 * 0.084) * 1e6
        tot_hand = vos_init + vos_drift + ib_err + tcr_err
        got = by_op[op_name]["worst_case_rti_error_uv"]
        assert abs(got - tot_hand) < 0.02, f"{op_name} thermal drift mismatch: got={got}, hand={tot_hand}"
        assert by_op[op_name]["worst_temp_c"] == 85.0
        # Verify %FS and 16-bit ENOB loss closed-form equations
        fs_err_hand = (tot_hand * 1e-6) / 0.084 * 100.0
        assert abs(by_op[op_name]["worst_case_fs_error_pct"] - fs_err_hand) < 0.002
        lsb_16b_rti_uv = (5.0 / 65536.0) / gain * 1e6
        enob_hand = max(0.0, math.log2(max(tot_hand / lsb_16b_rti_uv, 1.0)))
        assert abs(by_op[op_name]["enob_loss_vs_16bit"] - enob_hand) < 0.02
        # Also verify cold end (-20C, dT=45C, no Ib doubling below 25C)
        dt_cold = 45.0
        ib_cold = ib25_pa * 1e-12
        cold_hand = (
            vos25 * (1.0 + 1.0 / gain)
            + dvos * dt_cold * (1.0 + 1.0 / gain)
            + (ib_cold * delta_r_s1 + (ib_cold * r_s2_sum) / gain) * 1e6
            + math.sqrt(2.0) * (tcr_ppm * 1e-6) * dt_cold * (0.5 * 0.084) * 1e6
        )
        assert abs(by_op[op_name]["curve_rti_uv"][0] - cold_hand) < 0.02

    assert td["best_dc_precision_opamp"] == "OPA2376"
    return {
        "module": "engine.error_budget_analyzer",
        "passed": True,
        "enbw_hand_hz": round(enbw_hand, 2),
        "mcp6002_onoise_uv": nb["analytical_rss_onoise_uv"],
        "opa2333_85c_rti_uv": by_op["OPA2333"]["worst_case_rti_error_uv"],
    }


def oracle_oscilloscope_fft_closed_form() -> dict[str, Any]:
    """Verify Hann-window FFT fundamental, THD (<0.08% abs error), and clipping detection on pure math signals."""
    # 1. Non-integer cycle 3-harmonic synthetic sine: 10.185 cycles -> stresses Hann spectral leakage recovery
    # Use cosine harmonics (no flat-top peak squaring) at exact 2.5000% THD
    fs_hz = 20_000.0
    n_pts = 2037
    f0_true = 100.0
    v_dc_true = 2.50
    a1, a2, a3 = 1.60, 0.032, 0.024
    thd_true_pct = math.sqrt(a2 ** 2 + a3 ** 2) / a1 * 100.0  # 2.5000%

    t = np.arange(n_pts, dtype=float) / fs_hz
    v = (
        v_dc_true
        + a1 * np.sin(2.0 * math.pi * f0_true * t)
        + a2 * np.cos(4.0 * math.pi * f0_true * t)
        + a3 * np.cos(6.0 * math.pi * f0_true * t)
    )
    res = oscilloscope_parser.analyze_waveform_channel(t, v)

    assert res["is_dc_only"] is False
    assert abs(res["dc_v"] - v_dc_true) < 0.02, f"DC error: {res['dc_v']}"
    assert abs(res["fundamental_hz"] - f0_true) < 1.5, f"f0 error: {res['fundamental_hz']}"
    assert abs(res["thd_pct"] - thd_true_pct) < 0.08, f"THD error: got={res['thd_pct']}%, true={thd_true_pct:.4f}%"
    assert res["clipping_top"] is False and res["clipping_bottom"] is False
    assert res["high_freq_oscillation"] is False

    # 2. Pure single-tone sine -> near-zero THD
    v_clean = 2.50 + 1.50 * np.sin(2.0 * math.pi * 100.0 * t)
    res_clean = oscilloscope_parser.analyze_waveform_channel(t, v_clean, expected_freq_hz=100.0)
    assert res_clean["thd_pct"] < 0.05
    assert res_clean["clipping_top"] is False and res_clean["clipping_bottom"] is False

    # 3. Hard top-rail clipped sine (simulating LM358 VOH = 3.50V) + bottom-rail clipped sine
    v_clip = np.clip(2.50 + 2.20 * np.sin(2.0 * math.pi * 100.0 * t), 0.05, 3.50)
    res_clip = oscilloscope_parser.analyze_waveform_channel(t, v_clip)
    assert res_clip["clipping_top"] is True and res_clip["clipping_bottom"] is False
    assert res_clip["thd_pct"] > 12.0
    assert len(res_clip["fft_freq_hz"]) > 10 and max(res_clip["fft_freq_hz"]) <= 2500.0

    v_bot_clip = np.clip(2.50 + 2.20 * np.sin(2.0 * math.pi * 100.0 * t), 1.50, 4.95)
    res_bot = oscilloscope_parser.analyze_waveform_channel(t, v_bot_clip)
    assert res_bot["clipping_bottom"] is True and res_bot["clipping_top"] is False

    # 4. HF parasitic oscillation (100Hz carrier + 0.6V 7kHz oscillation -> high_freq_oscillation=True)
    v_hf = 2.50 + 0.80 * np.sin(2.0 * math.pi * 100.0 * t) + 0.60 * np.sin(2.0 * math.pi * 7000.0 * t)
    res_hf = oscilloscope_parser.analyze_waveform_channel(t, v_hf, expected_freq_hz=100.0)
    assert abs(res_hf["fundamental_hz"] - 100.0) < 2.0
    assert res_hf["high_freq_oscillation"] is True and res_hf["hf_energy_ratio"] > 0.2

    # 5. Pure DC rail & invalid short/mismatched array guard
    res_dc = oscilloscope_parser.analyze_waveform_channel(t[:200], np.full(200, 2.50))
    assert res_dc["is_dc_only"] is True and abs(res_dc["dc_v"] - 2.50) < 1e-4
    bad_len_raised = False
    try:
        oscilloscope_parser.analyze_waveform_channel(t[:100], v[:90])
    except ValueError:
        bad_len_raised = True
    assert bad_len_raised, "Mismatched t/v length must raise ValueError"

    return {
        "module": "engine.oscilloscope_parser",
        "passed": True,
        "thd_true_pct": round(thd_true_pct, 4),
        "thd_measured_pct": round(float(res["thd_pct"]), 4),
        "thd_abs_err_pct": round(abs(float(res["thd_pct"]) - thd_true_pct), 4),
    }


def oracle_parasitic_ipc2141_closed_form() -> dict[str, Any]:
    """Verify microstrip IPC-2141/Hammerstad capacitance, parallel-plate pad cap, and MST geometry."""
    s2 = parasitic_backannotator.STACKUP_PRESETS["jlcpcb_2layer_1p6mm"]
    s4 = parasitic_backannotator.STACKUP_PRESETS["jlcpcb_4layer_7628"]

    # Independent IPC-2141 hand calculation for 2-layer (w=0.254mm, h=1.60mm, er=4.4, w/h < 1)
    w, h, er = s2.trace_w_mm, s2.dielectric_h_mm, s2.er
    eps_eff_hand = 0.5 * (er + 1.0) + 0.5 * (er - 1.0) / math.sqrt(1.0 + 12.0 * h / w)
    z0_hand = (60.0 / math.sqrt(eps_eff_hand)) * math.log(8.0 * h / w + 0.25 * (w / h))
    c_hand = (math.sqrt(eps_eff_hand) / (2.99792458e8 * z0_hand)) * 1e9

    r2 = parasitic_backannotator.compute_microstrip_c_pf_per_mm(s2)
    r4 = parasitic_backannotator.compute_microstrip_c_pf_per_mm(s4)

    assert abs(r2["eps_eff"] - eps_eff_hand) / eps_eff_hand < 0.002
    assert abs(r2["z0_ohm"] - z0_hand) / z0_hand < 0.002
    assert abs(r2["c_total_pf_per_mm"] - c_hand) / c_hand < 0.005
    assert r4["c_total_pf_per_mm"] > r2["c_total_pf_per_mm"] * 1.8

    # Wide trace branch (ratio > 1.0)
    s_wide = parasitic_backannotator.StackupConfig(er=4.4, dielectric_h_mm=0.20, trace_w_mm=0.60, bottom_gnd_pour=True, top_gnd_pour=False)
    rw = parasitic_backannotator.compute_microstrip_c_pf_per_mm(s_wide)
    ratio_w = 0.60 / 0.20
    eps_w = 0.5 * 5.4 + 0.5 * 3.4 / math.sqrt(1.0 + 12.0 / ratio_w)
    z0_w = (120.0 * math.pi / math.sqrt(eps_w)) / (ratio_w + 1.393 + 0.667 * math.log(ratio_w + 1.444))
    assert abs(rw["z0_ohm"] - z0_w) / z0_w < 0.005

    # No bottom ground pour drops capacitance to 0.35x
    s_nopour = parasitic_backannotator.StackupConfig(er=4.4, dielectric_h_mm=1.60, trace_w_mm=0.254, bottom_gnd_pour=False, top_gnd_pour=False)
    rnp = parasitic_backannotator.compute_microstrip_c_pf_per_mm(s_nopour)
    assert abs(rnp["c_microstrip_pf_per_mm"] - r2["c_microstrip_pf_per_mm"] * 0.35) < 0.001

    # Parallel-plate + 1.35x fringing pad capacitance for 0805, SOIC-8, TP, and HDR-only
    c_pad_0805 = parasitic_backannotator._estimate_pad_cap_pf("C0805", 1, s2)
    c_pad_hand = 8.854187817e-3 * 4.4 * (1.2 * 1.4) / 1.60 * 1.35
    assert abs(c_pad_0805 - c_pad_hand) / c_pad_hand < 0.005
    c_pad_soic = parasitic_backannotator._estimate_pad_cap_pf("SOIC-8", 1, s2)
    c_soic_hand = 8.854187817e-3 * 4.4 * (0.6 * 1.6) / 1.60 * 1.35
    assert abs(c_pad_soic - c_soic_hand) / c_soic_hand < 0.005
    c_pad_tp = parasitic_backannotator._estimate_pad_cap_pf("TP_CUSTOM", 1, s2)
    c_tp_hand = 8.854187817e-3 * 4.4 * (2.0 * 3.0) / 1.60 * 1.35
    assert abs(c_pad_tp - c_tp_hand) / c_tp_hand < 0.005
    assert parasitic_backannotator._estimate_pad_cap_pf("HDR-2P", 1, s2) == 0.85

    # Exact MST geometry
    eu, man = parasitic_backannotator._prim_mst_lengths([(0.0, 0.0), (3.0, 0.0), (3.0, 4.0)])
    assert abs(eu - 7.0) < 1e-6 and abs(man - 7.0) < 1e-6

    return {
        "module": "engine.parasitic_backannotator",
        "passed": True,
        "z0_2layer_hand_ohm": round(z0_hand, 2),
        "c_2layer_hand_pf_per_mm": round(c_hand, 5),
        "c_pad_0805_hand_pf": round(c_pad_hand, 4),
    }


def oracle_adc_and_stability_closed_form() -> dict[str, Any]:
    """Verify ADC LSB/charge-sharing closed-form bounds + analytical 2-pole Middlebrook loop gain & step checks."""
    # 1. ADC LSB voltage exact checks (unipolar 12-bit, signed ADS1115 16-bit, and generic unipolar 16-bit)
    sar = adc_driver_loop.ADC_PRESETS["mcu_sar_12bit_1msps"]
    ads = adc_driver_loop.ADC_PRESETS["ads1115_16bit_860sps"]
    sar16 = adc_driver_loop.ADCKickbackSpec(
        preset_name="generic_sar_16b", adc_model_name="Generic 16-bit SAR", adc_lcsc_part_id="GENERIC",
        adc_bits=16, vref_v=3.3, vcc_v=5.0, v_target_v=2.5, v_sh_init_v=0.0,
        c_sh_pf=20.0, r_sw_ohm=100.0, t_acq_ns=500.0, opamp="MCP6002",
    )
    assert abs(adc_driver_loop._lsb_voltage(sar) - (3.3 / 4096.0)) < 1e-12
    assert abs(adc_driver_loop._lsb_voltage(ads) - (4.096 / 32768.0)) < 1e-12
    assert abs(adc_driver_loop._lsb_voltage(sar16) - (3.3 / 65536.0)) < 1e-12

    # 2. Closed-form charge redistribution initial droop for 12-bit SAR (C_sh=30pF, C_kick=3.3nF, dV=2.5V)
    dv_init_hand_mv = (30e-12 / (3.3e-9 + 30e-12)) * 2.5 * 1e3  # 22.5225 mV
    assert 22.0 < dv_init_hand_mv < 23.0

    # 3. Complex-plane Middlebrook identity T = (Tv*Ti - 1)/(Tv + Ti + 2) on analytical 2-pole op-amp
    a0 = 1e5
    fp1, fp2 = 10.0, 1.0e6
    freqs = np.logspace(0, 8, 2000)
    s = 1j * 2.0 * math.pi * freqs
    t_exact = a0 / ((1.0 + s / (2.0 * math.pi * fp1)) * (1.0 + s / (2.0 * math.pi * fp2)))
    # Exact Middlebrook impedance-loading relations: 1/(1+Tv) + 1/(1+Ti) = 1/(1+T)
    z_ratio = 0.05  # Z_out / Z_in loading ratio
    tv = (1.0 + t_exact) * (1.0 + z_ratio) - 1.0
    ti = (1.0 + t_exact) * (1.0 + 1.0 / z_ratio) - 1.0
    t_middlebrook = (tv * ti - 1.0) / (tv + ti + 2.0)
    assert float(np.max(np.abs(t_middlebrook - t_exact) / np.maximum(np.abs(t_exact), 1e-12))) < 1e-10

    mag_db = 20.0 * np.log10(np.abs(t_middlebrook))
    ph_deg = np.degrees(np.unwrap(np.angle(t_middlebrook)))
    idx = int(np.where((mag_db[:-1] >= 0.0) & (mag_db[1:] <= 0.0))[0][0])
    frac = (0.0 - mag_db[idx]) / (mag_db[idx + 1] - mag_db[idx])
    f_ugb = float(10.0 ** (math.log10(freqs[idx]) + frac * (math.log10(freqs[idx + 1]) - math.log10(freqs[idx]))))
    pm_num = 180.0 + float(ph_deg[idx] + frac * (ph_deg[idx + 1] - ph_deg[idx]))
    pm_exact = 180.0 - math.degrees(math.atan(f_ugb / fp1) + math.atan(f_ugb / fp2))
    assert abs(pm_num - pm_exact) < 0.05, f"Middlebrook PM mismatch: {pm_num} vs {pm_exact}"

    # 4. Stability verdict & AC-vs-Tran consistency gate check (via fast deterministic mock of SPICE subcalls)
    orig_ac = stability_analyzer.analyze_loop_stability_middlebrook
    orig_st = stability_analyzer.analyze_small_signal_step_response
    try:
        # Case A: Unstable low PM (20 deg) with high overshoot (55%) -> consistent, FAIL, exact c_load_nf
        stability_analyzer.analyze_loop_stability_middlebrook = lambda **kw: {"phase_margin_deg": 20.0, "gain_margin_db": 12.0, "unity_gain_crossover_hz": 380e3}
        stability_analyzer.analyze_small_signal_step_response = lambda **kw: {"overshoot_pct": 55.0, "opamp_pin_overshoot_pct": 55.0, "ringing_cycles": 3.0}
        ra = stability_analyzer.evaluate_capacitive_stability("MCP6002", c_load_f=10e-9, r_iso_ohm=0.0)
        assert ra["stability_pass"] is False and ra["cross_check_consistent"] is True and ra["c_load_nf"] == 10.0

        # Case B: Stable high PM (60 deg) with damped overshoot (8%) -> consistent, PASS
        stability_analyzer.analyze_loop_stability_middlebrook = lambda **kw: {"phase_margin_deg": 60.0, "gain_margin_db": None, "unity_gain_crossover_hz": 400e3}
        stability_analyzer.analyze_small_signal_step_response = lambda **kw: {"overshoot_pct": 8.0, "opamp_pin_overshoot_pct": 18.0, "ringing_cycles": 0.0}
        rb = stability_analyzer.evaluate_capacitive_stability("MCP6002", c_load_f=10e-9, r_iso_ohm=47.0)
        assert rb["stability_pass"] is True and rb["cross_check_consistent"] is True

        # Case C: Physically contradictory (PM=20 deg, r_iso=47, load ov=5% even if pin ov=25%) -> cross_check_consistent == False!
        stability_analyzer.analyze_loop_stability_middlebrook = lambda **kw: {"phase_margin_deg": 20.0, "gain_margin_db": 12.0, "unity_gain_crossover_hz": 380e3}
        stability_analyzer.analyze_small_signal_step_response = lambda **kw: {"overshoot_pct": 5.0, "opamp_pin_overshoot_pct": 25.0, "ringing_cycles": 0.0}
        rc = stability_analyzer.evaluate_capacitive_stability("MCP6002", c_load_f=10e-9, r_iso_ohm=47.0)
        assert rc["cross_check_consistent"] is False
        rc0 = stability_analyzer.evaluate_capacitive_stability("MCP6002", c_load_f=10e-9, r_iso_ohm=0.0)
        assert rc0["cross_check_consistent"] is True

        # Case D: Physically contradictory (PM=65 deg but overshoot=40%) -> cross_check_consistent == False & FAIL!
        stability_analyzer.analyze_loop_stability_middlebrook = lambda **kw: {"phase_margin_deg": 65.0, "gain_margin_db": None, "unity_gain_crossover_hz": 400e3}
        stability_analyzer.analyze_small_signal_step_response = lambda **kw: {"overshoot_pct": 40.0, "opamp_pin_overshoot_pct": 40.0, "ringing_cycles": 2.0}
        rd = stability_analyzer.evaluate_capacitive_stability("MCP6002", c_load_f=10e-9, r_iso_ohm=47.0)
        assert rd["cross_check_consistent"] is False and rd["stability_pass"] is False
    finally:
        stability_analyzer.analyze_loop_stability_middlebrook = orig_ac
        stability_analyzer.analyze_small_signal_step_response = orig_st

    return {
        "module": "engine.adc_driver_loop + engine.stability_analyzer",
        "passed": True,
        "sar_charge_share_droop_mv": round(dv_init_hand_mv, 3),
        "middlebrook_2pole_pm_exact_deg": round(pm_exact, 3),
        "middlebrook_2pole_pm_err_deg": round(abs(pm_num - pm_exact), 5),
    }


def oracle_verify_sim_and_red_team_gates() -> dict[str, Any]:
    """Verify `verify_simulation` and `red_team_critic` engineering gate boundaries with synthetic edge cases."""
    cat = load_parts_catalog(DEFAULT_PARTS_PATH)
    spec = AFESpec(
        vin_pp_v=0.084, f_sig_min_hz=100.0, f_sig_max_hz=100.0, f_test_hz=100.0,
        target_gain_vv=50.0, target_fc_hz=1000.0, vcc_v=5.0, target_vbias_v=2.5, opamp="MCP6002",
    )
    params = design_afe(spec, parts_path=DEFAULT_PARTS_PATH)

    def _sim(
        *, vout_dc=2.50, gain_db=33.897, fc=999.0, peaking=0.05, vout_max=4.58, vout_min=0.42, thd=0.12, s1_f3db=18000.0
    ) -> SimulationOutput:
        return SimulationOutput(
            ngspice_executable="ngspice-synthetic",
            cir_path="dummy.cir",
            returncode=0,
            stdout="",
            stderr="",
            op={"v(out)": vout_dc, "v(vbias)": 2.50},
            ac={"gain_out_pb_db": gain_db, "f_3db_hz": fc, "peaking_db": peaking, "stage1_f_3db_hz": s1_f3db},
            tran={"vout_max": vout_max, "vout_min": vout_min, "vout_pp": vout_max - vout_min, "vout_avg": vout_dc, "vin_pp": 0.084, "thd_pct": thd},
            ac_wave={},
            tran_wave={},
            noise={},
        )

    # Healthy baseline -> PASS
    r_ok = verify_sim.verify_simulation(params, _sim())
    assert r_ok["status"] == "PASS" and r_ok["failure_codes"] == []

    # High rail clipping against VOH (LM358 VOH=3.5V: vout_max=3.48 violates VOH margin even though 1.52V below Vcc)
    p_lm = copy.deepcopy(params)
    p_lm["opamp"]["voh_drop_v"] = 1.5
    p_lm["opamp"]["vol_offset_v"] = 0.25
    r_hi = verify_sim.verify_simulation(p_lm, _sim(vout_max=3.48))
    assert "CLIPPING_HIGH_RAIL" in r_hi["failure_codes"]

    # Low rail clipping against VOL (vout_min=0.28 is >=0.15V above GND, but only 0.03V above VOL=0.25V)
    r_lo = verify_sim.verify_simulation(p_lm, _sim(vout_min=0.28))
    assert "CLIPPING_LOW_RAIL" in r_lo["failure_codes"]

    # Gain error > 5% -> GAIN_ERROR_HIGH
    r_g = verify_sim.verify_simulation(params, _sim(gain_db=34.8))  # 54.95x (+9.9%)
    assert "GAIN_ERROR_HIGH" in r_g["failure_codes"]

    # Cutoff drift vs GBW_INSUFFICIENT classification
    r_fc = verify_sim.verify_simulation(params, _sim(fc=850.0, s1_f3db=18000.0))
    assert "FC_ERROR_HIGH" in r_fc["failure_codes"] and "GBW_INSUFFICIENT" not in r_fc["failure_codes"]
    r_gbw = verify_sim.verify_simulation(params, _sim(fc=800.0, s1_f3db=1200.0))
    assert "GBW_INSUFFICIENT" in r_gbw["failure_codes"]
    r_fc_hi = verify_sim.verify_simulation(params, _sim(fc=1200.0, s1_f3db=1200.0))
    assert "FC_ERROR_HIGH" in r_fc_hi["failure_codes"] and "GBW_INSUFFICIENT" not in r_fc_hi["failure_codes"]

    # DC bias drift -> DC_BIAS_DRIFT
    r_dc = verify_sim.verify_simulation(params, _sim(vout_dc=2.70))
    assert "DC_BIAS_DRIFT" in r_dc["failure_codes"]

    # THD excessive -> THD_EXCESSIVE
    r_thd = verify_sim.verify_simulation(params, _sim(thd=4.5))
    assert "THD_EXCESSIVE" in r_thd["failure_codes"]

    # Red-Team critic gates
    sch_tp = plan_zoned_layout(params, cat, enable_test_points=True)
    rt_ok = red_team_critic.run_red_team_audit(
        params, sim_report=r_ok, cal_report={"status": "PASS"}, sch_layout=sch_tp,
        require_high_precision=True, require_test_points=True, record_to_memory=False,
    )
    assert rt_ok["verdict"] == "PASS" and rt_ok["score_100"] == 100

    p_x7r = copy.deepcopy(params)
    p_x7r["stages"]["stage2_sallen_key_lpf"]["c_sk1_dielectric"] = "X7R"
    rt_x7r = red_team_critic.run_red_team_audit(p_x7r, require_high_precision=False, require_test_points=False, record_to_memory=False)
    assert any(f["code"] == "FILTER_CAP_DIELECTRIC_X7R" for f in rt_x7r["findings"])

    p_uv = copy.deepcopy(params)
    p_uv["opamp"]["part_name"] = "NE5532"
    rt_uv = red_team_critic.run_red_team_audit(p_uv, require_high_precision=False, require_test_points=False, record_to_memory=False)
    assert any(f["code"] == "OPAMP_SUPPLY_VIOLATION" for f in rt_uv["findings"])

    p_r2r = copy.deepcopy(params)
    p_r2r["opamp"]["part_name"] = "LM358"
    rt_r2r = red_team_critic.run_red_team_audit(p_r2r, require_high_precision=False, require_test_points=False, record_to_memory=False)
    assert any(f["code"] == "NON_R2R_LARGE_SWING_RISK" for f in rt_r2r["findings"])

    # Low-rail only swing risk (vout_lo=0.05 < vol+0.15, while vout_hi=1.95 well below VOH=3.5V)
    p_low = copy.deepcopy(p_r2r)
    p_low["spec"]["target_vbias_v"] = 1.0
    p_low["spec"]["vin_pp_v"] = 0.038
    rt_low = red_team_critic.run_red_team_audit(p_low, require_high_precision=False, require_test_points=False, record_to_memory=False)
    assert any(f["code"] == "NON_R2R_LARGE_SWING_RISK" for f in rt_low["findings"])

    # Safe small swing on LM358 with omitted target_vbias_v (exercises default vcc_v/2.0 -> PASS)
    p_safe_lm = copy.deepcopy(p_r2r)
    p_safe_lm["spec"].pop("target_vbias_v", None)
    p_safe_lm["spec"]["vin_pp_v"] = 0.02
    rt_safe = red_team_critic.run_red_team_audit(p_safe_lm, require_high_precision=False, require_test_points=False, record_to_memory=False)
    assert not any(f["code"] == "NON_R2R_LARGE_SWING_RISK" for f in rt_safe["findings"])

    return {"module": "engine.verify_sim + engine.red_team_critic", "passed": True, "checked_gates": 10}


def run_closed_form_physics_oracles() -> dict[str, Any]:
    """Execute all 6 independent closed-form physics & datasheet oracles."""
    checks = [
        oracle_calc_afe_closed_form(),
        oracle_error_budget_closed_form(),
        oracle_oscilloscope_fft_closed_form(),
        oracle_parasitic_ipc2141_closed_form(),
        oracle_adc_and_stability_closed_form(),
        oracle_verify_sim_and_red_team_gates(),
    ]
    return {
        "all_passed": all(c["passed"] for c in checks),
        "oracle_count": len(checks),
        "results": checks,
    }


# ============================================================================
# Part B: Deterministic In-Memory Python AST Code Mutation Testing Engine
# ============================================================================

def _sha256_file(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _is_inside_round_ndigits(parent: ast.AST | None, node: ast.AST) -> bool:
    return (
        isinstance(parent, ast.Call)
        and isinstance(parent.func, ast.Name)
        and parent.func.id == "round"
        and len(parent.args) >= 2
        and parent.args[1] is node
    )


def _is_dict_key_or_subscript(parent: ast.AST | None, node: ast.AST) -> bool:
    if isinstance(parent, ast.Subscript) and parent.slice is node:
        return True
    if isinstance(parent, ast.Dict) and node in parent.keys:
        return True
    return False


def _collect_mutation_sites(func_node: ast.FunctionDef, max_sites: int) -> list[dict[str, Any]]:
    """Collect deterministic, high-signal AST mutation sites inside a target function."""
    parent_map: dict[int, ast.AST] = {}
    for p in ast.walk(func_node):
        for ch in ast.iter_child_nodes(p):
            parent_map[id(ch)] = p

    # Skip docstring expression node
    docstring_node = (
        func_node.body[0]
        if func_node.body
        and isinstance(func_node.body[0], ast.Expr)
        and isinstance(func_node.body[0].value, ast.Constant)
        and isinstance(func_node.body[0].value.value, str)
        else None
    )

    # Skip string formatting (`JoinedStr`) & diagnostic message building
    ignored_ids: set[int] = set()
    for n in ast.walk(func_node):
        if n is docstring_node or isinstance(n, ast.JoinedStr):
            for sub in ast.walk(n):
                ignored_ids.add(id(sub))
        # Skip dict literal values that are purely cosmetic `round(..., k)` or string labels
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "round":
            if len(n.args) >= 2:
                ignored_ids.add(id(n.args[1]))

    sites: list[dict[str, Any]] = []
    node_idx = 0
    for node in ast.walk(func_node):
        idx_here = node_idx
        node_idx += 1
        if id(node) in ignored_ids:
            continue
        parent = parent_map.get(id(node))
        if _is_inside_round_ndigits(parent, node) or _is_dict_key_or_subscript(parent, node):
            continue

        lineno = getattr(node, "lineno", func_node.lineno)
        if isinstance(node, ast.BinOp) and type(node.op) in _BINOP_SWAPS:
            # Skip string concatenation or list concatenation heuristics
            if isinstance(node.left, ast.Constant) and isinstance(node.left.value, str):
                continue
            if isinstance(node.right, ast.Constant) and isinstance(node.right.value, str):
                continue
            new_op_cls = _BINOP_SWAPS[type(node.op)]
            sites.append(
                {
                    "node_index": idx_here,
                    "kind": "BinOp",
                    "lineno": lineno,
                    "before": ast.unparse(node),
                    "op_swap": (type(node.op).__name__, new_op_cls.__name__),
                    "new_op_cls": new_op_cls,
                }
            )
        elif isinstance(node, ast.Compare) and len(node.ops) == 1 and type(node.ops[0]) in _CMP_SWAPS:
            # Avoid mutating `is None` / `in` / type checks
            if isinstance(node.comparators[0], ast.Constant) and node.comparators[0].value is None:
                continue
            new_cmp_cls = _CMP_SWAPS[type(node.ops[0])]
            sites.append(
                {
                    "node_index": idx_here,
                    "kind": "Compare",
                    "lineno": lineno,
                    "before": ast.unparse(node),
                    "op_swap": (type(node.ops[0]).__name__, new_cmp_cls.__name__),
                    "new_op_cls": new_cmp_cls,
                }
            )
        elif isinstance(node, ast.BoolOp) and type(node.op) in _BOOL_SWAPS:
            new_bool_cls = _BOOL_SWAPS[type(node.op)]
            sites.append(
                {
                    "node_index": idx_here,
                    "kind": "BoolOp",
                    "lineno": lineno,
                    "before": ast.unparse(node),
                    "op_swap": (type(node.op).__name__, new_bool_cls.__name__),
                    "new_op_cls": new_bool_cls,
                }
            )

    # Spread deterministically across the function body if more than `max_sites`
    if len(sites) > max_sites:
        step = len(sites) / max_sites
        sites = [sites[int(i * step)] for i in range(max_sites)]
    return sites


def _compile_mutated_function(
    module: Any,
    func_name: str,
    func_ast_orig: ast.FunctionDef,
    site: dict[str, Any],
) -> tuple[Callable[..., Any], str]:
    """Deep-copy `func_ast_orig`, apply one AST mutation at `site['node_index']`, and compile in `module.__dict__`."""
    tree = ast.Module(body=[copy.deepcopy(func_ast_orig)], type_ignores=[])
    target_fn = tree.body[0]
    after_expr = ""
    for i, node in enumerate(ast.walk(target_fn)):
        if i == site["node_index"]:
            if site["kind"] == "BinOp" and isinstance(node, ast.BinOp):
                node.op = site["new_op_cls"]()
                after_expr = ast.unparse(node)
            elif site["kind"] == "Compare" and isinstance(node, ast.Compare):
                node.ops[0] = site["new_op_cls"]()
                after_expr = ast.unparse(node)
            elif site["kind"] == "BoolOp" and isinstance(node, ast.BoolOp):
                node.op = site["new_op_cls"]()
                after_expr = ast.unparse(node)
            break

    ast.fix_missing_locations(tree)
    code_obj = compile(tree, filename=f"<ast_mutant:{module.__name__}.{func_name}>", mode="exec")
    local_ns: dict[str, Any] = {}
    exec(code_obj, module.__dict__, local_ns)
    return local_ns[func_name], after_expr


MUTATION_TARGETS: list[tuple[str, str, int, Callable[[], dict[str, Any]]]] = [
    ("engine.calc_afe", "select_bias_divider", 8, oracle_calc_afe_closed_form),
    ("engine.calc_afe", "select_stage1_gain_resistors", 8, oracle_calc_afe_closed_form),
    ("engine.calc_afe", "select_sallen_key_butterworth", 8, oracle_calc_afe_closed_form),
    ("engine.verify_sim", "verify_simulation", 10, oracle_verify_sim_and_red_team_gates),
    ("engine.error_budget_analyzer", "compute_thermal_drift_budget", 10, oracle_error_budget_closed_form),
    ("engine.oscilloscope_parser", "analyze_waveform_channel", 10, oracle_oscilloscope_fft_closed_form),
    ("engine.parasitic_backannotator", "compute_microstrip_c_pf_per_mm", 8, oracle_parasitic_ipc2141_closed_form),
    ("engine.parasitic_backannotator", "_estimate_pad_cap_pf", 6, oracle_parasitic_ipc2141_closed_form),
    ("engine.adc_driver_loop", "_lsb_voltage", 4, oracle_adc_and_stability_closed_form),
    ("engine.stability_analyzer", "evaluate_capacitive_stability", 8, oracle_adc_and_stability_closed_form),
    ("engine.red_team_critic", "_check_filter_dielectrics", 4, oracle_verify_sim_and_red_team_gates),
    ("engine.red_team_critic", "_check_opamp_supply_and_swing", 8, oracle_verify_sim_and_red_team_gates),
]


def run_ast_mutation_audit(
    *,
    out_json: Path | None = DEFAULT_MUTATION_AUDIT_JSON,
) -> dict[str, Any]:
    """Run all 6 closed-form oracles + in-memory AST code mutation audit across 7 core physics modules."""
    t0_all = time.perf_counter()

    # 1. Verify baseline closed-form oracles pass BEFORE mutating
    oracle_report = run_closed_form_physics_oracles()
    if not oracle_report["all_passed"]:
        raise RuntimeError("Baseline closed-form physics oracles failed before mutation audit!")

    # 2. Hash all target source files on disk to prove 100% zero disk mutation
    mod_paths: dict[str, Path] = {}
    hashes_before: dict[str, str] = {}
    for mod_name, _, _, _ in MUTATION_TARGETS:
        mod = importlib.import_module(mod_name)
        src_p = Path(inspect.getsourcefile(mod) or "").resolve()
        mod_paths[mod_name] = src_p
        hashes_before[mod_name] = _sha256_file(src_p)

    # 3. Execute AST mutants per target function
    module_summaries: dict[str, dict[str, Any]] = {}
    total_mutants = 0
    total_killed = 0
    survived_details: list[dict[str, Any]] = []

    for mod_name, func_name, max_sites, oracle_fn in MUTATION_TARGETS:
        mod = importlib.import_module(mod_name)
        orig_fn = getattr(mod, func_name)
        src_text = mod_paths[mod_name].read_text(encoding="utf-8")
        mod_tree = ast.parse(src_text)
        func_ast = next(
            (n for n in mod_tree.body if isinstance(n, ast.FunctionDef) and n.name == func_name),
            None,
        )
        if func_ast is None:
            continue

        sites = _collect_mutation_sites(func_ast, max_sites=max_sites)
        ms = module_summaries.setdefault(
            mod_name,
            {"module": mod_name, "functions": [], "total_mutants": 0, "killed": 0, "survived": 0, "kill_rate_pct": 0.0},
        )
        ms["functions"].append(func_name)

        for site in sites:
            total_mutants += 1
            ms["total_mutants"] += 1
            mutated_fn, after_expr = _compile_mutated_function(mod, func_name, func_ast, site)
            killed = False
            kill_reason = ""
            try:
                setattr(mod, func_name, mutated_fn)
                oracle_fn()
            except BaseException as exc:  # AssertionError / ZeroDivisionError / ValueError / etc.
                killed = True
                kill_reason = f"{type(exc).__name__}: {str(exc)[:100]}"
            finally:
                setattr(mod, func_name, orig_fn)

            if killed:
                total_killed += 1
                ms["killed"] += 1
            else:
                ms["survived"] += 1
                survived_details.append(
                    {
                        "module": mod_name,
                        "function": func_name,
                        "line": site["lineno"],
                        "kind": site["kind"],
                        "swap": f"{site['op_swap'][0]} -> {site['op_swap'][1]}",
                        "before": site["before"][:120],
                        "after": after_expr[:120],
                    }
                )

    for ms in module_summaries.values():
        ms["kill_rate_pct"] = round(ms["killed"] / ms["total_mutants"] * 100.0, 2) if ms["total_mutants"] > 0 else 0.0

    # 4. Verify disk immutability
    hashes_after = {m: _sha256_file(p) for m, p in mod_paths.items()}
    all_unchanged = hashes_before == hashes_after

    kill_rate = (total_killed / total_mutants * 100.0) if total_mutants > 0 else 0.0
    report: dict[str, Any] = {
        "schema_version": "3.0.0",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "platform": sys.platform,
        "engine_type": "python_ast_in_memory_mutator",
        "mutmut_windows_note": "win32 lacks POSIX os.fork() required by mutmut; deterministic in-memory AST mutator executed with zero disk side effects.",
        "all_source_files_unchanged": all_unchanged,
        "closed_form_oracles": oracle_report,
        "summary": {
            "modules_audited": len(module_summaries),
            "functions_audited": len(MUTATION_TARGETS),
            "total_mutants": total_mutants,
            "killed_mutants": total_killed,
            "survived_mutants": total_mutants - total_killed,
            "mutation_kill_rate_pct": round(kill_rate, 2),
            "gate_min_kill_rate_pct": 85.0,
            "gate_passed": bool(all_unchanged and total_mutants >= 45 and kill_rate >= 85.0),
            "duration_s": round(time.perf_counter() - t0_all, 3),
        },
        "per_module": list(module_summaries.values()),
        "survived_mutant_list": survived_details,
    }

    if out_json is not None:
        out_json.parent.mkdir(parents=True, exist_ok=True)
        out_json.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Phase 11D (S3) closed-form physics oracles & AST code mutation audit.")
    parser.add_argument("--out-json", type=Path, default=DEFAULT_MUTATION_AUDIT_JSON)
    args = parser.parse_args()
    rep = run_ast_mutation_audit(out_json=args.out_json)
    s = rep["summary"]
    print(
        f"[S3-AST-MUTATION] Modules={s['modules_audited']} Functions={s['functions_audited']} "
        f"| Killed={s['killed_mutants']}/{s['total_mutants']} ({s['mutation_kill_rate_pct']}%) "
        f"| Survived={s['survived_mutants']} | DiskImmutable={rep['all_source_files_unchanged']} "
        f"| Gate={'PASS' if s['gate_passed'] else 'FAIL'} ({s['duration_s']}s)"
    )
    return 0 if s["gate_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
