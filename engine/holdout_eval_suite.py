"""Independent Out-of-Distribution Holdout Fault & Healthy Evaluation Suite (Phase 11D / S3).

Uses an independent holdout seed (`HOLDOUT_SEED = 20261214`) and new fault/healthy combinations
never used during Phase 1-11C development to measure BOTH:
  - True Positive Rate / Recall on 16 unseen fault scenarios (`DEFECTIVE`)
  - False Positive Rate (FPR) & Specificity on 12 diverse legitimate healthy scenarios (`HEALTHY`)

Outputs:
  - `outputs/s3_holdout_eval_report.json` (with confusion matrix, Recall, Precision, FPR, F1,
    and 95% Wilson score confidence intervals; strictly repo-relative paths, 0 hardcoded scores).
"""

from __future__ import annotations

import argparse
import copy
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import random
import tempfile
import time
from typing import Any, Callable

from engine.adc_driver_loop import ADC_PRESETS, _run_kickback_tran, design_and_verify_adc_kickback
from engine.calc_afe import AFESpec, DEFAULT_PARTS_PATH, PROJECT_ROOT, design_afe, load_parts_catalog
from engine.eda_bridge import plan_zoned_layout
from engine.native_closed_loop import create_wired_s1_eprj3_project
from engine.netlist_gen import DEFAULT_MODELS_PATH, generate_netlist_text
from engine.netlist_translator import (
    _build_net_to_pins,
    extract_native_netlist_esch2,
    run_native_spice_simulation,
    translate_native_netlist_to_spice,
)
from engine.project_auditor import audit_project
from engine.red_team_critic import run_red_team_audit
from engine.run_sim import run_spice_simulation
from engine.stability_analyzer import evaluate_capacitive_stability
from engine.verify_sim import verify_simulation
from engine.visual_auditor import AuditConfig, audit_pcb
from engine.wild_eprj3_bench import build_wild_eprj3_archive

HOLDOUT_SEED = 20261214
DEFAULT_HOLDOUT_REPORT_JSON = PROJECT_ROOT / "outputs" / "s3_holdout_eval_report.json"


def _wilson_ci_95(successes: int, total: int) -> tuple[float, float]:
    """Compute exact 95% Wilson score confidence interval (returned in percent [0, 100])."""
    if total <= 0:
        return (0.0, 0.0)
    z = 1.959963984540054
    p = successes / total
    denom = 1.0 + (z * z) / total
    center = (p + (z * z) / (2.0 * total)) / denom
    half = (z / denom) * math.sqrt((p * (1.0 - p)) / total + (z * z) / (4.0 * total * total))
    lo = max(0.0, (center - half) * 100.0)
    hi = min(100.0, (center + half) * 100.0)
    return (round(lo, 2), round(hi, 2))


def _patch_esch2_text(proj_dir: Path, old_text: str, new_text: str) -> int:
    """Replace an exact token across all `.esch2` sheets inside an isolated project directory."""
    replaced = 0
    for esch in sorted((proj_dir / "sch").rglob("*.esch2")):
        txt = esch.read_text(encoding="utf-8")
        if old_text in txt:
            esch.write_text(txt.replace(old_text, new_text), encoding="utf-8", newline="\n")
            replaced += 1
    return replaced


