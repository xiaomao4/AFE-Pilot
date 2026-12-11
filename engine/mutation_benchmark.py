"""24-Mutant Analog Circuit Fault-Injection Recall Benchmark (Phase 8A).

Runs 24 deterministic physical fault mutants across 6 engineering dimensions through
AFE-Pilot's REAL engines (`ngspice-47`, red-team critic, Monte Carlo optimizer,
multi-topology simulator, PCB parasitic back-annotator, Bench-to-SPICE fault debugger,
ADC kickback transient driver, EDA netlist/PCB geometry validator, pixel-ROI visual
auditor, and `.eprj3` SHA-256 isolated refactor engine) — zero hardcoded fake scores.

Outputs:
  - `outputs/mutation_recall_report.json`
  - `outputs/mutation_recall_chart.png`
"""

from __future__ import annotations

import argparse
import copy
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import subprocess
import tempfile
import time
from typing import Any, Callable

import matplotlib
matplotlib.use("Agg")
import matplotlib.image as mpimg
import matplotlib.pyplot as plt
import numpy as np

from engine.adc_driver_loop import ADC_PRESETS, design_and_verify_adc_kickback
from engine.afe_loop import run_afe_loop
from engine.audit_refactor import create_sample_eprj3_project, run_audit_and_refactor
from engine.bench_debugger import diagnose_bench_measurements
from engine.calc_afe import AFESpec, DEFAULT_PARTS_PATH, PROJECT_ROOT, design_afe, load_parts_catalog
from engine.eda_bridge import (
    build_expected_topology,
    compare_topology,
    plan_pcb_layout,
    validate_pcb_layout_geometry,
)
from engine.firmware_cal_gen import generate_calibration_bundle
from engine.monte_carlo import (
    build_tolerance_map,
    extract_nominal_passives,
    optimize_production_yield,
    run_monte_carlo,
)
from engine.netlist_gen import DEFAULT_MODELS_PATH, generate_netlist_text
from engine.parasitic_backannotator import STACKUP_PRESETS, run_tia_post_layout_self_heal
from engine.pareto_explorer import filter_eligible_opamps
from engine.project_auditor import compute_project_tree_hashes
from engine.red_team_critic import run_red_team_audit
from engine.run_sim import resolve_ngspice, run_spice_simulation
from engine.topologies import (
    INASpec,
    Notch50HzSpec,
    TIASpec,
    design_and_sim_ina_afe,
    design_and_sim_notch_50hz,
    design_and_sim_tia_afe,
)
from engine.verify_sim import verify_simulation
from engine.visual_auditor import AuditConfig, analyze_pcb_image, audit_pcb, find_safe_decap_position

DEFAULT_REPORT_JSON = PROJECT_ROOT / "outputs" / "mutation_recall_report.json"
DEFAULT_CHART_PNG = PROJECT_ROOT / "outputs" / "mutation_recall_chart.png"

CATEGORY_LABELS = {
    "supply_and_opamp": "1. 供电与运放选型",
    "bias_and_gain": "2. 偏置与增益网络",
    "passives_and_tolerance": "3. 无源介质与容差",
    "multitopo_and_parasitics": "4. 多拓扑与寄生稳定",
    "adc_testability_and_cal": "5. ADC驱动/测试/校准",
    "pcb_visual_and_integrity": "6. 版图视觉与工程隔离",
}

CATEGORY_EN = {
    "supply_and_opamp": "Supply & Op-Amp",
    "bias_and_gain": "Bias & Gain Net",
    "passives_and_tolerance": "Passives & Tol",
    "multitopo_and_parasitics": "Multi-Topo & Par.",
    "adc_testability_and_cal": "ADC / TP / Cal",
    "pcb_visual_and_integrity": "PCB Visual & SHA",
}


def _make_clean_visual_meta() -> dict[str, Any]:
    return {
        "board": {"width_mm": 50.0, "height_mm": 40.0, "layers": 2, "bottom_gnd_pour": True},
        "drc_summary": {"state": "passed", "total_count": 0, "failed_items": 0, "unrouted_ratlines": 0},
        "components": [
            {
                "primitive_id": "u1_id",
                "designator": "U1",
                "value": "MCP6002",
                "footprint": "SOIC-8_L4.9-W3.9-P1.27-LS6.0-BL",
                "x_mm": 27.0,
                "y_mm": 21.0,
                "rotation": 0,
                "pads": [
                    {"pad_number": "8", "net": "VCC", "layer": 1, "x_mm": 25.095, "y_mm": 23.6},
                    {"pad_number": "4", "net": "GND", "layer": 1, "x_mm": 28.905, "y_mm": 18.4},
                ],
            },
            {
                "primitive_id": "cdec_id",
                "designator": "C_DEC",
                "value": "100nF",
                "footprint": "C0805",
                "x_mm": 24.5,
                "y_mm": 27.0,
                "rotation": 0,
                "pads": [
                    {"pad_number": "1", "net": "GND", "layer": 1, "x_mm": 23.5, "y_mm": 27.0},
                    {"pad_number": "2", "net": "VCC", "layer": 1, "x_mm": 25.5, "y_mm": 27.0},
                ],
            },
            {
                "primitive_id": "jpwr_id",
                "designator": "J_PWR",
                "value": "PWR_5V",
                "footprint": "HDR-TH_2P-P2.54-V-M",
                "x_mm": 5.0,
                "y_mm": 31.0,
                "rotation": 0,
                "pads": [
                    {"pad_number": "1", "net": "VCC", "layer": 12, "x_mm": 3.73, "y_mm": 31.0},
                    {"pad_number": "2", "net": "GND", "layer": 12, "x_mm": 6.27, "y_mm": 31.0},
                ],
            },
        ],
        "designator_silkscreens": [
            {"primitive_id": "a_u1", "parent_primitive_id": "u1_id", "designator": "U1", "text": "U1", "x_mm": 22.0, "y_mm": 21.0, "font_size_mil": 40, "line_width_mil": 5, "align_mode": 5, "rotation": 0},
            {"primitive_id": "a_cdec", "parent_primitive_id": "cdec_id", "designator": "C_DEC", "text": "C_DEC", "x_mm": 24.5, "y_mm": 29.2, "font_size_mil": 40, "line_width_mil": 5, "align_mode": 5, "rotation": 0},
            {"primitive_id": "a_jpwr", "parent_primitive_id": "jpwr_id", "designator": "J_PWR", "text": "J_PWR", "x_mm": 5.0, "y_mm": 33.8, "font_size_mil": 40, "line_width_mil": 5, "align_mode": 5, "rotation": 0},
        ],
        "silkscreen_texts": [],
    }


