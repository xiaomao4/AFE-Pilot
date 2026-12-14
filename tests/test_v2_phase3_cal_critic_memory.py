"""Phase 3 v2.0 verification tests: calibration driver (<0.05%), TP_* designators & debug manual,
red-team critic (X7R filter trap), and long-term cross-task memory store (2-iter -> 1-iter convergence).
"""

from __future__ import annotations

import copy
import json
import re
import shutil
from pathlib import Path

from engine.afe_loop import run_afe_loop
from engine.calc_afe import AFESpec, PROJECT_ROOT, design_afe, load_parts_catalog
from engine.debug_guide_gen import DEFAULT_DEBUG_MANUAL_PATH, generate_debug_manual
from engine.eda_bridge import (
    build_expected_topology,
    plan_pcb_layout,
    plan_zoned_layout,
    validate_layout_geometry,
    validate_pcb_layout_geometry,
)
from engine.firmware_cal_gen import (
    DEFAULT_CAL_REPORT_PATH,
    DEFAULT_FIRMWARE_DIR,
    generate_calibration_bundle,
)
from engine.memory_store import DEFAULT_MEMORY_PATH, load_memory_store, query_lessons
from engine.pareto_explorer import DEFAULT_PARETO_JSON, DEFAULT_PARETO_PNG, plot_pareto_frontier
from engine.red_team_critic import DEFAULT_RED_TEAM_REPORT, run_red_team_audit


def test_pareto_frontier_png_regenerated_cleanly(tmp_path: Path) -> None:
    rep = json.loads(DEFAULT_PARETO_JSON.read_text(encoding="utf-8"))
    out = plot_pareto_frontier(rep, tmp_path / "pareto_frontier.png")
    assert out.exists() and out.stat().st_size > 20_000
    assert DEFAULT_PARETO_PNG.exists() and DEFAULT_PARETO_PNG.stat().st_size > 20_000


def test_firmware_calibration_driver_and_sub_0p05pct_error(tmp_path: Path) -> None:
    fw_dir = tmp_path / "firmware"
    cal_rep_path = tmp_path / "calibration_report.json"
    rep = generate_calibration_bundle(
        firmware_dir=fw_dir,
        cal_report_path=cal_rep_path,
    )
    assert rep["status"] == "PASS"
    v = rep["verification"]
    # Raw E24 hardware error is ~1.12%, calibrated max error must be strictly < 0.05%
    assert v["uncalibrated_max_err_pct"] > 0.5
    assert v["calibrated_max_err_pct"] < 0.05
    assert v["error_reduction_ratio"] >= 20.0

    # Verify generated C99 header/source & Python driver exist with ADS1115 & calibration symbols
    h_text = (fw_dir / "afe_cal_driver.h").read_text(encoding="utf-8")
    c_text = (fw_dir / "afe_cal_driver.c").read_text(encoding="utf-8")
    py_text = (fw_dir / "afe_cal_driver.py").read_text(encoding="utf-8")

    assert "AFE_ADS1115_CONFIG_WORD" in h_text
    assert "AFE_GAIN_CORRECTION_FACTOR" in h_text
    assert "afe_recover_input_from_raw" in h_text and "afe_recover_input_from_raw" in c_text
    assert "recover_input_from_raw" in py_text
    assert cal_rep_path.exists()
    assert DEFAULT_CAL_REPORT_PATH.exists()