def _build_holdout_multipage_zip(
    out_zip: Path,
    *,
    project_name: str,
    opamp_title: str,
    opamp_lcsc: str,
    filter_val_1: str,
    filter_val_2: str,
    filter_tc: str,
    include_analog_decap: bool = True,
    tp_bad_ref: bool = False,
    dual_supply: bool = False,
) -> Path:
    """Build a fresh 2-page mixed-signal `.eprj3` ZIP archive for holdout testing."""
    devices_p1 = [
        {"key": "mcu", "title": "STM32G030K6T6", "lcsc": "C529332", "footprint": "LQFP-32", "tc": ""},
        {"key": "usb", "title": "TYPE-C-16P", "lcsc": "C2765186", "footprint": "USB-C-16P", "tc": ""},
        {"key": "ldo", "title": "AMS1117-3.3", "lcsc": "C6186", "footprint": "SOT-223", "tc": ""},
    ]
    comps_p1 = [
        {"designator": "U_MCU", "dev_key": "mcu", "part_id": "STM32G030K6T6.1", "name": "STM32G030K6T6", "value": "STM32G030K6T6", "lcsc": "C529332", "x": 180.0, "y": 420.0},
        {"designator": "J_USB", "dev_key": "usb", "part_id": "TYPE-C-16P.1", "name": "TYPE-C-16P", "value": "USB-C", "lcsc": "C2765186", "x": 80.0, "y": 420.0},
        {"designator": "U_LDO", "dev_key": "ldo", "part_id": "AMS1117-3.3.1", "name": "AMS1117-3.3", "value": "AMS1117-3.3", "lcsc": "C6186", "x": 180.0, "y": 280.0},
    ]
    pflags_p1 = [
        {"net": "+3V3", "kind": "power", "x": 100.0, "y": 720.0},
        {"net": "DGND", "kind": "ground", "x": 160.0, "y": 720.0},
    ]

    devices_p2 = [
        {"key": "op", "title": opamp_title, "lcsc": opamp_lcsc, "footprint": "SOIC-8", "tc": ""},
        {"key": "res", "title": "0805W8F1002T5E", "lcsc": "C17414", "footprint": "R0805", "tc": ""},
        {"key": "cap_filt", "title": f"CAP-0805-{filter_tc}", "lcsc": "C49326666" if filter_tc == "C0G" else "C49678", "footprint": "C0805", "tc": filter_tc},
        {"key": "cap_x7r", "title": "CL21B104KBCNNNC", "lcsc": "C49678", "footprint": "C0805", "tc": "X7R"},
        {"key": "tp", "title": "5015", "lcsc": "C2906768", "footprint": "TP_SMD_5015", "tc": ""},
    ]
    comps_p2: list[dict[str, Any]] = [
        {"designator": "U1", "dev_key": "op", "part_id": f"{opamp_title}.1", "name": opamp_title, "value": opamp_title, "lcsc": opamp_lcsc, "x": 300.0, "y": 440.0},
        {"designator": "R_BIAS1", "dev_key": "res", "part_id": "R0805.1", "name": "10k 1%", "value": "10k 1%", "lcsc": "C17414", "x": 140.0, "y": 480.0},
        {"designator": "R_BIAS2", "dev_key": "res", "part_id": "R0805.1", "name": "10k 1%", "value": "10k 1%", "lcsc": "C17414", "x": 140.0, "y": 380.0},
        {"designator": "C_BIAS", "dev_key": "cap_x7r", "part_id": "C0805.1", "name": "10u X7R", "value": "10u X7R", "lcsc": "C49678", "x": 200.0, "y": 380.0},
        {"designator": "R_IN_BIAS", "dev_key": "res", "part_id": "R0805.1", "name": "100k 1%", "value": "100k 1%", "lcsc": "C17414", "x": 200.0, "y": 480.0},
        {"designator": "C_IN", "dev_key": "cap_x7r", "part_id": "C0805.1", "name": "470n X7R", "value": "470n X7R", "lcsc": "C49678", "x": 100.0, "y": 540.0},
        {"designator": "R_F", "dev_key": "res", "part_id": "R0805.1", "name": "330k 1%", "value": "330k 1%", "lcsc": "C17414", "x": 360.0, "y": 540.0},
        {"designator": "R_G", "dev_key": "res", "part_id": "R0805.1", "name": "6k8 1%", "value": "6k8 1%", "lcsc": "C17414", "x": 360.0, "y": 360.0},
        {"designator": "C_G", "dev_key": "cap_x7r", "part_id": "C0805.1", "name": "4u7 X7R", "value": "4u7 X7R", "lcsc": "C49678", "x": 420.0, "y": 360.0},
        {"designator": "R_SK1", "dev_key": "res", "part_id": "R0805.1", "name": "30k 1%", "value": "30k 1%", "lcsc": "C17414", "x": 480.0, "y": 480.0},
        {"designator": "R_SK2", "dev_key": "res", "part_id": "R0805.1", "name": "18k 1%", "value": "18k 1%", "lcsc": "C17414", "x": 540.0, "y": 480.0},
        {"designator": "C_SK1", "dev_key": "cap_filt", "part_id": "C0805.1", "name": f"{filter_val_1} {filter_tc}", "value": f"{filter_val_1} {filter_tc}", "lcsc": "C49326666" if filter_tc == "C0G" else "C49678", "tc": filter_tc, "x": 480.0, "y": 560.0},
        {"designator": "C_SK2", "dev_key": "cap_filt", "part_id": "C0805.1", "name": f"{filter_val_2} {filter_tc}", "value": f"{filter_val_2} {filter_tc}", "lcsc": "C49326666" if filter_tc == "C0G" else "C49678", "tc": filter_tc, "x": 540.0, "y": 380.0},
        {"designator": "R_LOAD", "dev_key": "res", "part_id": "R0805.1", "name": "100k 1%", "value": "100k 1%", "lcsc": "C17414", "x": 620.0, "y": 480.0},
        {"designator": "TP_VBIAS", "dev_key": "tp", "part_id": "5015.1", "name": "5015", "value": "5015", "lcsc": "C2906768", "x": 140.0, "y": 640.0},
        {"designator": "TP_S1", "dev_key": "tp", "part_id": "5015.1", "name": "5015", "value": "5015", "lcsc": "C2906768", "x": 260.0, "y": 640.0},
        {"designator": "U?" if tp_bad_ref else "TP_VOUT", "dev_key": "tp", "part_id": "5015.1", "name": "5015", "value": "5015", "lcsc": "C2906768", "x": 380.0, "y": 640.0},
        {"designator": "TP_GND", "dev_key": "tp", "part_id": "5015.1", "name": "5015", "value": "5015", "lcsc": "C2906768", "x": 500.0, "y": 640.0},
    ]
    if include_analog_decap:
        comps_p2.append(
            {"designator": "C_DEC", "dev_key": "cap_x7r", "part_id": "C0805.1", "name": "100n X7R", "value": "100n X7R", "lcsc": "C49678", "x": 300.0, "y": 540.0}
        )
    pflags_p2 = [
        {"net": "+5V", "kind": "power", "x": 100.0, "y": 720.0},
        {"net": "AGND", "kind": "ground", "x": 160.0, "y": 720.0},
    ]
    if dual_supply:
        pflags_p2.append({"net": "VEE", "kind": "power", "x": 220.0, "y": 720.0})

    return build_wild_eprj3_archive(
        out_zip,
        project_name=project_name,
        pages=[
            {"page_name": "Page1_Digital", "devices": devices_p1, "components": comps_p1, "power_flags": pflags_p1},
            {"page_name": "Page2_Analog", "devices": devices_p2, "components": comps_p2, "power_flags": pflags_p2},
        ],
    )


def _make_pcb_meta(decap_x_mm: float, decap_y_mm: float) -> dict[str, Any]:
    return {
        "board": {"width_mm": 50.0, "height_mm": 40.0, "layers": 2, "bottom_gnd_pour": True},
        "drc_summary": {"state": "passed", "total_count": 0, "failed_items": 0, "unrouted_ratlines": 0},
        "components": [
            {
                "primitive_id": "u1_id",
                "designator": "U1",
                "value": "MCP6002",
                "footprint": "SOIC-8_L4.9-W3.9-P1.27-LS6.0-BL",
                "x_mm": 26.0,
                "y_mm": 20.0,
                "rotation": 0,
                "pads": [
                    {"pad_number": "8", "net": "VCC", "layer": 1, "x_mm": 24.095, "y_mm": 22.6},
                    {"pad_number": "4", "net": "GND", "layer": 1, "x_mm": 27.905, "y_mm": 17.4},
                ],
            },
            {
                "primitive_id": "cdec_id",
                "designator": "C_DEC",
                "value": "100nF",
                "footprint": "C0805",
                "x_mm": decap_x_mm,
                "y_mm": decap_y_mm,
                "rotation": 0,
                "pads": [
                    {"pad_number": "1", "net": "GND", "layer": 1, "x_mm": decap_x_mm - 1.0, "y_mm": decap_y_mm},
                    {"pad_number": "2", "net": "VCC", "layer": 1, "x_mm": decap_x_mm + 1.0, "y_mm": decap_y_mm},
                ],
            },
        ],
        "designator_silkscreens": [
            {"primitive_id": "s_u1", "parent_primitive_id": "u1_id", "designator": "U1", "text": "U1", "x_mm": 21.0, "y_mm": 20.0, "font_size_mil": 40, "line_width_mil": 5, "align_mode": 5, "rotation": 0},
            {"primitive_id": "s_cd", "parent_primitive_id": "cdec_id", "designator": "C_DEC", "text": "C_DEC", "x_mm": decap_x_mm, "y_mm": decap_y_mm + 2.4, "font_size_mil": 40, "line_width_mil": 5, "align_mode": 5, "rotation": 0},
        ],
        "silkscreen_texts": [],
    }


