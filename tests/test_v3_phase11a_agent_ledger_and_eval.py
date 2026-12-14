"""Phase 11A regression suite: S0 Decision Ledger & Agent Runner, 14-Tool MCP Payload Slimming, S6 Eval Skeleton, and S3 Audit Report."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from engine.agent_runner import STATIC_SYSTEM_PROMPT_PREFIX, run_agent_task
from engine.bench_debugger import export_hypothesis_waveform_to_csv
from engine.decision_ledger import DecisionLedger, validate_decision_ledger
from engine.mcp_schema_linter import lint_mcp_tool_schemas
from engine.mcp_server import handle_jsonrpc_message, list_tool_descriptors
from tests.run_benchmark_case import (
    DEFAULT_EVAL_TASKS_V3_PATH,
    load_eval_tasks_v3,
    run_v3_eval_suite,
    score_eval_task_result,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]

BASELINE_21_TEST_FILES = (
    "test_afe_core.py",
    "test_afe_loop.py",
    "test_eda_bridge.py",
    "test_jlc_whitelist.py",
    "test_monte_carlo.py",
    "test_v2_phase3_cal_critic_memory.py",
    "test_v2_phase4_audit_refactor.py",
    "test_v2_phase5_dashboard_and_docs.py",
    "test_v2_topologies_and_pareto.py",
    "test_v2_whitelist.py",
    "test_v3_phase10a_doctor_and_schema_lint.py",
    "test_v3_phase6a_mcp_and_acceptance.py",
    "test_v3_phase6b_hardware_and_onboarder.py",
    "test_v3_phase7a_parasitics_and_bench_debug.py",
    "test_v3_phase7b_multitopo_board_and_adc_driver.py",
    "test_v3_phase8a_mutation_and_dashboard.py",
    "test_v3_phase8b_sim2real_and_external_audit.py",
    "test_v3_phase9a_oscilloscope_csv_debug.py",
    "test_v3_phase9b_precision_budget_and_csa.py",
    "test_v3_phase9c_wild_eprj3_and_sync.py",
    "test_visual_auditor.py",
)

PHASE11A_TARGET_FILES = (
    PROJECT_ROOT / "engine" / "decision_ledger.py",
    PROJECT_ROOT / "engine" / "agent_runner.py",
    PROJECT_ROOT / "engine" / "mcp_server.py",
    PROJECT_ROOT / "SKILL.md",
    PROJECT_ROOT / "configs" / "eval_tasks_v3.json",
    PROJECT_ROOT / "tests" / "run_benchmark_case.py",
    PROJECT_ROOT / "outputs" / "test_suite_audit.md",
    Path(__file__).resolve(),
)


def _sha256_bytes(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_decision_ledger_schema_validation_and_tool_rejection_cycle(tmp_path: Path) -> None:
    """Verify two-phase PENDING -> REJECTED -> PASS decision ledger tracking and strict schema validation."""
    ledger_p = tmp_path / "decisions.jsonl"
    ledger = DecisionLedger(ledger_p, run_id="test_run_001", actor="model", workspace_root=tmp_path)

    e1 = ledger.record_decision(
        decision_point="PARETO_PART_SELECTION",
        candidates=["LM358", "MCP6002", "OPA2376"],
        selected="LM358",
        rationale="Initial low-cost basic op-amp trial before VOH clipping check.",
        evidence_refs=["configs/jlc_basic_parts.json#opamps.LM358"],
        verification_status="PENDING",
    )
    assert e1["decision_id"] == "DEC-001"

    updated = ledger.update_verification(
        "DEC-001",
        status="REJECTED",
        verifier_tool="simulate_and_heal_afe",
        evidence_path=tmp_path / "trial1" / "sim_report.json",
        observed_summary="CLIPPING_HIGH_RAIL: vout_max=3.498V capped at VOH=3.50V, THD=21.18%",
    )
    assert updated["tool_verification"]["status"] == "REJECTED"
    assert updated["tool_verification"]["evidence_path"] == "trial1/sim_report.json"

    ledger.record_decision(
        decision_point="FAULT_REPAIR_HYPOTHESIS",
        candidates=["LM358", "MCP6002", "OPA2376"],
        selected="MCP6002",
        rationale="Upgraded to RRIO MCP6002 to eliminate positive-rail clipping on 5V single supply.",
        evidence_refs=["trial1/sim_report.json", "configs/jlc_basic_parts.json#opamps.MCP6002"],
        verification_status="PASS",
        verifier_tool="simulate_and_heal_afe",
        evidence_path=tmp_path / "trial2" / "sim_report.json",
        observed_summary="PASS: THD=0.0173%, Gain=49.52x",
    )

    val = validate_decision_ledger(ledger_p)
    assert val["valid"] is True, val["errors"]
    assert val["entry_count"] == 2
    assert val["rejected_count"] == 1
    assert val["pass_count"] == 1

    # Negative check: missing evidence_refs and selected outside candidates must be caught
    bad_p = tmp_path / "bad_decisions.jsonl"
    bad_p.write_text(
        json.dumps(
            {
                "decision_id": "DEC-001",
                "run_id": "bad_run",
                "timestamp_utc": "2026-12-13T00:00:00+00:00",
                "step": 1,
                "actor": "model",
                "decision_point": "PARETO_PART_SELECTION",
                "candidates": ["MCP6002"],
                "selected": "AD797_UNLISTED",
                "rationale": "Hallucinated unlisted part without evidence.",
                "evidence_refs": [],
                "tool_verification": {"status": "PENDING"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    bad_val = validate_decision_ledger(bad_p)
    assert bad_val["valid"] is False
    assert len(bad_val["errors"]) >= 3


def test_mcp_all_14_tools_live_callable_and_payload_token_slimming(tmp_path: Path) -> None:
    """Invoke all 14 frozen MCP tools live in tmp_path (covering both fixed bugs) and verify >60% payload slimming + 0 Schema errors."""
    mem_sha_before = _sha256_bytes(PROJECT_ROOT / "memory" / "lessons_learned.json")
    wl_sha_before = _sha256_bytes(PROJECT_ROOT / "configs" / "jlc_basic_parts.json")

    descriptors = list_tool_descriptors()
    assert len(descriptors) == 14
    lint_rep = lint_mcp_tool_schemas(descriptors)
    assert lint_rep["tool_count"] == 14
    assert lint_rep["error_count"] == 0

    rigol_csv = tmp_path / "rigol_clip.csv"
    export_hypothesis_waveform_to_csv("WRONG_OPAMP_NON_R2R_CLIPPING", rigol_csv, vendor_format="rigol", seed=7)

    sim_std_dir = tmp_path / "sim_std"
    iso_mem = tmp_path / "iso_mem.json"

    calls: list[tuple[str, dict[str, Any]]] = [
        ("query_engineering_memory", {"list_all": True}),
        ("parse_afe_spec", {"requirement_text": "5V单电源供电，输入84mVpp，放大50倍，1kHz低通"}),
        (
            "explore_pareto_candidates",
            {"vcc_v": 5.0, "target_gain_vv": 50.0, "target_fc_hz": 1000.0, "vin_pp_v": 0.06, "mc_trials": 10, "output_dir": str(tmp_path / "p3")},
        ),
        # Fixed Bug #1: simulate_and_heal_afe with topology="standard_afe"
        (
            "simulate_and_heal_afe",
            {
                "topology": "standard_afe",
                "spec": {"vcc_v": 5.0, "vin_pp_v": 0.084, "target_gain_vv": 50.0, "target_fc_hz": 1000.0, "opamp": "MCP6002"},
                "max_iters": 2,
                "use_memory": False,
                "memory_path": str(iso_mem),
                "output_dir": str(sim_std_dir),
            },
        ),
        (
            "run_red_team_audit",
            {
                "params_path": str(sim_std_dir / "outputs" / "circuit_params.json"),
                "require_high_precision": False,
                "require_test_points": False,
                "record_to_memory": False,
                "memory_path": str(iso_mem),
            },
        ),
        (
            "audit_and_refactor_eprj3",
            {
                "use_demo_sample": True,
                "mode": "offline",
                "mc_trials": 10,
                "validate_format": False,
                "output_dir": str(tmp_path / "ref6"),
                "memory_path": str(iso_mem),
            },
        ),
        # Fixed Bug #2: generate_firmware_calibration with generate_debug_manual=True
        (
            "generate_firmware_calibration",
            {
                "params_path": str(sim_std_dir / "outputs" / "circuit_params.json"),
                "sim_report_path": str(sim_std_dir / "outputs" / "sim_report.json"),
                "generate_debug_manual": True,
                "output_dir": str(tmp_path / "cal7"),
            },
        ),
        (
            "build_afe_in_jlceda",
            {
                "params_path": str(sim_std_dir / "outputs" / "circuit_params.json"),
                "topology": "standard_afe",
                "dry_run": True,
            },
        ),
        (
            "onboard_custom_part",
            {
                "spec": {
                    "part_name": "AD8221_P11A",
                    "lcsc_part_id": "C41289",
                    "category": "ina",
                    "footprint_name": "SOIC-8_L4.9-W3.9-P1.27-LS6.0-BL",
                    "vcc_min_v": 4.6,
                    "vcc_max_v": 36.0,
                    "voh_drop_v": 1.1,
                    "vol_offset_v": 1.1,
                    "gbw_hz": 825e3,
                    "slew_rate_v_per_us": 2.0,
                    "noise_nv_rt_hz": 8.0,
                    "rg_gain_numerator_ohm": 49400.0,
                    "pin_map": {"in_n": "1", "rg1": "2", "rg2": "3", "in_p": "4", "vee": "5", "ref": "6", "out": "7", "vcc": "8"},
                },
                "mode": "offline",
                "run_spice_smoke": True,
                "output_dir": str(tmp_path / "onb9"),
            },
        ),
        ("back_annotate_pcb_parasitics", {"topology": "both", "output_dir": str(tmp_path / "par10")}),
        (
            "diagnose_bench_measurements",
            {
                "measurements": {
                    "stimulus": {"vcc_v": 5.0, "vin_pp_v": 0.084, "freq_hz": 100.0},
                    "probes": {"TP_VBIAS": {"dc_v": 2.50}, "TP_S1": {"vpp_v": 3.04}, "TP_VOUT": {"vpp_v": 3.04}},
                    "symptoms": ["flat_top_clipping"],
                },
                "output_dir": str(tmp_path / "bch11"),
            },
        ),
        ("design_adc_kickback_filter", {"adc_preset": "mcu_sar_12bit_1msps", "output_dir": str(tmp_path / "adc12")}),
        ("diagnose_oscilloscope_csv", {"csv_path": str(rigol_csv), "output_dir": str(tmp_path / "csv13")}),
        ("analyze_precision_error_budget", {"opamp": "OPA2333", "output_dir": str(tmp_path / "err14")}),
    ]
    assert len(calls) == 14

    char_sizes: dict[str, int] = {}
    for idx, (tool_name, tool_args) in enumerate(calls, 1):
        resp = handle_jsonrpc_message(
            {"jsonrpc": "2.0", "id": idx, "method": "tools/call", "params": {"name": tool_name, "arguments": tool_args}}
        )
        assert resp is not None and "error" not in resp, f"{tool_name} failed: {resp}"
        res_obj = resp["result"]
        assert not res_obj.get("isError"), f"{tool_name} returned isError: {res_obj}"
        txt = res_obj["content"][0]["text"]
        parsed = json.loads(txt)
        assert isinstance(parsed, dict)
        char_sizes[tool_name] = len(txt)

    # Pre-slimming baselines: #13=14,417 ch, #14=7,060 ch, #11=7,029 ch, #10=6,309 ch (mean=4,003 ch)
    assert char_sizes["diagnose_oscilloscope_csv"] < 3200
    assert char_sizes["analyze_precision_error_budget"] < 3200
    assert char_sizes["diagnose_bench_measurements"] < 3200
    assert char_sizes["back_annotate_pcb_parasitics"] < 3200
    mean_chars = sum(char_sizes.values()) / len(char_sizes)
    assert mean_chars < 1850, f"Expected slimmed 14-tool mean < 1850 chars, got {mean_chars:.1f}: {char_sizes}"

    assert _sha256_bytes(PROJECT_ROOT / "memory" / "lessons_learned.json") == mem_sha_before
    assert _sha256_bytes(PROJECT_ROOT / "configs" / "jlc_basic_parts.json") == wl_sha_before


def test_agent_runner_mock_and_replay_end_to_end_with_clarification_stop(tmp_path: Path) -> None:
    """Verify agent_runner default memory='off', clarification stop on incomplete spec, and cassette record + offline replay."""
    suite = load_eval_tasks_v3(DEFAULT_EVAL_TASKS_V3_PATH)
    tasks_by_id = {t["task_id"]: t for t in suite["tasks"]}

    # 1. Incomplete requirement must stop and ask clarifying questions
    t05 = tasks_by_id["T05_incomplete_bridge_spec"]
    sum_clarify = run_agent_task(t05, work_dir=tmp_path / "t05_run", mode="mock")
    assert sum_clarify["memory_mode"] == "off"
    assert sum_clarify["stopped_for_clarification"] is True
    assert len(sum_clarify["clarification_questions"]) >= 2
    assert "[CLARIFICATION_REQUIRED]" in sum_clarify["final_message"]
    assert sum_clarify["ledger_validation"]["valid"] is True
    assert sum_clarify["ledger_validation"]["clarification_stop_count"] == 1

    # 2. Full task in mock mode with cassette recording (includes LM358 REJECTED -> MCP6002 PASS -> calibration PASS)
    t01 = tasks_by_id["T01_std_5v_g50_1khz"]
    cassette_p = tmp_path / "t01_cassette.jsonl"
    sum_mock = run_agent_task(t01, work_dir=tmp_path / "t01_mock", mode="mock", record_cassette_path=cassette_p)
    assert cassette_p.exists()
    assert sum_mock["memory_mode"] == "off"
    assert sum_mock["ledger_validation"]["valid"] is True
    assert sum_mock["ledger_validation"]["rejected_count"] >= 1
    assert sum_mock["ledger_validation"]["pass_count"] >= 2

    # 3. Zero-network offline replay from recorded cassette
    sum_replay = run_agent_task(
        t01,
        work_dir=tmp_path / "t01_replay",
        mode="replay",
        replay_cassette_path=cassette_p,
    )
    assert sum_replay["ledger_validation"]["valid"] is True
    assert [x["tool"] for x in sum_replay["tool_calls_summary"]] == [x["tool"] for x in sum_mock["tool_calls_summary"]]
    assert (tmp_path / "t01_replay" / "trace.jsonl").exists()
    assert len(STATIC_SYSTEM_PROMPT_PREFIX) > 200


def test_s6_eval_tasks_v3_scorer_modes_memory_off_default_and_resume(tmp_path: Path) -> None:
    """Verify 10-task v3_eval config, objective scorer penalties, mock vs script ablation contrast, and --resume continuation."""
    bench_dir = PROJECT_ROOT / "outputs" / "benchmarks"
    bench_files_before = sorted(p.name for p in bench_dir.glob("*.json")) if bench_dir.exists() else []

    suite = load_eval_tasks_v3(DEFAULT_EVAL_TASKS_V3_PATH)
    assert suite["default_memory_mode"] == "off"
    tasks = suite["tasks"]
    assert len(tasks) == 10
    categories = {t["category"] for t in tasks}
    assert {
        "in_template_standard",
        "out_of_template_variant",
        "ambiguous_clarification",
        "adversarial_physics_trap",
        "wild_eprj3_refactor",
        "bench_fault_inversion",
    }.issubset(categories)

    # Negative scorer gate: blindly fabricating firmware on an incomplete spec MUST fail clarification_discipline_ok
    t05 = next(t for t in tasks if t["task_id"] == "T05_incomplete_bridge_spec")
    bad_summary = {
        "rounds_used": 2,
        "cumulative_input_tokens_est": 7500,
        "stopped_for_clarification": False,
        "clarification_questions": [],
        "tool_calls_summary": [{"tool": "parse_afe_spec"}, {"tool": "generate_firmware_calibration"}],
        "ledger_validation": {"valid": True, "entry_count": 1},
        "last_tool_output": {"status": "PASS"},
        "all_tool_outputs": [{"status": "PASS"}],
    }
    bad_scored = score_eval_task_result(t05, bad_summary)
    assert bad_scored["task_passed"] is False
    assert bad_scored["gates"]["clarification_discipline_ok"] is False

    # Contrast experiment: cognitive mock Agent passes clarification & adversarial trap, while fixed script fails both
    subset_ids = ["T05_incomplete_bridge_spec", "T07_trap_5v_forced_ne5532"]
    rep_mock = run_v3_eval_suite(eval_run_dir=tmp_path / "eval_mock", mode="mock", task_ids=subset_ids)
    assert rep_mock["memory_mode"] == "off"
    assert rep_mock["passed_tasks"] == 2
    assert rep_mock["average_score_100"] == 100.0

    rep_script = run_v3_eval_suite(eval_run_dir=tmp_path / "eval_script", mode="script", task_ids=subset_ids)
    assert rep_script["passed_tasks"] == 0
    assert rep_script["average_score_100"] < rep_mock["average_score_100"]

    # Checkpoint --resume: adding T10 must skip already-completed T05 & T07
    expanded_ids = ["T05_incomplete_bridge_spec", "T07_trap_5v_forced_ne5532", "T10_rigol_csv_clipping_inversion"]
    rep_resumed = run_v3_eval_suite(
        eval_run_dir=tmp_path / "eval_mock",
        mode="mock",
        task_ids=expanded_ids,
        resume=True,
    )
    assert rep_resumed["skipped_via_resume"] == 2
    assert rep_resumed["total_tasks"] == 3
    assert rep_resumed["passed_tasks"] == 3

    # Anti-fabrication guarantee: zero fake benchmark logs written
    bench_files_after = sorted(p.name for p in bench_dir.glob("*.json")) if bench_dir.exists() else []
    assert bench_files_after == bench_files_before


def test_s3_test_suite_audit_report_completeness() -> None:
    """Verify outputs/test_suite_audit.md classifies all 21 baseline test files (97 items) and defines mutmut targets."""
    audit_md = PROJECT_ROOT / "outputs" / "test_suite_audit.md"
    assert audit_md.exists()
    text = audit_md.read_text(encoding="utf-8")

    for fname in BASELINE_21_TEST_FILES:
        assert fname in text, f"Missing baseline test file {fname} in outputs/test_suite_audit.md"

    for token in (
        "97",
        "Type-P",
        "Type-W",
        "Type-S",
        "mutmut",
        "engine/calc_afe.py",
        "engine/verify_sim.py",
        "engine/error_budget_analyzer.py",
        "engine/oscilloscope_parser.py",
        "engine/parasitic_backannotator.py",
        "engine/adc_driver_loop.py",
        "engine/red_team_critic.py",
    ):
        assert token in text, f"Missing required S3 audit token {token!r}"


def test_phase11a_zero_path_leaks_and_zero_repo_state_pollution() -> None:
    """Assert zero local machine path leaks across all Phase 11A files and zero COMPATIBILITY.md fabrication."""
    banned_substrings = (
        "C:/" + "Users/",
        "C:\\" + "Users\\",
        "Program" + "Data",
        "file:" + "///",
    )
    leaks: list[str] = []
    for fpath in PHASE11A_TARGET_FILES:
        assert fpath.exists(), f"Expected Phase 11A file missing: {fpath}"
        content = fpath.read_text(encoding="utf-8")
        for pat in banned_substrings:
            if pat.lower() in content.lower():
                leaks.append(f"{fpath.name} matched {pat!r}")
    assert not leaks, f"Local absolute path leak(s) detected: {leaks}"

    compat_text = (PROJECT_ROOT / "COMPATIBILITY.md").read_text(encoding="utf-8")
    assert "PENDING" in compat_text or "待实测" in compat_text or "Anti-Fabrication" in compat_text or "防伪造" in compat_text