def test_eda_bridge_test_points_forced_tp_designators_and_debug_manual(tmp_path: Path) -> None:
    catalog = load_parts_catalog()
    params = json.loads((PROJECT_ROOT / "outputs" / "circuit_params.json").read_text(encoding="utf-8"))

    # 1. Default (enable_test_points=False) must NOT add TPs (preserves v1.0 100%)
    layout_v1 = plan_zoned_layout(params, catalog)
    assert not any(p["designator"].startswith("TP_") for p in layout_v1["placements"])

    # 2. Enabled (enable_test_points=True) adds 4 C2906768 TPs with forced TP_* designators (never U2/U3)
    layout_tp = plan_zoned_layout(params, catalog, enable_test_points=True)
    assert validate_layout_geometry(layout_tp) == []

    tp_items = [p for p in layout_tp["placements"] if p["role"] == "test_point_smd"]
    tp_designators = {p["designator"] for p in tp_items}
    assert tp_designators == {"TP_VBIAS", "TP_S1", "TP_VOUT", "TP_GND"}
    for p in tp_items:
        assert p["lcsc_part_id"] == "C2906768"
        assert not re.match(r"^U\d*\??$", p["designator"], re.I)

    # Expected topology binds each TP_* pin 1 to exact target net
    topo = build_expected_topology(params, enable_test_points=True)
    assert topo.directional_pins["TP_VBIAS"] == {"1": "VBIAS"}
    assert topo.directional_pins["TP_S1"] == {"1": "S1_OUT"}
    assert topo.directional_pins["TP_VOUT"] == {"1": "VOUT"}
    assert topo.directional_pins["TP_GND"] == {"1": "GND"}

    # PCB layout with TPs passes geometry spacing & board-edge checks with 0 errors
    pcb_tp = plan_pcb_layout(params, enable_test_points=True)
    assert validate_pcb_layout_geometry(pcb_tp) == []
    pcb_des = {c["designator"] for c in pcb_tp["components"]}
    assert {"TP_VBIAS", "TP_S1", "TP_VOUT", "TP_GND"}.issubset(pcb_des)

    # 3. Generate bench bring-up & troubleshooting manual (isolated in tmp_path)
    out_manual = tmp_path / "debug_manual.md"
    manual_res = generate_debug_manual(out_md_path=out_manual)
    md = out_manual.read_text(encoding="utf-8")
    for required_token in ("TP_VBIAS", "TP_S1", "TP_VOUT", "TP_GND", "C2906768", "2.500 V", "ADS1115", "flowchart TD"):
        assert required_token in md, f"Missing expected debug manual token: {required_token}"
    assert len(manual_res["test_points"]) == 4
    assert DEFAULT_DEBUG_MANUAL_PATH.exists()


def test_red_team_critic_catches_x7r_filter_cap_and_passes_clean_design(tmp_path: Path) -> None:
    catalog = load_parts_catalog()
    params = json.loads((PROJECT_ROOT / "outputs" / "circuit_params.json").read_text(encoding="utf-8"))
    sim_rep = json.loads((PROJECT_ROOT / "outputs" / "sim_report.json").read_text(encoding="utf-8"))
    cal_rep = generate_calibration_bundle(
        firmware_dir=tmp_path / "cal_fw",
        cal_report_path=tmp_path / "cal_report.json",
    )
    sch_tp = plan_zoned_layout(params, catalog, enable_test_points=True)

    # 1. Clean design with C0G filter caps, MCP6002 R2R, verified cal, and TP_* -> PASS (100/100)
    rt_out_path = tmp_path / "red_team_report.json"
    clean_audit = run_red_team_audit(
        params,
        sim_report=sim_rep,
        cal_report=cal_rep,
        sch_layout=sch_tp,
        require_high_precision=True,
        require_test_points=True,
        out_report_path=rt_out_path,
    )
    assert clean_audit["verdict"] == "PASS", f"Clean design rejected: {clean_audit['findings']}"
    assert clean_audit["score_100"] == 100
    assert rt_out_path.exists()
    assert DEFAULT_RED_TEAM_REPORT.exists()

    # 2. Sabotaged design: swap Sallen-Key filter capacitor C_SK1 to X7R + omit cal + bad U2 TP designator
    sabotaged = copy.deepcopy(params)
    sabotaged["stages"]["stage2_sallen_key_lpf"]["c_sk1_dielectric"] = "X7R"
    sch_bad_tp = copy.deepcopy(sch_tp)
    for p in sch_bad_tp["placements"]:
        if p["designator"] == "TP_VOUT":
            p["designator"] = "U2"

    bad_audit = run_red_team_audit(
        sabotaged,
        sim_report=sim_rep,
        cal_report=None,
        sch_layout=sch_bad_tp,
        require_high_precision=True,
        require_test_points=True,
        record_to_memory=True,
        memory_path=tmp_path / "red_team_lessons.json",
    )
    assert bad_audit["verdict"] == "REJECT"
    codes = {f["code"] for f in bad_audit["findings"]}
    assert "FILTER_CAP_DIELECTRIC_X7R" in codes
    assert "SOFTWARE_CALIBRATION_MISSING" in codes
    assert "TEST_POINT_BAD_DESIGNATOR" in codes
    x7r_finding = next(f for f in bad_audit["findings"] if f["code"] == "FILTER_CAP_DIELECTRIC_X7R")
    assert "C0G" in x7r_finding["fix_action"] and "C49326666" in x7r_finding["fix_action"]


