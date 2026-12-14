"""Phase 11D (S3) regression suite: Evidence Credibility & Independent Physical Audit.

Verifies:
  1. Phase 3 test suite isolation -> zero repo dirty side effects on `memory/` and `outputs/`.
  2. Independent 28-case holdout suite (16 fault + 12 healthy) -> Recall, Precision, FPR & confusion matrix.
  3. Six physics modules independent closed-form & datasheet oracles (non-snapshot).
  4. Deterministic in-memory Python AST code mutation audit -> >= 85% kill rate & 100% disk immutability.
  5. Five headline metrics independent physical audit -> honest self-consistency & hardware-floor disclosures.
  6. Pre-registered community blind benchmark (`--freeze` / tamper guard / `--run` / anti-fabrication),
     frozen 14 MCP tools (7-vendor 0 Error / 0 Warning), and 0 local absolute path leaks.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re

import pytest

from engine.calc_afe import DEFAULT_PARTS_PATH, PROJECT_ROOT
from engine.community_blind_bench import (
    DEFAULT_MANIFEST_PATH,
    _aggregate_hash,
    freeze_manifest,
    run_blind_benchmark,
    verify_ruleset_integrity,
)
from engine.debug_guide_gen import DEFAULT_DEBUG_MANUAL_PATH
from engine.firmware_cal_gen import DEFAULT_CAL_REPORT_PATH
from engine.holdout_eval_suite import (
    DEFAULT_HOLDOUT_REPORT_JSON,
    _build_holdout_multipage_zip,
    run_holdout_eval_suite,
)
from engine.mcp_schema_linter import lint_mcp_tool_schemas
from engine.mcp_server import list_tool_descriptors
from engine.memory_store import DEFAULT_MEMORY_PATH
from engine.pareto_explorer import DEFAULT_PARETO_PNG
from engine.physical_audit_report import (
    DEFAULT_AUDIT_JSON,
    DEFAULT_AUDIT_MD,
    generate_physical_audit_report,
)
from engine.physics_mutation_audit import (
    DEFAULT_MUTATION_AUDIT_JSON,
    run_ast_mutation_audit,
    run_closed_form_physics_oracles,
)
from engine.project_auditor import compute_source_hashes
from engine.red_team_critic import DEFAULT_RED_TEAM_REPORT
from tests import test_v2_phase3_cal_critic_memory as phase3_tests

LEAK_PATTERNS = (
    re.compile(r"[A-Za-z]:[/\\]+Users[/\\]", re.IGNORECASE),
    re.compile(r"[A-Za-z]:[/\\]+ProgramData[/\\]", re.IGNORECASE),
    re.compile("file:" + "///", re.IGNORECASE),
)

PHASE11D_FILES = (
    PROJECT_ROOT / "tests" / "test_v2_phase3_cal_critic_memory.py",
    PROJECT_ROOT / "engine" / "holdout_eval_suite.py",
    PROJECT_ROOT / "engine" / "physics_mutation_audit.py",
    PROJECT_ROOT / "engine" / "physical_audit_report.py",
    PROJECT_ROOT / "engine" / "community_blind_bench.py",
    DEFAULT_MANIFEST_PATH,
    DEFAULT_HOLDOUT_REPORT_JSON,
    DEFAULT_MUTATION_AUDIT_JSON,
    DEFAULT_AUDIT_JSON,
    DEFAULT_AUDIT_MD,
    Path(__file__).resolve(),
)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_phase3_suite_zero_repo_dirty_side_effects(tmp_path: Path) -> None:
    """Running all refactored Phase 3 tests must leave tracked memory/ and outputs/ files byte-identical."""
    watched = (
        DEFAULT_MEMORY_PATH,
        DEFAULT_CAL_REPORT_PATH,
        DEFAULT_DEBUG_MANUAL_PATH,
        DEFAULT_RED_TEAM_REPORT,
        DEFAULT_PARETO_PNG,
        DEFAULT_PARTS_PATH,
    )
    before = {p.name: _sha256(p) for p in watched}

    phase3_tests.test_pareto_frontier_png_regenerated_cleanly(tmp_path / "p1")
    phase3_tests.test_firmware_calibration_driver_and_sub_0p05pct_error(tmp_path / "p2")
    phase3_tests.test_eda_bridge_test_points_forced_tp_designators_and_debug_manual(tmp_path / "p3")
    phase3_tests.test_red_team_critic_catches_x7r_filter_cap_and_passes_clean_design(tmp_path / "p4")
    phase3_tests.test_long_term_memory_turns_2iter_self_heal_into_1iter_direct_pass(tmp_path / "p5")

    after = {p.name: _sha256(p) for p in watched}
    assert after == before, f"Phase 3 tests mutated tracked repo files: {before} != {after}"


def test_holdout_eval_suite_recall_precision_and_controlled_fpr(tmp_path: Path) -> None:
    """Run 28-case independent holdout suite in tmp_path and verify Recall, Precision, FPR & confusion matrix."""
    out_json = tmp_path / "holdout_report.json"
    rep = run_holdout_eval_suite(work_dir=tmp_path / "holdout_work", out_json=out_json)

    assert out_json.exists()
    assert rep["fault_cases_count"] == 16
    assert rep["healthy_cases_count"] == 12
    assert rep["total_cases"] == 28

    cm = rep["confusion_matrix"]
    assert cm["TP"] + cm["FN"] == 16
    assert cm["TN"] + cm["FP"] == 12

    m = rep["metrics"]
    assert m["recall_pct"] >= 90.0
    assert m["precision_pct"] >= 90.0
    assert m["false_positive_rate_pct"] <= 10.0
    assert len(m["recall_wilson_95ci_pct"]) == 2
    assert len(m["fpr_wilson_95ci_pct"]) == 2

    # Committed deliverable exists and agrees
    assert DEFAULT_HOLDOUT_REPORT_JSON.exists()
    prod = json.loads(DEFAULT_HOLDOUT_REPORT_JSON.read_text(encoding="utf-8"))
    assert prod["total_cases"] == 28
    assert prod["metrics"]["false_positive_rate_pct"] <= 10.0


def test_independent_closed_form_physics_oracles_six_modules() -> None:
    """All 6 independent closed-form mathematical & datasheet oracles must pass without snapshots."""
    res = run_closed_form_physics_oracles()
    assert res["all_passed"] is True
    assert res["oracle_count"] == 6
    by_mod = {r["module"]: r for r in res["results"]}
    assert by_mod["engine.oscilloscope_parser"]["thd_abs_err_pct"] < 0.08
    assert by_mod["engine.adc_driver_loop + engine.stability_analyzer"]["middlebrook_2pole_pm_err_deg"] < 0.05


def test_ast_mutation_audit_kill_rate_and_source_immutability(tmp_path: Path) -> None:
    """In-memory AST code mutation audit must achieve >= 85% kill rate while keeping all .py files byte-identical."""
    out_json = tmp_path / "ast_mut.json"
    rep = run_ast_mutation_audit(out_json=out_json)

    assert out_json.exists()
    assert rep["all_source_files_unchanged"] is True
    s = rep["summary"]
    assert s["modules_audited"] >= 7
    assert s["total_mutants"] >= 45
    assert s["mutation_kill_rate_pct"] >= 85.0
    assert s["gate_passed"] is True

    # Committed artifact check
    assert DEFAULT_MUTATION_AUDIT_JSON.exists()
    prod = json.loads(DEFAULT_MUTATION_AUDIT_JSON.read_text(encoding="utf-8"))
    assert prod["summary"]["gate_passed"] is True


def test_five_core_metrics_physical_audit_disclosures_and_sig_figs(tmp_path: Path) -> None:
    """Verify 5-metric independent physical audit report corrects self-consistency & hardware-floor scopes."""
    out_json = tmp_path / "s3_audit.json"
    out_md = tmp_path / "s3_audit.md"
    rep = generate_physical_audit_report(out_json=out_json, out_md=out_md)

    assert out_json.exists() and out_md.exists()
    assert rep["metrics_count"] == 5 and rep["all_five_metrics_verified"] is True

    by_id = {m["metric_id"]: m for m in rep["metrics"]}
    # M1: 0.02% explicitly disclosed as code-to-SPICE white-noise self-consistency (no 1/f flicker)
    m1 = by_id["M1_NOISE_CROSSCHECK"]
    assert m1["evidence_tier"] == "code_to_spice_self_consistency"
    assert "1/f" in m1["mandatory_preconditions"]["opamp"]
    assert abs(m1["independent_hand_check"]["exact_relative_diff_pct"] - 0.022) < 0.01

    # M5: 0.01028% explicitly disclosed as ideal 16-bit quantization residual vs ADS1115 +/-0.15% real bound
    m5 = by_id["M5_ADS1115_JOINT_CALIBRATION"]
    assert m5["evidence_tier"] == "ideal_16bit_quantization_residual"
    assert "0.15%" in m5["real_silicon_error_floor"]
    assert "SBAS444D" in m5["real_silicon_error_floor"]
    assert "0.010%" in m5["recommended_sig_figs_expression"]
    assert abs(m5["independent_hand_check"]["hand_calibrated_err_pct"] - 0.01028) < 0.0005

    md_text = out_md.read_text(encoding="utf-8")
    for token in ("code_to_spice_self_consistency", "ideal_16bit_quantization_residual", "SBAS444D", "49.9 uVrms"):
        assert token in md_text

    assert DEFAULT_AUDIT_JSON.exists() and DEFAULT_AUDIT_MD.exists()


def test_community_blind_preregistration_freeze_tamper_guard_and_hygiene(tmp_path: Path) -> None:
    """Test --freeze fingerprint locking, tamper blocking, --run isolation, anti-fabrication, and MCP hygiene."""
    # 1. Committed manifest is valid, matches live ruleset, and has ZERO fabricated external projects
    assert DEFAULT_MANIFEST_PATH.exists()
    committed_manifest = json.loads(DEFAULT_MANIFEST_PATH.read_text(encoding="utf-8"))
    assert committed_manifest["projects"] == []
    assert committed_manifest["status"] == "PRE_REGISTERED_AWAITING_EXTERNAL_PROJECTS"
    live_check = verify_ruleset_integrity(committed_manifest, repo_root=PROJECT_ROOT)
    assert live_check["ok"] is True and live_check["error_code"] is None

    # 2. Freeze into tmp_path & verify tampered ruleset is immediately blocked
    tmp_manifest = tmp_path / "blind_manifest.json"
    m_frozen = freeze_manifest(manifest_path=tmp_manifest, repo_root=PROJECT_ROOT, preserve_projects=False)
    assert m_frozen["frozen_ruleset"]["file_count"] >= 8

    tampered_path = tmp_path / "tampered_manifest.json"
    m_tampered = json.loads(tmp_manifest.read_text(encoding="utf-8"))
    m_tampered["frozen_ruleset"]["files_sha256"]["engine/calc_afe.py"] = "0" * 64
    tampered_path.write_text(json.dumps(m_tampered, indent=2), encoding="utf-8")
    with pytest.raises(RuntimeError, match="RULESET_TAMPERED_AFTER_FREEZE"):
        run_blind_benchmark(tampered_path, out_dir=tmp_path / "tampered_out", repo_root=PROJECT_ROOT)

    # 3. Empty manifest returns honest NO_EXTERNAL_PROJECTS_REGISTERED
    empty_res = run_blind_benchmark(tmp_manifest, out_dir=tmp_path / "empty_out", repo_root=PROJECT_ROOT)
    assert empty_res["status"] == "NO_EXTERNAL_PROJECTS_REGISTERED"
    assert empty_res["summary"]["total_projects"] == 0

    # 4. Register 2 isolated external archives in tmp_path (1 defective ERC-missed + 1 healthy) and run blind bench
    bad_zip = _build_holdout_multipage_zip(
        tmp_path / "ext_bad_x7r.eprj3",
        project_name="ext_bad_x7r",
        opamp_title="MCP6002-I/SN",
        opamp_lcsc="C116706",
        filter_val_1="10n",
        filter_val_2="4n7",
        filter_tc="X7R",
        include_analog_decap=True,
    )
    good_zip = _build_holdout_multipage_zip(
        tmp_path / "ext_good_dual.eprj3",
        project_name="ext_good_dual",
        opamp_title="OPA2333AIDR",
        opamp_lcsc="C38509",
        filter_val_1="10n",
        filter_val_2="4n7",
        filter_tc="C0G",
        include_analog_decap=True,
        dual_supply=True,
    )
    bad_hash = _aggregate_hash(compute_source_hashes(bad_zip))
    good_hash = _aggregate_hash(compute_source_hashes(good_zip))

    reg_manifest = json.loads(tmp_manifest.read_text(encoding="utf-8"))
    reg_manifest["projects"] = [
        {
            "project_id": "SYNTH_EXT_01",
            "title": "Synthetic ERC-clean X7R Filter Board",
            "source_url": "local-test-only",
            "spdx_license": "MIT",
            "archive_rel_path": bad_zip.name,
            "archive_sha256": bad_hash,
            "erc_drc_baseline_defects": 0,
            "human_ground_truth_labels": {"has_analog_defect": True, "expected_defect_codes": ["FILTER_CAP_DIELECTRIC_X7R"]},
        },
        {
            "project_id": "SYNTH_EXT_02",
            "title": "Synthetic Healthy Dual-Supply OPA2333 Board",
            "source_url": "local-test-only",
            "spdx_license": "MIT",
            "archive_rel_path": good_zip.name,
            "archive_sha256": good_hash,
            "erc_drc_baseline_defects": 0,
            "human_ground_truth_labels": {"has_analog_defect": False, "expected_defect_codes": []},
        },
    ]
    tmp_manifest.write_text(json.dumps(reg_manifest, indent=2), encoding="utf-8")

    blind_res = run_blind_benchmark(tmp_manifest, out_dir=tmp_path / "blind_out", repo_root=PROJECT_ROOT, mc_trials=10)
    assert blind_res["status"] == "COMPLETED"
    s = blind_res["summary"]
    assert s["tp"] == 1 and s["tn"] == 1 and s["fp"] == 0 and s["fn"] == 0
    assert s["erc_missed_afe_caught_count"] == 1
    assert s["all_sources_immutable"] is True

    # 5. Archive hash tamper detection
    reg_manifest["projects"][0]["archive_sha256"] = "f" * 64
    tmp_manifest.write_text(json.dumps(reg_manifest, indent=2), encoding="utf-8")
    with pytest.raises(RuntimeError, match="ARCHIVE_HASH_MISMATCH"):
        run_blind_benchmark(tmp_manifest, out_dir=tmp_path / "hash_fail_out", repo_root=PROJECT_ROOT)

    # 6. Frozen 14 MCP tools 7-vendor 0 Error / 0 Warning + zero local path leaks in all Phase 11D files
    descriptors = list_tool_descriptors()
    assert len(descriptors) == 14
    lint_rep = lint_mcp_tool_schemas(descriptors, enforce_frozen_count=14)
    assert lint_rep["tool_count"] == 14
    assert lint_rep["error_count"] == 0 and lint_rep["warning_count"] == 0

    for fp in PHASE11D_FILES:
        txt = fp.read_text(encoding="utf-8")
        for pat in LEAK_PATTERNS:
            m = pat.search(txt)
            assert m is None, f"Local absolute path leak in {fp.name}: {m.group(0)!r}"