def _run_standard_afe_sim_and_redteam(
    spec: AFESpec,
    wdir: Path,
    catalog: dict[str, Any],
    *,
    mutate_params_fn: Callable[[dict[str, Any]], None] | None = None,
    require_high_precision: bool = False,
) -> tuple[bool, list[str], str]:
    params = design_afe(spec, parts_path=DEFAULT_PARTS_PATH)
    if mutate_params_fn is not None:
        mutate_params_fn(params)
    cir_p = wdir / "holdout_afe.cir"
    cir_p.write_text(generate_netlist_text(params, models_lib_path=DEFAULT_MODELS_PATH, include_noise=False), encoding="utf-8")
    f_test = float(spec.f_test_hz or 100.0)
    try:
        sim_out = run_spice_simulation(cir_p, f_ref_hz=f_test, f_test_hz=f_test)
        sim_rep = verify_simulation(params, sim_out)
    except RuntimeError as exc:
        sim_rep = {"status": "FAIL", "failure_codes": ["SPICE_MEAS_OR_CONVERGENCE_FAIL"], "metrics": {}, "error": str(exc)[:180]}
    sch_tp = plan_zoned_layout(params, catalog, enable_test_points=True)
    rt = run_red_team_audit(
        params,
        sim_report=sim_rep,
        cal_report={"status": "PASS"} if require_high_precision else None,
        sch_layout=sch_tp,
        require_high_precision=require_high_precision,
        require_test_points=True,
        record_to_memory=False,
    )
    codes = list(sim_rep.get("failure_codes") or []) + [f["code"] for f in rt.get("findings") or []]
    flagged = (sim_rep.get("status") != "PASS") or (rt.get("verdict") != "PASS")
    ev = (
        f"sim={sim_rep.get('status')} (gain={sim_rep['metrics'].get('gain_out_pb_vv')}, "
        f"fc={sim_rep['metrics'].get('fc_3db_hz')}, thd={sim_rep['metrics'].get('thd_pct')}%), "
        f"rt={rt.get('verdict')}({rt.get('score_100')})"
    )
    return flagged, codes, ev


# ============================================================================
# 16 Holdout Fault Cases (Ground Truth: expected_defective = True)
# ============================================================================

def _hf01_native_swapped_in_pins(wdir: Path, cat: dict[str, Any]) -> dict[str, Any]:
    eprj3 = create_wired_s1_eprj3_project(
        wdir, project_name="hf01_swap", opamp_key="MCP6002", filter_cap_dielectric="C0G", swap_u1_ch_a_inputs=True
    )
    nl = extract_native_netlist_esch2(eprj3.parent, catalog=cat)
    tr = translate_native_netlist_to_spice(nl, catalog=cat)
    sim = run_native_spice_simulation(tr, wdir / "sim")
    flagged = sim["status"] != "PASS"
    return {"engine": "netlist_translator + ngspice-47", "flagged_defective": flagged, "codes": sim.get("failure_codes") or [], "evidence": f"status={sim['status']} codes={sim.get('failure_codes')}"}


def _hf02_native_open_rf_multipage(wdir: Path, cat: dict[str, Any]) -> dict[str, Any]:
    eprj3 = create_wired_s1_eprj3_project(
        wdir, project_name="hf02_open_rf", opamp_key="MCP6002", filter_cap_dielectric="C0G", disconnect_rf_wire=True, multipage_digital_page=True
    )
    nl = extract_native_netlist_esch2(eprj3.parent, catalog=cat)
    tr = translate_native_netlist_to_spice(nl, catalog=cat)
    sim = run_native_spice_simulation(tr, wdir / "sim")
    flagged = sim["status"] != "PASS"
    return {"engine": "netlist_translator + ngspice-47", "flagged_defective": flagged, "codes": sim.get("failure_codes") or [], "evidence": f"status={sim['status']} stubs={len(tr.get('stubbed_components', []))} codes={sim.get('failure_codes')}"}


def _hf03_native_open_vbias_lower_arm(wdir: Path, cat: dict[str, Any]) -> dict[str, Any]:
    eprj3 = create_wired_s1_eprj3_project(wdir, project_name="hf03_vbias_open", opamp_key="MCP6002", filter_cap_dielectric="C0G")
    nl = extract_native_netlist_esch2(eprj3.parent, catalog=cat)
    for des, pm in nl["pin_to_net"].items():
        if des.upper() == "R_BIAS2":
            for pk, nv in list(pm.items()):
                if nv.upper() in ("GND", "AGND", "0"):
                    pm[pk] = "GND_OPEN_TYPO"
    nl["net_to_pins"] = _build_net_to_pins(nl["pin_to_net"])
    tr = translate_native_netlist_to_spice(nl, catalog=cat)
    sim = run_native_spice_simulation(tr, wdir / "sim")
    flagged = sim["status"] != "PASS"
    return {"engine": "netlist_translator + ngspice-47", "flagged_defective": flagged, "codes": sim.get("failure_codes") or [], "evidence": f"status={sim['status']} vout_dc={sim.get('metrics', {}).get('v_out_dc_v')} codes={sim.get('failure_codes')}"}