def test_long_term_memory_turns_2iter_self_heal_into_1iter_direct_pass(tmp_path: Path) -> None:
    mem_file = tmp_path / "lessons_learned.json"
    clip_spec = AFESpec(
        vin_pp_v=0.084,  # 84mVpp * 50 = 4.2Vpp on 5V rail -> LM358 clips at 3.5V!
        f_sig_min_hz=10.0,
        f_sig_max_hz=500.0,
        target_gain_vv=50.0,
        target_fc_hz=1000.0,
        vcc_v=5.0,
        target_vbias_v=2.5,
        f_test_hz=100.0,
        opamp="LM358",
    )

    # Task 1 (cold memory): LM358 clips on Iter 1 -> self-heals to MCP6002 on Iter 2 -> records lesson!
    res_cold = run_afe_loop(
        initial_spec=clip_spec,
        work_dir=tmp_path / "run1_cold" / "work",
        outputs_dir=tmp_path / "run1_cold" / "out",
        max_iters=5,
        use_memory=True,
        memory_path=mem_file,
    )
    assert res_cold["final_status"] == "PASS"
    assert res_cold["total_iterations"] == 2
    assert res_cold["final_opamp"] == "MCP6002"
    assert len(res_cold["memory_trace"]["recorded_lesson_ids"]) == 1

    # Verify memory file actually persisted the lesson
    store = load_memory_store(mem_file)
    assert len(store["lessons"]) == 1
    q = query_lessons(clip_spec, store_path=mem_file)
    assert q["recommended_overrides"]["opamp"] == "MCP6002"

    # Task 2 (warm memory, similar 5V large-swing spec): skips LM358 immediately -> 1-iteration PASS!
    similar_spec = AFESpec(
        vin_pp_v=0.080,  # 80mVpp * 50 = 4.0Vpp on 5V rail
        f_sig_min_hz=10.0,
        f_sig_max_hz=500.0,
        target_gain_vv=50.0,
        target_fc_hz=1000.0,
        vcc_v=5.0,
        target_vbias_v=2.5,
        f_test_hz=100.0,
        opamp="LM358",
    )
    res_warm = run_afe_loop(
        initial_spec=similar_spec,
        work_dir=tmp_path / "run2_warm" / "work",
        outputs_dir=tmp_path / "run2_warm" / "out",
        max_iters=5,
        use_memory=True,
        memory_path=mem_file,
    )
    assert res_warm["final_status"] == "PASS"
    assert res_warm["total_iterations"] == 1
    assert res_warm["final_opamp"] == "MCP6002"
    assert len(res_warm["memory_trace"]["pre_matched_lesson_ids"]) >= 1

    # Verify idempotent lesson recording against an isolated copy of the repo memory store
    # (strictly read-only on tracked memory/lessons_learned.json -> zero dirty git files!)
    from engine.memory_store import record_lesson

    assert DEFAULT_MEMORY_PATH.exists()
    repo_mem_copy = tmp_path / "repo_lessons_copy.json"
    shutil.copyfile(DEFAULT_MEMORY_PATH, repo_mem_copy)
    record_lesson(
        lesson_id="spice_self_heal_avoid_lm358_single_supply_large_swing",
        source="spice_self_heal",
        symptom_code="CLIPPING_HIGH_RAIL,THD_EXCESSIVE",
        trigger_conditions={
            "vcc_range_v": [1.8, 6.0],
            "min_vout_pp_ratio": 0.65,
            "opamp_if_selected": ["LM358", "auto"],
        },
        root_cause="LM358 clips near Vcc-1.5V (~3.5V on 5V rail) under large single-supply swings; MCP6002 resolves clipping.",
        avoidance_action={"avoid_opamps": ["LM358"], "prefer_opamp": "MCP6002"},
        store_path=repo_mem_copy,
    )
    copied_mem = load_memory_store(repo_mem_copy)
    assert len(copied_mem["lessons"]) >= 2
    repo_mem = load_memory_store(DEFAULT_MEMORY_PATH)
    assert len(repo_mem["lessons"]) >= 2