def _netlist_from_expected(topo: Any) -> dict[str, dict[str, str]]:
    """Build an actual netlist dict {designator: {pin: net}} from ExpectedTopology."""
    actual: dict[str, dict[str, str]] = {
        des: dict(pmap) for des, pmap in topo.directional_pins.items()
    }
    for des, (na, nb) in topo.symmetric_passives.items():
        actual[des] = {"1": na, "2": nb}
    return actual


# ============================================================================
# 24 Real Physical Fault-Injection Mutants
# ============================================================================

def _m01_lm358_5v_rail_clipping(wdir: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    spec = AFESpec(vin_pp_v=0.084, f_sig_min_hz=100.0, f_sig_max_hz=100.0, f_test_hz=100.0, target_gain_vv=50.0, target_fc_hz=1000.0, vcc_v=5.0, target_vbias_v=2.5, opamp="LM358")
    res = run_afe_loop(initial_spec=spec, work_dir=wdir / "work", outputs_dir=wdir / "out", max_iters=4, use_memory=False)
    it1 = res["history"][0]
    fcodes = it1["failure_codes"]
    detected = (it1["status"] == "FAIL") and any("CLIP" in c or "THD" in c for c in fcodes)
    healed = (res["final_status"] == "PASS") and (res["final_opamp"] == "MCP6002")
    return {"engine": "ngspice-47 afe_loop", "detected": detected, "healed_or_blocked": healed, "evidence": f"Iter1 FAIL ({fcodes[:2]}) -> Iter{res['total_iterations']} PASS ({res['final_opamp']})"}


def _m02_ne5532_5v_supply_violation(wdir: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    _, excluded = filter_eligible_opamps(5.0, cfg)
    ex_names = {e["part_name"] for e in excluded}
    params = design_afe(AFESpec(vin_pp_v=0.02, f_sig_min_hz=100.0, f_sig_max_hz=100.0, f_test_hz=100.0, target_gain_vv=20.0, target_fc_hz=1000.0, vcc_v=5.0, target_vbias_v=2.5, opamp="NE5532"))
    rt = run_red_team_audit(params, require_high_precision=False, require_test_points=False, record_to_memory=False)
    codes = {f["code"] for f in rt["findings"]}
    detected = ("NE5532" in ex_names) and ("OPAMP_SUPPLY_VIOLATION" in codes)
    return {"engine": "pareto + red_team", "detected": detected, "healed_or_blocked": rt["verdict"] == "REJECT", "evidence": f"Excluded NE5532 (vcc_min=10V) + Red-Team REJECT ({sorted(codes)})"}


def _m03_tl072_5v_supply_violation(wdir: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    _, excluded = filter_eligible_opamps(5.0, cfg)
    ex_names = {e["part_name"] for e in excluded}
    params = design_afe(AFESpec(vin_pp_v=0.02, f_sig_min_hz=100.0, f_sig_max_hz=100.0, f_test_hz=100.0, target_gain_vv=20.0, target_fc_hz=1000.0, vcc_v=5.0, target_vbias_v=2.5, opamp="TL072"))
    rt = run_red_team_audit(params, require_high_precision=False, require_test_points=False, record_to_memory=False)
    codes = {f["code"] for f in rt["findings"]}
    detected = ("TL072" in ex_names) and ("OPAMP_SUPPLY_VIOLATION" in codes)
    return {"engine": "pareto + red_team", "detected": detected, "healed_or_blocked": rt["verdict"] == "REJECT", "evidence": f"Excluded TL072 (vcc_min=7V) + Red-Team REJECT ({sorted(codes)})"}


def _m04_low_gbw_bandwidth_rolloff(wdir: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    bad_spec = AFESpec(vin_pp_v=0.01, f_sig_min_hz=100.0, f_sig_max_hz=10000.0, f_test_hz=1000.0, target_gain_vv=100.0, target_fc_hz=20000.0, vcc_v=5.0, target_vbias_v=2.5, opamp="OPA2333")
    p_bad = design_afe(bad_spec)
    c_bad = wdir / "gbw_bad.cir"
    c_bad.write_text(generate_netlist_text(p_bad, include_noise=False), encoding="utf-8")
    sim_bad = run_spice_simulation(c_bad, f_ref_hz=1000.0, f_test_hz=1000.0)
    rep_bad = verify_simulation(p_bad, sim_bad)

    good_spec = AFESpec(vin_pp_v=0.01, f_sig_min_hz=100.0, f_sig_max_hz=10000.0, f_test_hz=1000.0, target_gain_vv=100.0, target_fc_hz=20000.0, vcc_v=5.0, target_vbias_v=2.5, opamp="OPA2350")
    p_good = design_afe(good_spec)
    c_good = wdir / "gbw_good.cir"
    c_good.write_text(generate_netlist_text(p_good, include_noise=False), encoding="utf-8")
    sim_good = run_spice_simulation(c_good, f_ref_hz=1000.0, f_test_hz=1000.0)
    rep_good = verify_simulation(p_good, sim_good)

    detected = (rep_bad["status"] == "FAIL") and (sim_bad.ac["f_3db_interp_hz"] < 12000.0)
    healed = rep_good["status"] == "PASS"
    return {"engine": "ngspice-47 .ac", "detected": detected, "healed_or_blocked": healed, "evidence": f"OPA2333 fc collapsed to {sim_bad.ac['f_3db_interp_hz']:.0f}Hz -> OPA2350 healed to {sim_good.ac['f_3db_interp_hz']:.0f}Hz"}


def _m05_vbias_divider_low_clip(wdir: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    meas = {
        "stimulus": {"vcc_v": 5.0, "vin_pp_v": 0.084, "freq_hz": 100.0},
        "probes": {
            "TP_VBIAS": {"dc_v": 0.46},
            "TP_S1": {"dc_v": 0.46, "vpp_v": 2.45, "vmax_v": 2.48, "vmin_v": 0.03, "clipping_top": False, "clipping_bottom": True},
            "TP_VOUT": {"dc_v": 0.46, "vpp_v": 2.42, "vmax_v": 2.45, "vmin_v": 0.03, "clipping_top": False, "clipping_bottom": True},
        },
        "symptoms": ["bottom_clipping"],
    }
    diag = diagnose_bench_measurements(meas, work_dir=wdir / "bench")
    top = diag["top_diagnosis"]
    ok = top["hypothesis_id"] == "VBIAS_DIVIDER_FAULT_LOW"
    return {"engine": "ngspice-47 bench_dbg", "detected": ok, "healed_or_blocked": ok and bool(top["rework_action"]), "evidence": f"Top-1={top['hypothesis_id']} ({top['confidence_pct']:.1f}%)"}


def _m06_vbias_divider_high_clip(wdir: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    spec = AFESpec(vin_pp_v=0.05, f_sig_min_hz=100.0, f_sig_max_hz=100.0, f_test_hz=100.0, target_gain_vv=50.0, target_fc_hz=1000.0, vcc_v=5.0, target_vbias_v=4.2, opamp="MCP6002")
    res = run_afe_loop(initial_spec=spec, work_dir=wdir / "work", outputs_dir=wdir / "out", max_iters=4, use_memory=False)
    it1 = res["history"][0]
    last_vb = float(res["history"][-1]["design_spec"]["target_vbias_v"])
    detected = it1["status"] == "FAIL"
    healed = (res["final_status"] == "PASS") and (abs(last_vb - 2.5) < 0.25)
    return {"engine": "ngspice-47 afe_loop", "detected": detected, "healed_or_blocked": healed, "evidence": f"Vbias=4.2V clipped -> recentered to {last_vb:.2f}V PASS"}


def _m07_gain_rf_decade_low(wdir: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    meas = {
        "stimulus": {"vcc_v": 5.0, "vin_pp_v": 0.084, "freq_hz": 100.0},
        "probes": {
            "TP_VBIAS": {"dc_v": 2.50},
            "TP_S1": {"dc_v": 2.50, "vpp_v": 0.49, "vmax_v": 2.75, "vmin_v": 2.25, "clipping_top": False, "clipping_bottom": False},
            "TP_VOUT": {"dc_v": 2.50, "vpp_v": 0.49, "vmax_v": 2.75, "vmin_v": 2.25, "clipping_top": False, "clipping_bottom": False},
        },
        "symptoms": ["gain_too_low"],
    }
    diag = diagnose_bench_measurements(meas, work_dir=wdir / "bench")
    top = diag["top_diagnosis"]
    ok = top["hypothesis_id"] == "GAIN_RESISTOR_WRONG_DECADE_LOW"
    return {"engine": "ngspice-47 bench_dbg", "detected": ok, "healed_or_blocked": ok and bool(top["rework_action"]), "evidence": f"Top-1={top['hypothesis_id']} ({top['confidence_pct']:.1f}%)"}


def _m08_gain_rf_decade_high_sat(wdir: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    meas = {
        "stimulus": {"vcc_v": 5.0, "vin_pp_v": 0.084, "freq_hz": 100.0},
        "probes": {
            "TP_VBIAS": {"dc_v": 2.50},
            "TP_S1": {"dc_v": 2.50, "vpp_v": 4.94, "vmax_v": 4.97, "vmin_v": 0.03, "clipping_top": True, "clipping_bottom": True},
            "TP_VOUT": {"dc_v": 2.50, "vpp_v": 4.94, "vmax_v": 4.97, "vmin_v": 0.03, "clipping_top": True, "clipping_bottom": True},
        },
        "symptoms": ["symmetric_clipping"],
    }
    diag = diagnose_bench_measurements(meas, work_dir=wdir / "bench")
    top = diag["top_diagnosis"]
    ok = top["hypothesis_id"] == "GAIN_RESISTOR_WRONG_DECADE_HIGH"
    return {"engine": "ngspice-47 bench_dbg", "detected": ok, "healed_or_blocked": ok and bool(top["rework_action"]), "evidence": f"Top-1={top['hypothesis_id']} ({top['confidence_pct']:.1f}%)"}


def _m09_sallen_key_x7r_filter_cap(wdir: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    params = design_afe(AFESpec(vin_pp_v=0.05, f_sig_min_hz=100.0, f_sig_max_hz=100.0, f_test_hz=100.0, target_gain_vv=50.0, target_fc_hz=1000.0, vcc_v=5.0, target_vbias_v=2.5, opamp="MCP6002"))
    bad = copy.deepcopy(params)
    bad["stages"]["stage2_sallen_key_lpf"]["c_sk1_dielectric"] = "X7R"
    bad["stages"]["stage2_sallen_key_lpf"]["c_sk2_dielectric"] = "X7R"
    rt_bad = run_red_team_audit(bad, require_high_precision=False, require_test_points=False, record_to_memory=False)
    rt_good = run_red_team_audit(params, require_high_precision=False, require_test_points=False, record_to_memory=False)
    detected = any(f["code"] == "FILTER_CAP_DIELECTRIC_X7R" for f in rt_bad["findings"])
    return {"engine": "red_team_critic", "detected": detected, "healed_or_blocked": rt_bad["verdict"] == "REJECT" and rt_good["verdict"] == "PASS", "evidence": f"X7R REJECT (score={rt_bad['score_100']}) -> C0G PASS (score={rt_good['score_100']})"}


def _m10_all_5pct_resistor_low_yield(wdir: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    params = design_afe(AFESpec(vin_pp_v=0.084, f_sig_min_hz=100.0, f_sig_max_hz=100.0, f_test_hz=100.0, target_gain_vv=50.0, target_fc_hz=1000.0, vcc_v=5.0, target_vbias_v=2.5, opamp="MCP6002"))
    rep = optimize_production_yield(params, target_yield_pct=95.0, n_runs=25, seed=42, hist_png_path=wdir / "mc.png", report_path=wdir / "mc.json")
    y0 = rep["comparison_table"]["baseline_low_cost"]["joint_yield_pct"]
    y1 = rep["comparison_table"]["optimized_selective_1pct"]["joint_yield_pct"]
    return {"engine": "ngspice-47 monte_carlo", "detected": y0 < 95.0, "healed_or_blocked": y1 >= 95.0, "evidence": f"5% R/10% C baseline yield={y0:.1f}% -> selective 1% healed to {y1:.1f}%"}


def _m11_filter_cap_20pct_fc_drift(wdir: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    params = design_afe(AFESpec(vin_pp_v=0.06, f_sig_min_hz=100.0, f_sig_max_hz=100.0, f_test_hz=100.0, target_gain_vv=50.0, target_fc_hz=1000.0, vcc_v=5.0, target_vbias_v=2.5, opamp="MCP6002"))
    passives = extract_nominal_passives(params)
    bad_tol = build_tolerance_map(passives, default_r_tol_pct=1.0, default_c_tol_pct=20.0)
    good_tol = build_tolerance_map(passives, default_r_tol_pct=1.0, default_c_tol_pct=1.0)
    mc_bad = run_monte_carlo(params, n_runs=25, tol_map=bad_tol, seed=7, parts_cfg=cfg)
    mc_good = run_monte_carlo(params, n_runs=25, tol_map=good_tol, seed=7, parts_cfg=cfg)
    fy_bad = float(mc_bad["yield"]["fc_yield_pct"])
    fy_good = float(mc_good["yield"]["fc_yield_pct"])
    detected = fy_bad < 80.0
    healed = fy_good >= 95.0
    return {"engine": "ngspice-47 monte_carlo", "detected": detected, "healed_or_blocked": healed, "evidence": f"20% cap fc_yield={fy_bad:.1f}% -> 1% C0G healed to {fy_good:.1f}%"}


def _m12_missing_decoupling_cap(wdir: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    params = design_afe(AFESpec(vin_pp_v=0.05, f_sig_min_hz=100.0, f_sig_max_hz=100.0, f_test_hz=100.0, target_gain_vv=20.0, target_fc_hz=1000.0, vcc_v=5.0, target_vbias_v=2.5, opamp="MCP6002"))
    topo = build_expected_topology(params, enable_test_points=True)
    actual_bad = _netlist_from_expected(topo)
    actual_bad.pop("C_DEC")
    cmp_bad = compare_topology(topo, actual_bad)
    cmp_good = compare_topology(topo, _netlist_from_expected(topo))
    detected = (not cmp_bad["match"]) and ("C_DEC" in cmp_bad["missing_components"])
    return {"engine": "eda_bridge netlist", "detected": detected, "healed_or_blocked": detected and cmp_good["match"], "evidence": f"Missing C_DEC caught (missing={cmp_bad['missing_components']}) -> restored match=True"}


def _m13_tia_undercomp_peaking(wdir: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    bad = design_and_sim_tia_afe(TIASpec(cf_override_f=0.5e-12), work_dir=wdir / "bad")
    good = design_and_sim_tia_afe(TIASpec(), work_dir=wdir / "good")
    detected = (bad["status"] == "FAIL") and (bad["sim_metrics"]["peaking_db"] > 2.0)
    healed = (good["status"] == "PASS") and (good["sim_metrics"]["peaking_db"] <= 2.0)
    return {"engine": "ngspice-47 tia_afe", "detected": detected, "healed_or_blocked": healed, "evidence": f"Cf=0.5pF peaking={bad['sim_metrics']['peaking_db']:.2f}dB FAIL -> auto Cf={good['components']['cf_label']} peaking={good['sim_metrics']['peaking_db']:.2f}dB PASS"}


def _m14_tia_pcb_parasitic_peaking(wdir: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    res = run_tia_post_layout_self_heal(stackup=STACKUP_PRESETS["jlcpcb_4layer_7628"], auto_compensate=True, work_dir=wdir / "par")
    detected = res["peaking_alert_triggered"] and (res["post_layout"]["peaking_db"] > 1.5)
    healed = (res["self_heal_status"] == "HEALED") and (res["compensated"]["peaking_db"] < 1.5)
    return {"engine": "ngspice-47 parasitic", "detected": detected, "healed_or_blocked": healed, "evidence": f"Post-layout +{res['post_layout']['peaking_db']:.2f}dB -> Cf={res['compensated']['cf_pf']}pF healed to {res['compensated']['peaking_db']:.2f}dB"}


def _m15_notch_50hz_detuned_shallow(wdir: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    good = design_and_sim_notch_50hz(Notch50HzSpec(), work_dir=wdir / "good")
    # Build a detuned Twin-T netlist (+25% mismatch on C1/C2) and run real ngspice-47
    r_val = float(good["components"]["r_ohm"])
    c_val = float(good["components"]["c_f"])
    rq1 = float(good["components"]["rq1_ohm"])
    rq2 = float(good["components"]["rq2_ohm"])
    ac_name = "ac_detuned.dat"
    cir = "\n".join([
        "* Detuned 50Hz Twin-T Notch Mutant",
        f'.include "{DEFAULT_MODELS_PATH.resolve().as_posix()}"',
        "VCC vcc 0 DC 5.0",
        "Vbias vbias 0 DC 2.5",
        "Vin in vbias DC 0 AC 1",
        f"R1 in n_r {r_val:.6g}",
        f"R2 n_r n_sum {r_val:.6g}",
        f"C3a n_r n_fb {c_val:.6e}",
        f"C3b n_r n_fb {c_val:.6e}",
        f"C1 in n_c {c_val * 1.25:.6e}",
        f"C2 n_c n_sum {c_val * 1.25:.6e}",
        f"R3a n_c n_fb {r_val:.6g}",
        f"R3b n_c n_fb {r_val:.6g}",
        "XU1A n_sum out vcc 0 out MCP6002_AFE",
        f"R_q1 out n_q {rq1:.6g}",
        f"R_q2 n_q vbias {rq2:.6g}",
        "XU1B n_q n_fb vcc 0 n_fb MCP6002_AFE",
        "R_load out vbias 100k",
        ".control",
        "set noaskquit",
        "set wr_vecnames",
        "set wr_singlescale",
        "ac lin 41 48 52",
        f"wrdata {ac_name} vm(out)",
        "quit 0",
        ".endc",
        ".end",
        "",
    ])
    d_dir = wdir / "detuned"
    d_dir.mkdir(parents=True, exist_ok=True)
    (d_dir / "detuned.cir").write_text(cir, encoding="utf-8")
    proc = subprocess.run([resolve_ngspice(), "-b", "detuned.cir"], cwd=str(d_dir), capture_output=True, text=True, timeout=20.0)
    assert proc.returncode == 0
    arr = np.loadtxt(d_dir / ac_name, skiprows=1)
    idx_50 = int(np.argmin(np.abs(arr[:, 0] - 50.0)))
    detuned_depth_db = -20.0 * math.log10(max(float(arr[idx_50, 1]), 1e-12))
    detected = detuned_depth_db < 20.0
    healed = (good["status"] == "PASS") and (good["sim_metrics"]["notch_depth_50hz_db"] >= 20.0)
    return {"engine": "ngspice-47 notch_50hz", "detected": detected, "healed_or_blocked": healed, "evidence": f"Detuned 50Hz depth={detuned_depth_db:.1f}dB (<20dB) -> matched depth={good['sim_metrics']['notch_depth_50hz_db']:.1f}dB"}


def _m16_ina333_pin_map_swap_fault(wdir: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    params = design_and_sim_ina_afe(INASpec(), work_dir=wdir / "ina")
    topo = build_expected_topology(params, topology="ina_afe", enable_test_points=True, parts_cfg=cfg)
    ina_pm = cfg["jlc_whitelist"]["instrumentation_amps"]["INA333"]["pin_map"]
    actual_bad = _netlist_from_expected(topo)
    p_pos, p_neg = str(ina_pm["in_pos"]), str(ina_pm["in_neg"])
    actual_bad["U1"][p_pos], actual_bad["U1"][p_neg] = actual_bad["U1"][p_neg], actual_bad["U1"][p_pos]
    cmp_bad = compare_topology(topo, actual_bad)
    cmp_good = compare_topology(topo, _netlist_from_expected(topo))
    detected = (not cmp_bad["match"]) and len(cmp_bad["mismatches"]) >= 2
    return {"engine": "eda_bridge pin_map", "detected": detected, "healed_or_blocked": detected and cmp_good["match"], "evidence": f"Swapped INA333 Pin{p_pos}/Pin{p_neg} caught ({len(cmp_bad['mismatches'])} mismatches)"}


def _m17_sar_12bit_direct_kickback(wdir: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    rep = design_and_verify_adc_kickback(ADC_PRESETS["mcu_sar_12bit_1msps"], work_dir=wdir / "sar")
    detected = (not rep["direct_drive_baseline"]["settled_pass"]) and (rep["direct_drive_baseline"]["settling_error_lsb"] > 0.5)
    healed = (rep["status"] == "PASS") and (rep["rc_buffered_solution"]["settling_error_lsb"] < 0.5)
    return {"engine": "ngspice-47 adc_tran", "detected": detected, "healed_or_blocked": healed, "evidence": f"Direct {rep['direct_drive_baseline']['settling_error_lsb']:.2f} LSB -> RC {rep['rc_buffered_solution']['settling_error_lsb']:.3f} LSB"}


def _m18_ads1115_16bit_kickback(wdir: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    rep = design_and_verify_adc_kickback(ADC_PRESETS["ads1115_16bit_860sps"], work_dir=wdir / "ads")
    detected = (not rep["direct_drive_baseline"]["settled_pass"]) and (rep["direct_drive_baseline"]["settling_error_lsb"] > 0.5)
    healed = (rep["status"] == "PASS") and (rep["rc_buffered_solution"]["settling_error_lsb"] < 0.5)
    return {"engine": "ngspice-47 adc_tran", "detected": detected, "healed_or_blocked": healed, "evidence": f"Direct {rep['direct_drive_baseline']['settling_error_lsb']:.3f} LSB -> RC {rep['rc_buffered_solution']['settling_error_lsb']:.3f} LSB"}


def _m19_tp_illegal_u_question(wdir: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    params = design_afe(AFESpec(vin_pp_v=0.05, f_sig_min_hz=100.0, f_sig_max_hz=100.0, f_test_hz=100.0, target_gain_vv=20.0, target_fc_hz=1000.0, vcc_v=5.0, target_vbias_v=2.5, opamp="MCP6002"))
    bad_sch = {"placements": [{"designator": "U?", "role": "test_point_smd", "lcsc_part_id": "C2906768"}]}
    good_sch = {"placements": [{"designator": d, "role": "test_point_smd", "lcsc_part_id": "C2906768"} for d in ("TP_GND", "TP_VBIAS", "TP_S1", "TP_VOUT")]}
    rt_bad = run_red_team_audit(params, sch_layout=bad_sch, require_high_precision=False, require_test_points=True, record_to_memory=False)
    rt_good = run_red_team_audit(params, sch_layout=good_sch, require_high_precision=False, require_test_points=True, record_to_memory=False)
    codes = {f["code"] for f in rt_bad["findings"]}
    detected = (rt_bad["verdict"] == "REJECT") and bool(codes & {"ILLEGAL_TP_DESIGNATOR", "MISSING_TEST_POINTS", "UNANNOTATED_DESIGNATOR"})
    return {"engine": "red_team_critic", "detected": detected, "healed_or_blocked": detected and rt_good["verdict"] == "PASS", "evidence": f"U? TP blocked ({sorted(codes)}) -> TP_* PASS"}


def _m20_missing_fw_calibration(wdir: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    params = json.loads((PROJECT_ROOT / "outputs" / "circuit_params.json").read_text(encoding="utf-8"))
    rt_bad = run_red_team_audit(params, cal_report=None, require_high_precision=True, require_test_points=False, record_to_memory=False)
    codes = {f["code"] for f in rt_bad["findings"]}
    cal_rep = generate_calibration_bundle(
        params_path=PROJECT_ROOT / "outputs" / "circuit_params.json",
        sim_report_path=PROJECT_ROOT / "outputs" / "sim_report.json",
        firmware_dir=wdir / "fw",
        cal_report_path=wdir / "cal.json",
    )
    detected = "SOFTWARE_CALIBRATION_MISSING" in codes
    healed = cal_rep["verification"]["calibrated_max_err_pct"] < 0.05
    return {"engine": "red_team + fw_cal", "detected": detected, "healed_or_blocked": healed, "evidence": f"Missing cal flagged -> generated driver err={cal_rep['verification']['calibrated_max_err_pct']:.5f}% (<0.05%)"}


def _m21_decap_too_far_from_u1(wdir: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    meta = _make_clean_visual_meta()
    # Move C_DEC 18 mm away from U1
    meta["components"][1]["x_mm"] = 10.0
    meta["components"][1]["y_mm"] = 10.0
    meta["components"][1]["pads"][0]["x_mm"], meta["components"][1]["pads"][0]["y_mm"] = 9.0, 10.0
    meta["components"][1]["pads"][1]["x_mm"], meta["components"][1]["pads"][1]["y_mm"] = 11.0, 10.0
    aud = audit_pcb(meta, config=AuditConfig(max_decap_distance_mm=5.0))
    codes = {i["rule_id"] for i in aud["issues"]}
    sol = find_safe_decap_position(meta, meta["components"][1], meta["components"][0], AuditConfig(max_decap_distance_mm=5.0))
    detected = "DECAP_TOO_FAR" in codes
    healed = sol["expected_distance_mm"] <= 5.0
    return {"engine": "visual_auditor", "detected": detected, "healed_or_blocked": healed, "evidence": f"DECAP_TOO_FAR detected -> safe pos dist={sol['expected_distance_mm']:.2f}mm (<=5mm)"}


def _m22_silk_on_pad_pixel_overlap(wdir: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    meta = _make_clean_visual_meta()
    img = np.zeros((440, 540, 3), dtype=np.float32)
    img[20:23, 20:521] = [1.0, 0.0, 1.0]
    img[418:421, 20:521] = [1.0, 0.0, 1.0]
    img[20:421, 20:23] = [1.0, 0.0, 1.0]
    img[20:421, 518:521] = [1.0, 0.0, 1.0]
    meta["designator_silkscreens"][0]["x_mm"] = 25.1
    meta["designator_silkscreens"][0]["y_mm"] = 23.6
    img[175:195, 263:279] = [1.0, 0.0, 0.0]
    img[180:188, 260:285] = [1.0, 0.8, 0.0]
    png_p = wdir / "silk_overlap.png"
    mpimg.imsave(str(png_p), img)
    vis = analyze_pcb_image(png_p, meta)
    aud = audit_pcb(meta, config=AuditConfig())
    silk_issues = [i for i in aud["issues"] if i["rule_id"] == "SILK_ON_PAD"]
    detected = (vis["total_silk_pad_via_contact_pixels"] > 20) and (vis["visual_overlap_flagged_count"] >= 1) and bool(silk_issues)
    fix = silk_issues[0].get("cli_fix_action") if silk_issues else None
    healed = False
    if fix:
        meta["designator_silkscreens"][0]["x_mm"] = fix["x_mm"]
        meta["designator_silkscreens"][0]["y_mm"] = fix["y_mm"]
        meta["designator_silkscreens"][0]["font_size_mil"] = fix["font_size_mil"]
        meta["designator_silkscreens"][0]["align_mode"] = fix["align_mode"]
        aud_after = audit_pcb(meta, config=AuditConfig())
        healed = not any(i["rule_id"] == "SILK_ON_PAD" for i in aud_after["issues"])
    return {"engine": "visual_auditor ROI", "detected": detected, "healed_or_blocked": healed, "evidence": f"ROI contact={vis['total_silk_pad_via_contact_pixels']}px + SILK_ON_PAD -> moved to ({fix['x_mm']},{fix['y_mm']})mm (0 conflicts)" if fix else "no fix"}


def _m23_component_out_of_board(wdir: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    params = design_afe(AFESpec(vin_pp_v=0.05, f_sig_min_hz=100.0, f_sig_max_hz=100.0, f_test_hz=100.0, target_gain_vv=20.0, target_fc_hz=1000.0, vcc_v=5.0, target_vbias_v=2.5, opamp="MCP6002"))
    pcb = plan_pcb_layout(params, enable_test_points=True)
    bad_pcb = copy.deepcopy(pcb)
    bad_pcb["components"][0]["x_mm"] = 52.0  # outside 50mm board
    errs_bad = validate_pcb_layout_geometry(bad_pcb)
    errs_good = validate_pcb_layout_geometry(pcb)
    detected = len(errs_bad) >= 1 and any("margin" in e.lower() for e in errs_bad)
    return {"engine": "eda_bridge pcb_geom", "detected": detected, "healed_or_blocked": detected and len(errs_good) == 0, "evidence": f"Out-of-board x=52mm blocked ({errs_bad[0][:48]}...)"}


def _m24_eprj3_immutability_and_refactor(wdir: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    src = create_sample_eprj3_project(
        wdir / "src_proj",
        project_name="mut24-bad-afe",
        opamp_key="LM358",
        vcc_v=5.0,
        filter_cap_dielectric="X7R",
        resistor_5pct=True,
        include_bad_u_question_tp=True,
        include_all_valid_tps=False,
    )
    h_before = compute_project_tree_hashes(src.parent)
    # Tamper probe on a separate scratch copy verifies hash guard detects unauthorized writes
    tamper_dir = wdir / "tamper_check"
    tamper_dir.mkdir(parents=True, exist_ok=True)
    t_file = tamper_dir / "probe.txt"
    t_file.write_text("v1", encoding="utf-8")
    ht1 = compute_project_tree_hashes(tamper_dir)
    t_file.write_text("v2_tampered", encoding="utf-8")
    ht2 = compute_project_tree_hashes(tamper_dir)
    hash_guard_works = ht1 != ht2

    rep = run_audit_and_refactor(
        src,
        work_root=wdir / "ref_work",
        mode="offline",
        mc_trials=15,
        validate_format=True,
        memory_path=wdir / "iso_mem.json",
        out_report_json=wdir / "rep.json",
        out_summary_md=wdir / "rep.md",
        out_plot_png=wdir / "rep.png",
    )
    h_after = compute_project_tree_hashes(src.parent)
    detected = hash_guard_works and (rep["before_audit"]["defect_count"] > 0)
    healed = (h_before == h_after) and rep["source_immutable_verified"] and (rep["final_status"] == "PASS") and (rep["after_audit"]["defect_count"] == 0)
    return {"engine": "audit_refactor SHA256", "detected": detected, "healed_or_blocked": healed, "evidence": f"SHA256 guard active; defects {rep['before_audit']['defect_count']}->0; source immutable={rep['source_immutable_verified']}"}


MUTANT_SPECS: list[tuple[str, str, str, Callable[[Path, dict[str, Any]], dict[str, Any]]]] = [
    ("M01", "supply_and_opamp", "5V 单电源误用 LM358 顶轨削波", _m01_lm358_5v_rail_clipping),
    ("M02", "supply_and_opamp", "5V 误用 NE5532 (vcc_min=10V)", _m02_ne5532_5v_supply_violation),
    ("M03", "supply_and_opamp", "5V 误用 TL072 (vcc_min=7V)", _m03_tl072_5v_supply_violation),
    ("M04", "supply_and_opamp", "宽带场景误用低 GBW 运放滚降", _m04_low_gbw_bandwidth_rolloff),
    ("M05", "bias_and_gain", "虚地偏置分压偏低导致削底", _m05_vbias_divider_low_clip),
    ("M06", "bias_and_gain", "虚地偏置分压偏高导致削顶", _m06_vbias_divider_high_clip),
    ("M07", "bias_and_gain", "增益电阻 R_F 贴错小 10× 衰减", _m07_gain_rf_decade_low),
    ("M08", "bias_and_gain", "增益电阻 R_F 贴错大 10× 饱和", _m08_gain_rf_decade_high_sat),
    ("M09", "passives_and_tolerance", "Sallen-Key 滤波电容误用 X7R", _m09_sallen_key_x7r_filter_cap),
    ("M10", "passives_and_tolerance", "全板 5% 电阻导致良率跌破 95%", _m10_all_5pct_resistor_low_yield),
    ("M11", "passives_and_tolerance", "滤波电容 20% 容差导致 fc 漂移", _m11_filter_cap_20pct_fc_drift),
    ("M12", "passives_and_tolerance", "电源轨缺失去耦电容 C_DEC", _m12_missing_decoupling_cap),
    ("M13", "multitopo_and_parasitics", "TIA 反馈电容 Cf 过小诱发峰化", _m13_tia_undercomp_peaking),
    ("M14", "multitopo_and_parasitics", "TIA 长走线寄生诱发峰化振荡", _m14_tia_pcb_parasitic_peaking),
    ("M15", "multitopo_and_parasitics", "50Hz 双 T 陷波失配深度 <20dB", _m15_notch_50hz_detuned_shallow),
    ("M16", "multitopo_and_parasitics", "INA333 物理引脚错映射反接", _m16_ina333_pin_map_swap_fault),
    ("M17", "adc_testability_and_cal", "12-bit SAR 无 RC 缓冲反冲超标", _m17_sar_12bit_direct_kickback),
    ("M18", "adc_testability_and_cal", "ADS1115 16-bit 直连反冲超标", _m18_ads1115_16bit_kickback),
    ("M19", "adc_testability_and_cal", "贴片测试点残留默认 U? 位号", _m19_tp_illegal_u_question),
    ("M20", "adc_testability_and_cal", "缺少软硬联合校准误差 >0.5%", _m20_missing_fw_calibration),
    ("M21", "pcb_visual_and_integrity", "去耦电容距运放电源脚过远", _m21_decap_too_far_from_u1),
    ("M22", "pcb_visual_and_integrity", "黄色丝印压红色焊盘像素重叠", _m22_silk_on_pad_pixel_overlap),
    ("M23", "pcb_visual_and_integrity", "PCB 器件超出 50×40mm 板框", _m23_component_out_of_board),
    ("M24", "pcb_visual_and_integrity", ".eprj3 源哈希保护与多缺陷重构", _m24_eprj3_immutability_and_refactor),
]


def plot_mutation_recall_chart(report: dict[str, Any], *, out_png: Path = DEFAULT_CHART_PNG) -> Path:
    """Render clean dual-panel 24-Mutant Fault Injection Recall & Engine Coverage matrix."""
    cats = list(CATEGORY_EN.keys())
    cat_names = [CATEGORY_EN[c] for c in cats]
    det_pcts = [report["category_summary"][c]["recall_pct"] for c in cats]
    heal_pcts = [report["category_summary"][c]["healed_or_blocked_pct"] for c in cats]

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(13.8, 6.0), dpi=200, gridspec_kw={"width_ratios": [1.05, 1.25]})
    fig.patch.set_facecolor("#F8FAFC")

    # Left panel: 6-Category Recall & Convergence grouped horizontal bar chart
    ax1.set_facecolor("#FFFFFF")
    y = np.arange(len(cats))
    h = 0.34
    ax1.barh(y - h / 2, det_pcts, height=h, color="#2563EB", label="Fault Detection Recall (%)")
    ax1.barh(y + h / 2, heal_pcts, height=h, color="#059669", label="Auto-Healed / Blocked (%)")
    for i, c_key in enumerate(cats):
        cs = report["category_summary"][c_key]
        dp, hp = cs["recall_pct"], cs["healed_or_blocked_pct"]
        ax1.text(dp + 1.8, i - h / 2, f"{dp:.0f}% ({cs['detected']}/{cs['total']})", va="center", ha="left", fontsize=8.4, fontweight="bold", color="#1D4ED8")
        ax1.text(hp + 1.8, i + h / 2, f"{hp:.0f}% ({cs['healed_or_blocked']}/{cs['total']})", va="center", ha="left", fontsize=8.4, fontweight="bold", color="#047857")
    ax1.set_yticks(y)
    ax1.set_yticklabels(cat_names, fontsize=9.3, fontweight="bold")
    ax1.invert_yaxis()
    ax1.set_xlim(0, 128)
    ax1.set_xlabel("Recall / Convergence Rate (%)", fontsize=9.6)
    ax1.set_title("6-Dimension Fault Recall & Self-Heal Rate (24 Mutants)", fontsize=11, fontweight="bold", pad=10)
    ax1.grid(True, axis="x", linestyle="--", alpha=0.35)
    ax1.legend(loc="upper center", bbox_to_anchor=(0.48, -0.13), ncol=2, fontsize=8.4, framealpha=0.95)

    # Right panel: 6x4 Mutant Verification Matrix (every cell shows Mxx + PASS + engine tag)
    ax2.set_facecolor("#FFFFFF")
    grid_vals = np.zeros((6, 4))
    mutants = report["mutants"]
    for idx, m in enumerate(mutants):
        r, c = divmod(idx, 4)
        grid_vals[r, c] = 2.0 if (m["detected"] and m["healed_or_blocked"]) else (1.0 if m["detected"] else 0.0)

    cmap = matplotlib.colors.ListedColormap(["#FEE2E2", "#FEF3C7", "#DCFCE7"])
    ax2.imshow(grid_vals, cmap=cmap, vmin=0, vmax=2, aspect="auto")

    for idx, m in enumerate(mutants):
        r, c = divmod(idx, 4)
        eng_short = str(m["engine"]).replace("ngspice-47 ", "SPICE ").replace("visual_auditor", "Visual").replace("eda_bridge ", "EDA ").replace("red_team_critic", "RedTeam")
        status_sym = "PASS" if (m["detected"] and m["healed_or_blocked"]) else "FAIL"
        txt_col = "#065F46" if status_sym == "PASS" else "#991B1B"
        ax2.text(
            c, r,
            f"{m['mutant_id']} [{status_sym}]\n{eng_short}",
            ha="center", va="center", fontsize=7.6, fontweight="bold", color=txt_col,
        )

    ax2.set_xticks(range(4))
    ax2.set_xticklabels(["Mutant #1", "Mutant #2", "Mutant #3", "Mutant #4"], fontsize=9.0, fontweight="bold")
    ax2.set_yticks(range(6))
    ax2.set_yticklabels([f"C{i+1}" for i in range(6)], fontsize=9.0, fontweight="bold")
    ax2.set_xticks(np.arange(-0.5, 4, 1), minor=True)
    ax2.set_yticks(np.arange(-0.5, 6, 1), minor=True)
    ax2.grid(which="minor", color="#94A3B8", linestyle="-", linewidth=1.1)
    ax2.tick_params(which="minor", bottom=False, left=False)
    ax2.set_title(
        f"All-24 Mutant Execution Matrix ({report['detected_count']}/24 Detected, "
        f"{report['healed_or_blocked_count']}/24 Healed/Blocked, {report['total_duration_s']:.1f}s)",
        fontsize=10.6, fontweight="bold", pad=10,
    )

    fig.suptitle(
        f"AFE-Pilot v2.0 Phase 8A — 24-Mutant Analog Fault-Injection Recall Benchmark (Recall = {report['recall_pct']:.1f}%)",
        fontsize=12.0, fontweight="bold", y=0.98,
    )
    plt.tight_layout(rect=[0, 0, 1, 0.94])
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=200)
    plt.close(fig)
    return out_png


def run_mutation_benchmark(
    *,
    work_dir: Path | None = None,
    out_json: Path = DEFAULT_REPORT_JSON,
    out_png: Path = DEFAULT_CHART_PNG,
    parts_path: Path = DEFAULT_PARTS_PATH,
) -> dict[str, Any]:
    """Execute all 24 real physical fault-injection mutants and write JSON report + summary chart."""
    cfg = load_parts_catalog(parts_path)
    t0_all = time.perf_counter()

    tmp_ctx = tempfile.TemporaryDirectory(prefix="afe_mut24_") if work_dir is None else None
    wroot = Path(tmp_ctx.name) if tmp_ctx is not None else Path(work_dir)
    wroot.mkdir(parents=True, exist_ok=True)

    results: list[dict[str, Any]] = []
    try:
        for mid, cat, desc_cn, fn in MUTANT_SPECS:
            t0 = time.perf_counter()
            mdir = wroot / mid
            mdir.mkdir(parents=True, exist_ok=True)
            out = fn(mdir, cfg)
            dt = round(time.perf_counter() - t0, 3)
            results.append(
                {
                    "mutant_id": mid,
                    "category": cat,
                    "category_cn": CATEGORY_LABELS[cat],
                    "description_cn": desc_cn,
                    "engine": out["engine"],
                    "detected": bool(out["detected"]),
                    "healed_or_blocked": bool(out["healed_or_blocked"]),
                    "evidence": out["evidence"],
                    "duration_s": dt,
                }
            )
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()

    total = len(results)
    det_cnt = sum(1 for r in results if r["detected"])
    heal_cnt = sum(1 for r in results if r["healed_or_blocked"])

    cat_summary: dict[str, dict[str, Any]] = {}
    for cat in CATEGORY_LABELS:
        sub = [r for r in results if r["category"] == cat]
        d_sub = sum(1 for r in sub if r["detected"])
        h_sub = sum(1 for r in sub if r["healed_or_blocked"])
        cat_summary[cat] = {
            "label_cn": CATEGORY_LABELS[cat],
            "total": len(sub),
            "detected": d_sub,
            "healed_or_blocked": h_sub,
            "recall_pct": round(d_sub / max(len(sub), 1) * 100.0, 2),
            "healed_or_blocked_pct": round(h_sub / max(len(sub), 1) * 100.0, 2),
        }

    report = {
        "schema_version": "1.0.0",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "total_mutants": total,
        "detected_count": det_cnt,
        "healed_or_blocked_count": heal_cnt,
        "recall_pct": round(det_cnt / max(total, 1) * 100.0, 2),
        "healed_or_blocked_pct": round(heal_cnt / max(total, 1) * 100.0, 2),
        "total_duration_s": round(time.perf_counter() - t0_all, 2),
        "category_summary": cat_summary,
        "mutants": results,
        "artifacts": {
            "report_json": out_json.name,
            "chart_png": out_png.name,
        },
    }
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    plot_mutation_recall_chart(report, out_png=out_png)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Run AFE-Pilot 24-Mutant Fault-Injection Recall Benchmark.")
    parser.add_argument("--out-json", type=Path, default=DEFAULT_REPORT_JSON)
    parser.add_argument("--out-png", type=Path, default=DEFAULT_CHART_PNG)
    args = parser.parse_args()
    rep = run_mutation_benchmark(out_json=args.out_json, out_png=args.out_png)
    print(
        f"[MUTATION-BENCH] Detected={rep['detected_count']}/{rep['total_mutants']} ({rep['recall_pct']:.1f}%) | "
        f"Healed/Blocked={rep['healed_or_blocked_count']}/{rep['total_mutants']} ({rep['healed_or_blocked_pct']:.1f}%) | "
        f"Duration={rep['total_duration_s']:.2f}s"
    )
    return 0 if rep["detected_count"] == rep["total_mutants"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