def _hf04_native_interstage_broken_net(wdir: Path, cat: dict[str, Any]) -> dict[str, Any]:
    eprj3 = create_wired_s1_eprj3_project(wdir, project_name="hf04_interstage", opamp_key="MCP6002", filter_cap_dielectric="C0G")
    nl = extract_native_netlist_esch2(eprj3.parent, catalog=cat)
    for des, pm in nl["pin_to_net"].items():
        if des.upper() == "R_SK1":
            for pk, nv in list(pm.items()):
                if nv.upper() == "S1_OUT":
                    pm[pk] = "S1_OUT_TYPO"
    nl["net_to_pins"] = _build_net_to_pins(nl["pin_to_net"])
    tr = translate_native_netlist_to_spice(nl, catalog=cat)
    sim = run_native_spice_simulation(tr, wdir / "sim")
    flagged = sim["status"] != "PASS"
    return {"engine": "netlist_translator + ngspice-47", "flagged_defective": flagged, "codes": sim.get("failure_codes") or [], "evidence": f"status={sim['status']} gain={sim.get('metrics', {}).get('gain_out_pb_vv')} codes={sim.get('failure_codes')}"}


def _hf05_x5r_filter_cap_shorthand_47n(wdir: Path, cat: dict[str, Any]) -> dict[str, Any]:
    zpath = _build_holdout_multipage_zip(
        wdir / "hf05_x5r.eprj3",
        project_name="hf05_x5r",
        opamp_title="MCP6002-I/SN",
        opamp_lcsc="C116706",
        filter_val_1="47n",
        filter_val_2="22n",
        filter_tc="X5R",
        include_analog_decap=True,
    )
    from engine.project_auditor import clone_project_isolated
    isolated_eprj3 = clone_project_isolated(zpath, wdir / "iso")
    rep = audit_project(isolated_eprj3, work_dir=wdir / "audit", mode="offline", mc_trials=10, validate_format=False, check_decoupling=True, require_high_precision=False)
    codes = [d["code"] for d in rep.get("defects") or []]
    flagged = rep.get("overall_status") != "PASS"
    return {"engine": "project_auditor + ngspice-47", "flagged_defective": flagged, "codes": codes, "evidence": f"overall={rep.get('overall_status')} defects={codes}"}


def _hf06_swapped_rf_rg_saturation(wdir: Path, cat: dict[str, Any]) -> dict[str, Any]:
    spec = AFESpec(vin_pp_v=0.05, f_sig_min_hz=20.0, f_sig_max_hz=200.0, f_test_hz=100.0, target_gain_vv=50.0, target_fc_hz=1000.0, vcc_v=5.0, target_vbias_v=2.5, opamp="MCP6002")
    def _mut(p: dict[str, Any]) -> None:
        p["stages"]["stage1_noninv_amp"]["rf_ohm"] = 680_000.0
        p["stages"]["stage1_noninv_amp"]["rg_ohm"] = 1_000.0
    flagged, codes, ev = _run_standard_afe_sim_and_redteam(spec, wdir, cat, mutate_params_fn=_mut)
    return {"engine": "ngspice-47 + verify_sim", "flagged_defective": flagged, "codes": codes, "evidence": ev}


def _hf07_skewed_sk_filter_fc_drift(wdir: Path, cat: dict[str, Any]) -> dict[str, Any]:
    spec = AFESpec(vin_pp_v=0.04, f_sig_min_hz=20.0, f_sig_max_hz=200.0, f_test_hz=100.0, target_gain_vv=25.0, target_fc_hz=1000.0, vcc_v=5.0, target_vbias_v=2.5, opamp="MCP6002")
    def _mut(p: dict[str, Any]) -> None:
        p["stages"]["stage2_sallen_key_lpf"]["r_sk1_ohm"] *= 3.0
        p["stages"]["stage2_sallen_key_lpf"]["r_sk2_ohm"] *= 3.0
    flagged, codes, ev = _run_standard_afe_sim_and_redteam(spec, wdir, cat, mutate_params_fn=_mut)
    return {"engine": "ngspice-47 + verify_sim", "flagged_defective": flagged, "codes": codes, "evidence": ev}


def _hf08_opa2188_on_3v3_undervoltage(wdir: Path, cat: dict[str, Any]) -> dict[str, Any]:
    spec = AFESpec(vin_pp_v=0.04, f_sig_min_hz=20.0, f_sig_max_hz=200.0, f_test_hz=100.0, target_gain_vv=20.0, target_fc_hz=800.0, vcc_v=3.3, target_vbias_v=1.65, opamp="OPA2188")
    params = design_afe(spec, parts_path=DEFAULT_PARTS_PATH)
    rt = run_red_team_audit(params, require_high_precision=False, require_test_points=False, record_to_memory=False)
    codes = [f["code"] for f in rt["findings"]]
    return {"engine": "red_team_critic", "flagged_defective": rt["verdict"] != "PASS", "codes": codes, "evidence": f"verdict={rt['verdict']} codes={codes}"}


def _hf09_tl072_on_5v_undervoltage(wdir: Path, cat: dict[str, Any]) -> dict[str, Any]:
    spec = AFESpec(vin_pp_v=0.04, f_sig_min_hz=20.0, f_sig_max_hz=200.0, f_test_hz=100.0, target_gain_vv=20.0, target_fc_hz=1000.0, vcc_v=5.0, target_vbias_v=2.5, opamp="TL072")
    params = design_afe(spec, parts_path=DEFAULT_PARTS_PATH)
    rt = run_red_team_audit(params, require_high_precision=False, require_test_points=False, record_to_memory=False)
    codes = [f["code"] for f in rt["findings"]]
    return {"engine": "red_team_critic", "flagged_defective": rt["verdict"] != "PASS", "codes": codes, "evidence": f"verdict={rt['verdict']} codes={codes}"}


