"""Phase 4 regression tests: Legacy `.eprj3` Reverse Audit & Auto-Refactor Mode."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from engine.audit_refactor import (
    DEFAULT_AUDIT_PLOT_PNG,
    DEFAULT_AUDIT_REPORT_JSON,
    DEFAULT_AUDIT_SUMMARY_MD,
    create_sample_eprj3_project,
    run_audit_and_refactor,
)
from engine.calc_afe import PROJECT_ROOT, load_parts_catalog
from engine.memory_store import DEFAULT_MEMORY_PATH
from engine.project_auditor import (
    audit_project,
    compute_project_tree_hashes,
    parse_esch2_components,
    run_deterministic_visual_audit,
)
from engine.red_team_critic import REQUIRED_TEST_POINTS


def test_audit_refactor_end_to_end_multi_defect_eprj3(tmp_path: Path) -> None:
    """Full Phase 4 E2E gate on a multi-defect 5V LM358 + X7R + U? `.eprj3` sample."""
    repo_mem_before = DEFAULT_MEMORY_PATH.read_bytes() if DEFAULT_MEMORY_PATH.exists() else None

    src_eprj3 = create_sample_eprj3_project(
        tmp_path / "source_projects",
        project_name="legacy-multi-defect-e2e",
        opamp_key="LM358",
        vcc_v=5.0,
        filter_cap_dielectric="X7R",
        resistor_5pct=True,
        include_bad_u_question_tp=True,
        include_all_valid_tps=False,
    )
    src_hashes_before = compute_project_tree_hashes(src_eprj3.parent)

    isolated_mem = tmp_path / "isolated_lessons.json"
    out_json = tmp_path / "outputs" / "audit_refactor_report.json"
    out_md = tmp_path / "outputs" / "audit_refactor_summary.md"
    out_png = tmp_path / "outputs" / "audit_before_after.png"

    rep = run_audit_and_refactor(
        src_eprj3,
        work_root=tmp_path / "work",
        mode="offline",
        operating_spec={
            "vcc_v": 5.0,
            "vin_pp_v": 0.084,
            "target_gain_vv": 50.0,
            "target_fc_hz": 1000.0,
            "target_vbias_v": 2.5,
        },
        mc_trials=40,
        max_iters=3,
        memory_path=isolated_mem,
        out_report_json=out_json,
        out_summary_md=out_md,
        out_plot_png=out_png,
    )

    # 1. Strict source `.eprj3` immutability (full-tree SHA-256 unchanged)
    src_hashes_after = compute_project_tree_hashes(src_eprj3.parent)
    assert rep["source_immutable_verified"] is True
    assert src_hashes_before == src_hashes_after

    # 2. Initial audit must REJECT / FAIL and detect all injected defects
    before = rep["before_audit"]
    assert before["overall_status"] == "FAIL"
    assert before["red_team"]["verdict"] == "REJECT"
    assert before["visual_audit"]["status"] == "FAIL"
    assert before["spice"]["checks"]["headroom_clipping_ok"] is False
    assert before["format_validate"]["ok"] is True

    before_codes = {d["code"] for d in before["defects"]}
    assert "CLIPPING_HIGH_RAIL" in before_codes
    assert "FILTER_CAP_DIELECTRIC_X7R" in before_codes
    assert "UNANNOTATED_DESIGNATOR" in before_codes or "TEST_POINT_BAD_DESIGNATOR" in before_codes
    assert "MISSING_TEST_POINTS" in before_codes
    assert "SOFTWARE_CALIBRATION_MISSING" in before_codes

    # 3. Post-refactor triple audit must PASS all gates cleanly
    after = rep["after_audit"]
    assert rep["final_status"] == "PASS"
    assert rep["iterations_used"] <= 3
    assert after["overall_status"] == "PASS"
    assert after["defect_count"] == 0
    assert after["format_validate"]["ok"] is True
    assert after["extracted_summary"]["opamp"] == "MCP6002"
    assert after["extracted_summary"]["filter_cap_dielectrics"]["C_SK1"] == "C0G"
    assert after["extracted_summary"]["filter_cap_dielectrics"]["C_SK2"] == "C0G"
    assert set(after["extracted_summary"]["test_point_designators"]) == set(REQUIRED_TEST_POINTS)
    assert "U?" not in after["extracted_summary"]["test_point_designators"]

    # SPICE physical hard checks
    assert after["spice"]["checks"]["headroom_clipping_ok"] is True
    assert float(after["spice"]["metrics"]["thd_pct"]) < 1.0
    assert float(after["spice"]["metrics"]["snr_passband_db"]) > 80.0
    assert float(after["spice"]["monte_carlo_yield_pct"]) >= 95.0

    # Red-Team + Visual + Calibration checks
    assert after["red_team"]["score_100"] == 100
    assert after["red_team"]["verdict"] == "PASS"
    assert after["visual_audit"]["score_100"] == 100
    assert after["visual_audit"]["status"] == "PASS"
    assert rep["calibration_report"] is not None
    assert float(rep["calibration_report"]["verification"]["calibrated_max_err_pct"]) < 0.05

    # 4. Isolated memory store records verified lessons; repo memory store remains untouched
    assert isolated_mem.exists()
    mem_data = json.loads(isolated_mem.read_text(encoding="utf-8"))
    assert len(rep["memory_recorded_ids"]) >= 2
    assert len(mem_data.get("lessons", [])) >= 2
    if repo_mem_before is not None:
        assert DEFAULT_MEMORY_PATH.read_bytes() == repo_mem_before

    # 5. JSON / MD / PNG artifacts generated and non-empty
    assert out_json.exists() and out_json.stat().st_size > 1000
    assert out_md.exists() and out_md.stat().st_size > 500
    assert out_png.exists() and out_png.stat().st_size > 10000
    assert out_png.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


def test_audit_detects_and_refactors_ne5532_supply_violation_with_dynamic_subparts(tmp_path: Path) -> None:
    """Verify NE5532 on 5V (Vcc < 10V) is flagged and refactored using dynamic pin_map sub_part_name."""
    catalog = load_parts_catalog()
    ne_wl = catalog["jlc_whitelist"]["opamps"]["NE5532"]
    mcp_wl = catalog["jlc_whitelist"]["opamps"]["MCP6002"]

    src_eprj3 = create_sample_eprj3_project(
        tmp_path / "ne5532_src",
        project_name="legacy-ne5532-5v-violation",
        opamp_key="NE5532",
        vcc_v=5.0,
        filter_cap_dielectric="X7R",
        resistor_5pct=False,
        include_bad_u_question_tp=False,
        include_all_valid_tps=True,
    )
    # Confirm source sample uses NE5532's real dynamic sub_part_names (.2 and .3)
    src_parsed = parse_esch2_components(src_eprj3.parent / "sch" / "Schematic1" / "P1.esch2", catalog)
    src_u1_parts = {c["part_id"] for c in src_parsed["components"] if c["designator"] == "U1"}
    assert src_u1_parts == {
        ne_wl["pin_map"]["channel_a"]["sub_part_name"],
        ne_wl["pin_map"]["channel_b"]["sub_part_name"],
    }

    rep = run_audit_and_refactor(
        src_eprj3,
        work_root=tmp_path / "work",
        mode="offline",
        operating_spec={
            "vcc_v": 5.0,
            "vin_pp_v": 0.06,
            "target_gain_vv": 50.0,
            "target_fc_hz": 1000.0,
            "target_vbias_v": 2.5,
        },
        mc_trials=30,
        max_iters=3,
        memory_path=tmp_path / "mem_ne.json",
        out_report_json=tmp_path / "ne_report.json",
        out_summary_md=tmp_path / "ne_summary.md",
        out_plot_png=tmp_path / "ne_plot.png",
    )

    before_codes = {d["code"] for d in rep["before_audit"]["defects"]}
    assert "OPAMP_SUPPLY_VIOLATION" in before_codes
    assert rep["before_audit"]["overall_status"] == "FAIL"

    assert rep["final_status"] == "PASS"
    assert rep["after_audit"]["extracted_summary"]["opamp"] == "MCP6002"
    assert rep["after_audit"]["red_team"]["score_100"] == 100
    assert rep["after_audit"]["format_validate"]["ok"] is True

    # Confirm cloned `.esch2` U1 sub-parts match MCP6002's exact whitelist pin_map sub_part_name
    cloned_esch2 = Path(rep["isolated_clone_eprj3"]).parent / "sch" / "Schematic1" / "P1.esch2"
    after_parsed = parse_esch2_components(cloned_esch2, catalog)
    after_u1_parts = {c["part_id"] for c in after_parsed["components"] if c["designator"] == "U1"}
    assert after_u1_parts == {
        mcp_wl["pin_map"]["channel_a"]["sub_part_name"],
        mcp_wl["pin_map"]["channel_b"]["sub_part_name"],
    }


def test_visual_auditor_pluggable_vlm_hook_and_overlap_detection(tmp_path: Path) -> None:
    """Verify deterministic coordinate overlap check and pluggable offline VLM hook integration."""
    # 1. Deterministic overlap detection
    mock_extracted = {
        "components": [
            {"designator": "R_F", "role": "resistor", "x": 500.0, "y": 500.0},
            {"designator": "R_G", "role": "resistor", "x": 505.0, "y": 505.0},  # 7.07 < 22 -> overlap!
            {"designator": "TP_GND", "role": "test_point_smd", "x": 200.0, "y": 300.0},
            {"designator": "TP_VBIAS", "role": "test_point_smd", "x": 350.0, "y": 300.0},
            {"designator": "TP_S1", "role": "test_point_smd", "x": 650.0, "y": 300.0},
            {"designator": "TP_VOUT", "role": "test_point_smd", "x": 950.0, "y": 300.0},
        ]
    }
    vis = run_deterministic_visual_audit(mock_extracted)
    assert vis["status"] == "FAIL"
    assert any(f["code"] == "SCHEMATIC_COMPONENT_OVERLAP" for f in vis["findings"])

    # 2. Pluggable VLM hook invoked during audit_project without external network
    src_eprj3 = create_sample_eprj3_project(
        tmp_path / "vlm_src",
        project_name="vlm-hook-sample",
        opamp_key="MCP6002",
        vcc_v=5.0,
        filter_cap_dielectric="C0G",
        resistor_5pct=False,
        include_bad_u_question_tp=False,
        include_all_valid_tps=True,
    )
    hook_called: dict[str, Any] = {"called": False}

    def fake_vlm_hook(render_path: Path | None, extracted: dict[str, Any]) -> list[dict[str, Any]]:
        hook_called["called"] = True
        hook_called["comp_count"] = len(extracted.get("components", []))
        return [
            {
                "code": "VLM_SILK_SUGGESTION",
                "severity": "MEDIUM",
                "message": "Mock VLM advisory: consider spacing J_OUT label slightly right.",
                "fix_hint": "Shift J_OUT silkscreen by +10mil.",
            }
        ]

    rep = audit_project(
        src_eprj3,
        work_dir=tmp_path / "vlm_work",
        mode="offline",
        mc_trials=20,
        cal_report={"verification": {"calibrated_max_err_pct": 0.01}},
        vlm_auditor_fn=fake_vlm_hook,
    )
    assert hook_called["called"] is True
    assert hook_called["comp_count"] >= 20
    assert rep["visual_audit"]["vlm_hook_invoked"] is True
    assert any(f["code"] == "VLM_SILK_SUGGESTION" for f in rep["visual_audit"]["findings"])


def test_default_phase4_deliverables_exist_and_valid() -> None:
    """Confirm standard showcase outputs in outputs/ exist and report clean PASS."""
    assert DEFAULT_AUDIT_REPORT_JSON.exists()
    assert DEFAULT_AUDIT_SUMMARY_MD.exists()
    assert DEFAULT_AUDIT_PLOT_PNG.exists()

    rep = json.loads(DEFAULT_AUDIT_REPORT_JSON.read_text(encoding="utf-8"))
    assert rep["source_immutable_verified"] is True
    assert rep["final_status"] == "PASS"
    assert rep["before_audit"]["overall_status"] == "FAIL"
    assert rep["after_audit"]["overall_status"] == "PASS"
    assert rep["after_audit"]["red_team"]["score_100"] == 100
    assert rep["after_audit"]["visual_audit"]["score_100"] == 100
    assert rep["after_audit"]["format_validate"]["ok"] is True
    assert DEFAULT_AUDIT_PLOT_PNG.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