def _hf10_lm358_on_3v3_clipping(wdir: Path, cat: dict[str, Any]) -> dict[str, Any]:
    spec = AFESpec(vin_pp_v=0.04, f_sig_min_hz=20.0, f_sig_max_hz=200.0, f_test_hz=100.0, target_gain_vv=50.0, target_fc_hz=1000.0, vcc_v=3.3, target_vbias_v=1.65, opamp="LM358")
    flagged, codes, ev = _run_standard_afe_sim_and_redteam(spec, wdir, cat)
    return {"engine": "ngspice-47 + red_team", "flagged_defective": flagged, "codes": codes, "evidence": ev}


def _hf11_multipage_missing_analog_decap(wdir: Path, cat: dict[str, Any]) -> dict[str, Any]:
    zpath = _build_holdout_multipage_zip(
        wdir / "hf11_nodecap.eprj3",
        project_name="hf11_nodecap",
        opamp_title="MCP6002-I/SN",
        opamp_lcsc="C116706",
        filter_val_1="10n",
        filter_val_2="4n7",
        filter_tc="C0G",
        include_analog_decap=False,
    )
    from engine.project_auditor import clone_project_isolated
    isolated_eprj3 = clone_project_isolated(zpath, wdir / "iso")
    rep = audit_project(isolated_eprj3, work_dir=wdir / "audit", mode="offline", mc_trials=10, validate_format=False, check_decoupling=True, require_high_precision=False)
    codes = [d["code"] for d in rep.get("defects") or []]
    return {"engine": "project_auditor", "flagged_defective": rep.get("overall_status") != "PASS", "codes": codes, "evidence": f"overall={rep.get('overall_status')} defects={codes}"}


def _hf12_pcb_decap_distance_9p8mm(wdir: Path, cat: dict[str, Any]) -> dict[str, Any]:
    meta = _make_pcb_meta(decap_x_mm=14.3, decap_y_mm=22.6)
    res = audit_pcb(meta, config=AuditConfig())
    codes = [f["code"] for f in res.get("findings") or []]
    return {"engine": "visual_auditor", "flagged_defective": res.get("status") != "PASS", "codes": codes, "evidence": f"status={res.get('status')} score={res.get('score_100')} codes={codes}"}


def _hf13_unannotated_tp_u_question(wdir: Path, cat: dict[str, Any]) -> dict[str, Any]:
    zpath = _build_holdout_multipage_zip(
        wdir / "hf13_bad_tp.eprj3",
        project_name="hf13_bad_tp",
        opamp_title="MCP6002-I/SN",
        opamp_lcsc="C116706",
        filter_val_1="10n",
        filter_val_2="4n7",
        filter_tc="C0G",
        include_analog_decap=True,
        tp_bad_ref=True,
    )
    from engine.project_auditor import clone_project_isolated
    isolated_eprj3 = clone_project_isolated(zpath, wdir / "iso")
    rep = audit_project(isolated_eprj3, work_dir=wdir / "audit", mode="offline", mc_trials=10, validate_format=False, check_decoupling=True, require_high_precision=False)
    codes = [d["code"] for d in rep.get("defects") or []]
    return {"engine": "project_auditor", "flagged_defective": rep.get("overall_status") != "PASS", "codes": codes, "evidence": f"overall={rep.get('overall_status')} defects={codes}"}


def _hf14_cap_load_instability_mcp6002_8n2(wdir: Path, cat: dict[str, Any]) -> dict[str, Any]:
    res = evaluate_capacitive_stability(opamp="MCP6002", c_load_f=8.2e-9, r_iso_ohm=0.0, vcc_v=5.0, work_dir=wdir)
    flagged = not bool(res["stability_pass"])
    codes = ["CAP_LOAD_LOW_PHASE_MARGIN"] if flagged else []
    return {"engine": "stability_analyzer (ngspice-47)", "flagged_defective": flagged, "codes": codes, "evidence": f"PM={res['phase_margin_deg']}deg overshoot={res['step_overshoot_pct']}%"}


def _hf15_cap_load_instability_opa2333_4n7(wdir: Path, cat: dict[str, Any]) -> dict[str, Any]:
    res = evaluate_capacitive_stability(opamp="OPA2333", c_load_f=4.7e-9, r_iso_ohm=0.0, vcc_v=5.0, work_dir=wdir)
    flagged = not bool(res["stability_pass"])
    codes = ["CAP_LOAD_LOW_PHASE_MARGIN"] if flagged else []
    return {"engine": "stability_analyzer (ngspice-47)", "flagged_defective": flagged, "codes": codes, "evidence": f"PM={res['phase_margin_deg']}deg overshoot={res['step_overshoot_pct']}%"}


def _hf16_ads1115_insufficient_kickback_cap(wdir: Path, cat: dict[str, Any]) -> dict[str, Any]:
    spec = ADC_PRESETS["ads1115_16bit_860sps"]
    subckt = cat["opamps"][spec.opamp]["spice_subckt"]
    sim = _run_kickback_tran(spec, opamp_subckt=subckt, r_kick_ohm=47.0, c_kick_f=1.0e-9, work_dir=wdir, tag="hf16")
    flagged = not bool(sim["settled_pass"])
    codes = ["ADC_KICKBACK_UNSETTLED"] if flagged else []
    return {"engine": "adc_driver_loop (ngspice-47)", "flagged_defective": flagged, "codes": codes, "evidence": f"err={sim['settling_error_lsb']} LSB droop={sim['peak_kickback_droop_mv']} mV"}


# ============================================================================
# 12 Holdout Healthy Cases (Ground Truth: expected_defective = False)
# ============================================================================

def _hh01_native_wired_mcp6002_5v_c0g(wdir: Path, cat: dict[str, Any]) -> dict[str, Any]:
    eprj3 = create_wired_s1_eprj3_project(wdir, project_name="hh01_healthy", opamp_key="MCP6002", filter_cap_dielectric="C0G")
    nl = extract_native_netlist_esch2(eprj3.parent, catalog=cat)
    tr = translate_native_netlist_to_spice(nl, catalog=cat)
    sim = run_native_spice_simulation(tr, wdir / "sim")
    flagged = sim["status"] != "PASS"
    return {"engine": "netlist_translator + ngspice-47", "flagged_defective": flagged, "codes": sim.get("failure_codes") or [], "evidence": f"status={sim['status']} thd={sim.get('metrics', {}).get('thd_pct')}%"}


def _hh02_native_wired_multipage_shorthand_tp5552(wdir: Path, cat: dict[str, Any]) -> dict[str, Any]:
    eprj3 = create_wired_s1_eprj3_project(
        wdir,
        project_name="hh02_tp5552_mp",
        opamp_key="TP5552",
        filter_cap_dielectric="C0G",
        vcc_net_name="+5V",
        gnd_net_name="AGND",
        european_shorthand=True,
        multipage_digital_page=True,
    )
    nl = extract_native_netlist_esch2(eprj3.parent, catalog=cat)
    tr = translate_native_netlist_to_spice(nl, catalog=cat)
    sim = run_native_spice_simulation(tr, wdir / "sim")
    flagged = sim["status"] != "PASS"
    return {"engine": "netlist_translator + ngspice-47", "flagged_defective": flagged, "codes": sim.get("failure_codes") or [], "evidence": f"status={sim['status']} stubs={len(tr.get('stubbed_components', []))} thd={sim.get('metrics', {}).get('thd_pct')}%"}


def _hh03_3v3_opa2333_healthy(wdir: Path, cat: dict[str, Any]) -> dict[str, Any]:
    spec = AFESpec(vin_pp_v=0.06, f_sig_min_hz=10.0, f_sig_max_hz=150.0, f_test_hz=50.0, target_gain_vv=20.0, target_fc_hz=500.0, vcc_v=3.3, target_vbias_v=1.65, opamp="OPA2333")
    flagged, codes, ev = _run_standard_afe_sim_and_redteam(spec, wdir, cat, require_high_precision=True)
    return {"engine": "ngspice-47 + red_team", "flagged_defective": flagged, "codes": codes, "evidence": ev}


def _hh04_5v_gs8552_domestic_healthy(wdir: Path, cat: dict[str, Any]) -> dict[str, Any]:
    spec = AFESpec(vin_pp_v=0.10, f_sig_min_hz=20.0, f_sig_max_hz=200.0, f_test_hz=100.0, target_gain_vv=25.0, target_fc_hz=800.0, vcc_v=5.0, target_vbias_v=2.5, opamp="GS8552")
    flagged, codes, ev = _run_standard_afe_sim_and_redteam(spec, wdir, cat, require_high_precision=True)
    return {"engine": "ngspice-47 + red_team", "flagged_defective": flagged, "codes": codes, "evidence": ev}


def _hh05_5v_cos722_domestic_healthy(wdir: Path, cat: dict[str, Any]) -> dict[str, Any]:
    spec = AFESpec(vin_pp_v=0.20, f_sig_min_hz=20.0, f_sig_max_hz=500.0, f_test_hz=100.0, target_gain_vv=10.0, target_fc_hz=2000.0, vcc_v=5.0, target_vbias_v=2.5, opamp="COS722")
    flagged, codes, ev = _run_standard_afe_sim_and_redteam(spec, wdir, cat, require_high_precision=True)
    return {"engine": "ngspice-47 + red_team", "flagged_defective": flagged, "codes": codes, "evidence": ev}


def _hh06_5v_opa2376_precision_healthy(wdir: Path, cat: dict[str, Any]) -> dict[str, Any]:
    spec = AFESpec(vin_pp_v=0.06, f_sig_min_hz=20.0, f_sig_max_hz=250.0, f_test_hz=100.0, target_gain_vv=50.0, target_fc_hz=1000.0, vcc_v=5.0, target_vbias_v=2.5, opamp="OPA2376")
    flagged, codes, ev = _run_standard_afe_sim_and_redteam(spec, wdir, cat, require_high_precision=True)
    return {"engine": "ngspice-47 + red_team", "flagged_defective": flagged, "codes": codes, "evidence": ev}


def _hh07_10v_ne5532_valid_span_healthy(wdir: Path, cat: dict[str, Any]) -> dict[str, Any]:
    spec = AFESpec(vin_pp_v=0.20, f_sig_min_hz=20.0, f_sig_max_hz=500.0, f_test_hz=100.0, target_gain_vv=10.0, target_fc_hz=2000.0, vcc_v=10.0, target_vbias_v=5.0, opamp="NE5532")
    flagged, codes, ev = _run_standard_afe_sim_and_redteam(spec, wdir, cat, require_high_precision=True)
    return {"engine": "ngspice-47 + red_team", "flagged_defective": flagged, "codes": codes, "evidence": ev}


def _hh08_multipage_eprj3_dual_supply_opa2333(wdir: Path, cat: dict[str, Any]) -> dict[str, Any]:
    zpath = _build_holdout_multipage_zip(
        wdir / "hh08_dual_clean.eprj3",
        project_name="hh08_dual_clean",
        opamp_title="OPA2333AIDR",
        opamp_lcsc="C38509",
        filter_val_1="10n",
        filter_val_2="4n7",
        filter_tc="C0G",
        include_analog_decap=True,
        tp_bad_ref=False,
        dual_supply=True,
    )
    from engine.project_auditor import clone_project_isolated
    isolated_eprj3 = clone_project_isolated(zpath, wdir / "iso")
    rep = audit_project(isolated_eprj3, work_dir=wdir / "audit", mode="offline", mc_trials=10, validate_format=False, check_decoupling=True, require_high_precision=False)
    codes = [d["code"] for d in rep.get("defects") or []]
    return {"engine": "project_auditor + ngspice-47", "flagged_defective": rep.get("overall_status") != "PASS", "codes": codes, "evidence": f"overall={rep.get('overall_status')} defects={len(codes)}"}


def _hh09_pcb_clean_decap_2p6mm(wdir: Path, cat: dict[str, Any]) -> dict[str, Any]:
    meta = _make_pcb_meta(decap_x_mm=23.5, decap_y_mm=25.2)
    res = audit_pcb(meta, config=AuditConfig())
    codes = [f["code"] for f in res.get("findings") or []]
    return {"engine": "visual_auditor", "flagged_defective": res.get("status") != "PASS", "codes": codes, "evidence": f"status={res.get('status')} score={res.get('score_100')}"}


def _hh10_cap_load_compensated_mcp6002_r47(wdir: Path, cat: dict[str, Any]) -> dict[str, Any]:
    res = evaluate_capacitive_stability(opamp="MCP6002", c_load_f=10e-9, r_iso_ohm=47.0, vcc_v=5.0, work_dir=wdir)
    flagged = not bool(res["stability_pass"])
    codes = ["CAP_LOAD_LOW_PHASE_MARGIN"] if flagged else []
    return {"engine": "stability_analyzer (ngspice-47)", "flagged_defective": flagged, "codes": codes, "evidence": f"PM={res['phase_margin_deg']}deg overshoot={res['step_overshoot_pct']}%"}


def _hh11_cap_load_compensated_opa2376_r68(wdir: Path, cat: dict[str, Any]) -> dict[str, Any]:
    res = evaluate_capacitive_stability(opamp="OPA2376", c_load_f=4.7e-9, r_iso_ohm=68.0, vcc_v=5.0, work_dir=wdir)
    flagged = not bool(res["stability_pass"])
    codes = ["CAP_LOAD_LOW_PHASE_MARGIN"] if flagged else []
    return {"engine": "stability_analyzer (ngspice-47)", "flagged_defective": flagged, "codes": codes, "evidence": f"PM={res['phase_margin_deg']}deg overshoot={res['step_overshoot_pct']}%"}


def _hh12_adc_sar_joint_compensated_ok(wdir: Path, cat: dict[str, Any]) -> dict[str, Any]:
    rep = design_and_verify_adc_kickback(ADC_PRESETS["mcu_sar_12bit_1msps"], work_dir=wdir)
    sol = rep["rc_buffered_solution"]
    stab = rep["stability_summary"]
    flagged = not (bool(sol["settled_pass"]) and bool(stab["stability_pass"]))
    codes = [] if not flagged else ["ADC_JOINT_FAIL"]
    return {
        "engine": "adc_driver_loop + stability_analyzer",
        "flagged_defective": flagged,
        "codes": codes,
        "evidence": f"R={sol['r_kick_ohm']}ohm C={sol['c_kick_label']} err={sol['settling_error_lsb']}LSB PM={stab['phase_margin_deg']}deg",
    }


HOLDOUT_CASES: list[tuple[str, str, bool, str, Callable[[Path, dict[str, Any]], dict[str, Any]]]] = [
    # 16 Holdout Faults
    ("HF01", "native_wiring", True, "Swapped IN+/IN- pins on MCP6002 native .eprj3", _hf01_native_swapped_in_pins),
    ("HF02", "native_wiring", True, "Open feedback wire R_f on 2-page mixed-signal .eprj3", _hf02_native_open_rf_multipage),
    ("HF03", "native_wiring", True, "Open lower virtual-ground divider arm R_bias2", _hf03_native_open_vbias_lower_arm),
    ("HF04", "native_wiring", True, "Broken inter-stage net S1_OUT -> R_sk1 alias typo", _hf04_native_interstage_broken_net),
    ("HF05", "passive_and_dielectric", True, "Shorthand 47n X5R Class-II cap in Sallen-Key filter", _hf05_x5r_filter_cap_shorthand_47n),
    ("HF06", "passive_and_dielectric", True, "Gain resistor Rf/Rg order-of-magnitude swap saturating 5V rail", _hf06_swapped_rf_rg_saturation),
    ("HF07", "passive_and_dielectric", True, "Sallen-Key filter R_sk1/R_sk2 10x shift collapsing fc", _hf07_skewed_sk_filter_fc_drift),
    ("HF08", "supply_and_headroom", True, "OPA2188 (vcc_min=4.0V) under-voltage on 3.3V rail", _hf08_opa2188_on_3v3_undervoltage),
    ("HF09", "supply_and_headroom", True, "TL072 (vcc_min=7.0V) under-voltage on 5.0V rail", _hf09_tl072_on_5v_undervoltage),
    ("HF10", "supply_and_headroom", True, "LM358 single-supply 3.3V top-rail clipping (VOH=1.8V)", _hf10_lm358_on_3v3_clipping),
    ("HF11", "decap_and_testability", True, "2-page .eprj3 missing analog-page decoupling cap C_DEC", _hf11_multipage_missing_analog_decap),
    ("HF12", "decap_and_testability", True, "PCB decoupling cap placed 9.8 mm (> 5.0 mm) from U1 VCC", _hf12_pcb_decap_distance_9p8mm),
    ("HF13", "decap_and_testability", True, "Unannotated test point silkscreen U? instead of TP_*", _hf13_unannotated_tp_u_question),
    ("HF14", "stability_and_adc", True, "MCP6002 direct 8.2 nF capacitive load instability (R_iso=0)", _hf14_cap_load_instability_mcp6002_8n2),
    ("HF15", "stability_and_adc", True, "OPA2333 calibrated Ro=360ohm direct 4.7 nF instability", _hf15_cap_load_instability_opa2333_4n7),
    ("HF16", "stability_and_adc", True, "ADS1115 undersized 1.0 nF charge bucket (>0.5 LSB error)", _hf16_ads1115_insufficient_kickback_cap),
    # 12 Holdout Healthy Controls (FPR evaluation)
    ("HH01", "healthy_native_wiring", False, "Healthy wired MCP6002 5V C0G .eprj3", _hh01_native_wired_mcp6002_5v_c0g),
    ("HH02", "healthy_native_wiring", False, "Healthy 2-page European-shorthand TP5552 mixed-signal .eprj3", _hh02_native_wired_multipage_shorthand_tp5552),
    ("HH03", "healthy_multirail", False, "Healthy 3.3V OPA2333 zero-drift C0G + X7R-decap AFE", _hh03_3v3_opa2333_healthy),
    ("HH04", "healthy_multirail", False, "Healthy 5.0V domestic GS8552 zero-drift precision AFE", _hh04_5v_gs8552_domestic_healthy),
    ("HH05", "healthy_multirail", False, "Healthy 5.0V domestic COS722 rail-to-rail AFE", _hh05_5v_cos722_domestic_healthy),
    ("HH06", "healthy_multirail", False, "Healthy 5.0V ultra-low-noise OPA2376 precision AFE", _hh06_5v_opa2376_precision_healthy),
    ("HH07", "healthy_multirail", False, "Healthy 10.0V-span NE5532 within valid [10V, 30V] rail", _hh07_10v_ne5532_valid_span_healthy),
    ("HH08", "healthy_multipage_eprj3", False, "Healthy 2-page dual-supply (+5V/VEE/AGND) OPA2333 .eprj3", _hh08_multipage_eprj3_dual_supply_opa2333),
    ("HH09", "healthy_pcb_layout", False, "Clean 2-layer PCB with C_DEC 2.6 mm from U1 VCC", _hh09_pcb_clean_decap_2p6mm),
    ("HH10", "healthy_stability_adc", False, "MCP6002 + 10 nF compensated with E24 R_iso = 47 ohm", _hh10_cap_load_compensated_mcp6002_r47),
    ("HH11", "healthy_stability_adc", False, "OPA2376 + 4.7 nF compensated with E24 R_iso = 68 ohm", _hh11_cap_load_compensated_opa2376_r68),
    ("HH12", "healthy_stability_adc", False, "12-bit SAR ADC joint-optimal RC buffer (<0.5 LSB & PM>=45deg)", _hh12_adc_sar_joint_compensated_ok),
]


def run_holdout_eval_suite(
    *,
    seed: int = HOLDOUT_SEED,
    work_dir: Path | None = None,
    out_json: Path | None = DEFAULT_HOLDOUT_REPORT_JSON,
    parts_path: Path = DEFAULT_PARTS_PATH,
) -> dict[str, Any]:
    """Run all 28 independent holdout cases in shuffled deterministic order and compute Recall/Precision/FPR."""
    cat = load_parts_catalog(parts_path)
    rng = random.Random(seed)
    ordered = list(HOLDOUT_CASES)
    rng.shuffle(ordered)

    tmp_ctx = tempfile.TemporaryDirectory(prefix="afe_s3_holdout_") if work_dir is None else None
    wroot = Path(tmp_ctx.name) if tmp_ctx is not None else Path(work_dir)
    wroot.mkdir(parents=True, exist_ok=True)

    t0_all = time.perf_counter()
    results: list[dict[str, Any]] = []
    tp = fp = tn = fn = 0

    try:
        for cid, category, expected_defective, desc, fn_case in ordered:
            t0 = time.perf_counter()
            cdir = wroot / cid
            cdir.mkdir(parents=True, exist_ok=True)
            out = fn_case(cdir, cat)
            flagged = bool(out["flagged_defective"])
            dur_s = round(time.perf_counter() - t0, 3)

            if expected_defective and flagged:
                outcome = "TP"
                tp += 1
            elif expected_defective and not flagged:
                outcome = "FN"
                fn += 1
            elif (not expected_defective) and flagged:
                outcome = "FP"
                fp += 1
            else:
                outcome = "TN"
                tn += 1

            results.append(
                {
                    "case_id": cid,
                    "category": category,
                    "expected_defective": expected_defective,
                    "predicted_defective": flagged,
                    "outcome": outcome,
                    "description": desc,
                    "engine": out.get("engine", ""),
                    "codes": list(out.get("codes") or []),
                    "evidence": str(out.get("evidence", "")),
                    "duration_s": dur_s,
                }
            )
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()

    # Sort deterministically by case_id for clean reporting
    results.sort(key=lambda r: r["case_id"])
    positives = tp + fn
    negatives = tn + fp
    recall = (tp / positives * 100.0) if positives > 0 else 0.0
    precision = (tp / (tp + fp) * 100.0) if (tp + fp) > 0 else 0.0
    fpr = (fp / negatives * 100.0) if negatives > 0 else 0.0
    specificity = (tn / negatives * 100.0) if negatives > 0 else 0.0
    f1 = (2.0 * tp / (2.0 * tp + fp + fn) * 100.0) if (2 * tp + fp + fn) > 0 else 0.0

    report: dict[str, Any] = {
        "schema_version": "3.0.0",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "holdout_seed": seed,
        "execution_order_shuffled": True,
        "total_cases": len(results),
        "fault_cases_count": positives,
        "healthy_cases_count": negatives,
        "confusion_matrix": {"TP": tp, "FP": fp, "TN": tn, "FN": fn},
        "metrics": {
            "recall_pct": round(recall, 2),
            "recall_wilson_95ci_pct": list(_wilson_ci_95(tp, positives)),
            "precision_pct": round(precision, 2),
            "precision_wilson_95ci_pct": list(_wilson_ci_95(tp, tp + fp)),
            "false_positive_rate_pct": round(fpr, 2),
            "fpr_wilson_95ci_pct": list(_wilson_ci_95(fp, negatives)),
            "specificity_pct": round(specificity, 2),
            "f1_score_pct": round(f1, 2),
        },
        "total_duration_s": round(time.perf_counter() - t0_all, 2),
        "cases": results,
    }

    if out_json is not None:
        out_json.parent.mkdir(parents=True, exist_ok=True)
        out_json.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Phase 11D (S3) independent 28-case holdout fault & healthy suite.")
    parser.add_argument("--seed", type=int, default=HOLDOUT_SEED)
    parser.add_argument("--out-json", type=Path, default=DEFAULT_HOLDOUT_REPORT_JSON)
    args = parser.parse_args()
    rep = run_holdout_eval_suite(seed=args.seed, out_json=args.out_json)
    m = rep["metrics"]
    cm = rep["confusion_matrix"]
    print(
        f"[S3-HOLDOUT] N={rep['total_cases']} (Fault={rep['fault_cases_count']}, Healthy={rep['healthy_cases_count']}) "
        f"| TP={cm['TP']} FP={cm['FP']} TN={cm['TN']} FN={cm['FN']} "
        f"| Recall={m['recall_pct']}% Precision={m['precision_pct']}% FPR={m['false_positive_rate_pct']}% "
        f"({rep['total_duration_s']}s)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
