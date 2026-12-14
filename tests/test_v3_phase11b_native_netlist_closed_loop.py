"""Phase 11B (S1) regression suite: Template-Free Native Netlist -> SPICE Translator, Semantic Diff + Intent Guard, and Dual-Session Cold-Reopen Closed Loop."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

import pytest

from engine.calc_afe import DEFAULT_PARTS_PATH, PROJECT_ROOT, load_parts_catalog
from engine.decision_ledger import validate_decision_ledger
from engine.jlc_cli import resolve_cli_executable
from engine.mcp_schema_linter import lint_mcp_tool_schemas
from engine.mcp_server import list_tool_descriptors
from engine.native_closed_loop import (
    DEFAULT_S1_OUTPUT_DIR,
    create_wired_s1_eprj3_project,
    run_native_s1_closed_loop,
    run_s1_closed_loop_suite,
)
from engine.netlist_diff import compute_semantic_netlist_diff
from engine.netlist_translator import (
    extract_native_netlist_esch2,
    run_native_spice_simulation,
    translate_native_netlist_to_spice,
)

PHASE11B_CODE_FILES = (
    PROJECT_ROOT / "engine" / "netlist_translator.py",
    PROJECT_ROOT / "engine" / "netlist_diff.py",
    PROJECT_ROOT / "engine" / "native_closed_loop.py",
    PROJECT_ROOT / "engine" / "eda_bridge.py",
    PROJECT_ROOT / "engine" / "audit_refactor.py",
    Path(__file__).resolve(),
)


def _sha256_bytes(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def test_netlist_translator_healthy_circuit_matches_physics_without_template(tmp_path: Path) -> None:
    """Verify an authentically wired MCP6002+C0G `.eprj3` translates purely from PIN/WIRE geometry and passes ngspice-47."""
    cat = load_parts_catalog(DEFAULT_PARTS_PATH)
    eprj3 = create_wired_s1_eprj3_project(
        tmp_path,
        project_name="healthy-mcp6002",
        opamp_key="MCP6002",
        filter_cap_dielectric="C0G",
    )
    snap = extract_native_netlist_esch2(eprj3.parent, cat)
    assert snap["has_native_pin_connectivity"] is True
    assert snap["pin_to_net"]["U1"]["3"] == "S1_INP"
    assert snap["pin_to_net"]["U1"]["2"] == "S1_INN"
    assert snap["pin_to_net"]["U1"]["1"] == "S1_OUT"

    tr = translate_native_netlist_to_spice(snap, cat)
    assert tr["translation_ok"] is True
    assert tr["netlist_source"] == "native_pin_translated"
    assert tr["unmapped_components"] == []
    assert tr["floating_pins"] == []
    assert "XU1_A s1_inp s1_inn vcc 0 s1_out MCP6002_AFE" in tr["cir_text"]

    sim = run_native_spice_simulation(tr, tmp_path / "sim_healthy", opamp_cfg=cat["opamps"]["MCP6002"])
    assert sim["status"] == "PASS", sim
    assert 48.0 < sim["metrics"]["gain_out_vv"] < 51.0
    assert 950.0 < sim["metrics"]["fc_hz"] < 1050.0
    assert sim["metrics"]["thd_pct"] < 1.0
    assert sim["metrics"]["snr_total_db"] > 80.0


def test_netlist_translator_exposes_swapped_opamp_inputs_and_open_feedback_wire(tmp_path: Path) -> None:
    """Prove template-free translation exposes wiring faults (swapped IN+/IN- & open R_F) that legacy templates miss."""
    cat = load_parts_catalog(DEFAULT_PARTS_PATH)

    # 1. Swapped Stage-1 IN+ (Pin 3) and IN- (Pin 2) -> positive feedback rail latch-up!
    swapped_eprj3 = create_wired_s1_eprj3_project(
        tmp_path,
        project_name="fault-swapped-in",
        opamp_key="MCP6002",
        filter_cap_dielectric="C0G",
        swap_u1_ch_a_inputs=True,
    )
    snap_sw = extract_native_netlist_esch2(swapped_eprj3.parent, cat)
    assert snap_sw["pin_to_net"]["U1"]["2"] == "S1_INP"
    assert snap_sw["pin_to_net"]["U1"]["3"] == "S1_INN"
    tr_sw = translate_native_netlist_to_spice(snap_sw, cat)
    assert tr_sw["translation_ok"] is True
    assert "XU1_A s1_inn s1_inp vcc 0 s1_out MCP6002_AFE" in tr_sw["cir_text"]

    sim_sw = run_native_spice_simulation(tr_sw, tmp_path / "sim_swapped", opamp_cfg=cat["opamps"]["MCP6002"])
    assert sim_sw["status"] == "FAIL"
    assert "TOPOLOGY_LATCHUP_OR_OPEN_LOOP" in sim_sw["failure_codes"]
    assert sim_sw["metrics"]["vout_pp_v"] < 0.2

    # 2. Disconnected feedback resistor R_F pin 2 -> open-loop gain collapse / rail saturation!
    open_rf_eprj3 = create_wired_s1_eprj3_project(
        tmp_path,
        project_name="fault-open-rf",
        opamp_key="MCP6002",
        filter_cap_dielectric="C0G",
        disconnect_rf_wire=True,
    )
    snap_rf = extract_native_netlist_esch2(open_rf_eprj3.parent, cat)
    assert snap_rf["pin_to_net"]["R_F"]["2"] == ""
    tr_rf = translate_native_netlist_to_spice(snap_rf, cat)
    assert tr_rf["translation_ok"] is True
    assert any(fp["designator"] == "R_F" and fp["pin_number"] == "2" for fp in tr_rf["floating_pins"])

    sim_rf = run_native_spice_simulation(tr_rf, tmp_path / "sim_open_rf", opamp_cfg=cat["opamps"]["MCP6002"])
    assert sim_rf["status"] == "FAIL"
    assert set(sim_rf["failure_codes"]) & {"TOPOLOGY_LATCHUP_OR_OPEN_LOOP", "CLIPPING_HIGH_RAIL", "GAIN_OUT_OF_SPEC", "THD_EXCESSIVE"}


def test_netlist_translator_explicit_digital_stubs_and_honest_unknown_analog_error(tmp_path: Path) -> None:
    """Verify digital peripherals are explicitly listed in `stubbed_components` and unknown analog ICs fail honestly."""
    cat = load_parts_catalog(DEFAULT_PARTS_PATH)

    # 1. Multi-page mixed-signal board: digital Page 1 parts MUST appear in stubbed_components (zero silent skips)
    mp_eprj3 = create_wired_s1_eprj3_project(
        tmp_path,
        project_name="mp-stubs",
        opamp_key="MCP6002",
        filter_cap_dielectric="C0G",
        vcc_net_name="+5V",
        gnd_net_name="AGND",
        multipage_digital_page=True,
    )
    snap_mp = extract_native_netlist_esch2(mp_eprj3.parent, cat)
    tr_mp = translate_native_netlist_to_spice(snap_mp, cat)
    assert tr_mp["translation_ok"] is True
    stub_des = {s["designator"] for s in tr_mp["stubbed_components"]}
    assert {"U_MCU", "J_USB", "U_LDO", "Y1", "D_LED"}.issubset(stub_des)

    # 2. Unknown analog IC U99 (OP07_UNLISTED_EXOTIC) -> MUST report in unmapped_components & refuse to guess
    unk_eprj3 = create_wired_s1_eprj3_project(
        tmp_path,
        project_name="unk-analog",
        opamp_key="MCP6002",
        filter_cap_dielectric="C0G",
        inject_unknown_analog_ic=True,
    )
    snap_unk = extract_native_netlist_esch2(unk_eprj3.parent, cat)
    tr_unk = translate_native_netlist_to_spice(snap_unk, cat)
    assert tr_unk["translation_ok"] is False
    assert any(u["designator"] == "U99" for u in tr_unk["unmapped_components"])


def test_semantic_netlist_diff_passes_valid_intent_and_blocks_unintended_mutation(tmp_path: Path) -> None:
    """Verify semantic netlist diff passes authorized edits and immediately blocks any unexpected mutation or broken wire."""
    cat = load_parts_catalog(DEFAULT_PARTS_PATH)
    eprj3 = create_wired_s1_eprj3_project(tmp_path, project_name="diff-base", opamp_key="LM358", filter_cap_dielectric="X7R")
    snap_before = extract_native_netlist_esch2(eprj3.parent, cat)

    # Authorized edit: U1 LM358 -> MCP6002 only
    snap_good = copy.deepcopy(snap_before)
    snap_good["components"]["U1"]["catalog_key"] = "MCP6002"
    snap_good["components"]["U1"]["lcsc_part_id"] = "C116706"
    snap_good["components"]["U1"]["raw_value"] = "MCP6002"
    intent = {
        "allowed_added_designators": [],
        "allowed_removed_designators": [],
        "allowed_modified_designators": ["U1"],
        "allowed_rewired_pins": [],
    }
    diff_ok = compute_semantic_netlist_diff(snap_before, snap_good, expected_intent=intent)
    assert diff_ok["diff_pass"] is True
    assert diff_ok["summary_counts"]["value_or_part_changed"] == 1
    assert diff_ok["summary_counts"]["unexpected_mutations"] == 0

    # Unauthorized collateral mutation: silently altering R_G value AND disconnecting U1.2!
    snap_bad = copy.deepcopy(snap_good)
    snap_bad["components"]["R_G"]["raw_value"] = "10kΩ"
    snap_bad["components"]["R_G"]["value_si"] = 10000.0
    snap_bad["pin_to_net"]["U1"]["2"] = ""
    diff_bad = compute_semantic_netlist_diff(snap_before, snap_bad, expected_intent=intent)
    assert diff_bad["diff_pass"] is False
    bad_kinds = {m["kind"] for m in diff_bad["unexpected_mutations"]}
    assert "UNEXPECTED_PART_OR_VALUE_CHANGE" in bad_kinds
    assert "UNEXPECTED_NET_CONNECTIVITY_CHANGE" in bad_kinds


def test_s1_three_closed_loop_cases_archive_dual_session_and_reports(tmp_path: Path) -> None:
    """Run all 3 built-in S1 closed-loop cases (S1-1, S1-2, S1-3) in tmp_path and verify SHA-256 lock, Diff, SPICE & ledgers."""
    summary = run_s1_closed_loop_suite(output_root=tmp_path / "s1_suite", validate_format=True)
    assert summary["overall_status"] == "PASS"
    assert summary["passed_cases"] == 3
    assert summary["total_cases"] == 3

    by_id = {c["case_id"]: c for c in summary["cases"]}
    assert by_id["S1-1"]["before_spice_status"] == "FAIL"
    assert by_id["S1-1"]["after_spice_status"] == "PASS"
    assert by_id["S1-1"]["diff_pass"] is True

    # S1-2 killer topology wiring fault case
    assert "TOPOLOGY_LATCHUP_OR_OPEN_LOOP" in by_id["S1-2"]["before_failures"]
    assert by_id["S1-2"]["after_spice_status"] == "PASS"
    assert by_id["S1-2"]["diff_pass"] is True

    # S1-3 wild multi-page mixed-signal case
    assert by_id["S1-3"]["stubbed_count"] >= 12
    assert by_id["S1-3"]["source_immutable_verified"] is True
    assert by_id["S1-3"]["after_spice_status"] == "PASS"

    for sub in ("case_s1_1_lm358_x7r_upgrade", "case_s1_2_swapped_in_pins_rewire", "case_s1_3_wild_multipage_mixed"):
        cdir = tmp_path / "s1_suite" / sub
        assert (cdir / "s1_closed_loop_report.md").exists()
        assert (cdir / "s1_closed_loop_report.json").exists()
        assert (cdir / "before_after_waveform.png").exists()
        lval = validate_decision_ledger(cdir / "decisions.jsonl")
        assert lval["valid"] is True and lval["pass_count"] >= 1 and lval["rejected_count"] >= 1


def test_s1_live_cli_dual_session_cold_reopen_roundtrip(tmp_path: Path) -> None:
    """When local lceda-pro CLI & a real CLI-built .eprj3 exist, verify genuine Session-1 destroy -> cold Session-2 reopen."""
    try:
        resolve_cli_executable()
    except FileNotFoundError:
        pytest.skip("lceda-pro CLI not installed on this host")

    proj_root = Path.home() / "Documents" / "LCEDA-Pro" / "projects"
    candidates = sorted(proj_root.glob("s2r-board-b*/*.eprj3")) if proj_root.exists() else []
    if not candidates:
        pytest.skip("No pre-built CLI s2r-board-b .eprj3 fixture available on host")

    src = candidates[-1]
    rep = run_native_s1_closed_loop(
        src,
        output_dir=tmp_path / "live_cli_s1",
        case_id="S1-LIVE-CLI",
        case_title="Live CLI Dual-Session Value Writeback & Cold Reopen",
        session_mode="cli_dual_session",
        stimulus_spec={"vcc_v": 5.0, "vin_pp_v": 0.084, "target_gain_vv": 40.0, "target_fc_hz": 1000.0, "f_test_hz": 100.0, "gain_tol_pct": 15.0},
        custom_patches=[{"action": "UPDATE_VALUE", "designator": "R_F", "new_value": "270kΩ"}],
        custom_expected_intent={
            "allowed_added_designators": [],
            "allowed_removed_designators": [],
            "allowed_modified_designators": ["R_F"],
            "allowed_rewired_pins": [],
        },
    )
    assert rep["overall_status"] == "PASS", rep
    assert rep["session_mode"] == "cli_dual_session"
    assert rep["source_immutable_verified"] is True
    prov = rep["session_provenance"]
    assert prov["distinct_dual_sessions_verified"] is True
    assert prov["session_1_destroyed_verified"] is True
    assert prov["session_2_destroyed_verified"] is True
    assert rep["semantic_netlist_diff"]["diff_pass"] is True
    # Confirm R_F change (330k -> 270k) genuinely lowered template-free SPICE gain (~49.4x -> ~40.7x)
    assert rep["before"]["spice"]["metrics"]["gain_out_vv"] > 47.0
    assert 38.0 < rep["after"]["spice"]["metrics"]["gain_out_vv"] < 43.0


def test_phase11b_frozen_14_mcp_tools_zero_leaks_and_zero_repo_pollution() -> None:
    """Assert 14 frozen MCP tools (7-vendor 0 Error), default S1 outputs present, 0 path leaks, and 0 state pollution."""
    descriptors = list_tool_descriptors()
    assert len(descriptors) == 14
    lint_rep = lint_mcp_tool_schemas(descriptors, enforce_frozen_count=14)
    assert lint_rep["error_count"] == 0
    assert lint_rep["warning_count"] == 0

    assert (DEFAULT_S1_OUTPUT_DIR / "s1_suite_summary.json").exists()
    assert (DEFAULT_S1_OUTPUT_DIR / "s1_suite_summary.md").exists()

    banned = ("C:/" + "Users/", "C:\\" + "Users\\", "Program" + "Data", "file:" + "///")
    targets = list(PHASE11B_CODE_FILES) + [
        p for p in DEFAULT_S1_OUTPUT_DIR.rglob("*") if p.is_file() and p.suffix.lower() in (".md", ".json", ".jsonl")
    ]
    leaks: list[str] = []
    for fp in targets:
        text = fp.read_text(encoding="utf-8")
        for pat in banned:
            if pat.lower() in text.lower():
                leaks.append(f"{fp.name} matched {pat!r}")
    assert not leaks, f"Local absolute path leak(s) found: {leaks}"

    # Sanity check golden whitelist count & memory integrity untouched
    wl_data = json.loads(DEFAULT_PARTS_PATH.read_text(encoding="utf-8"))
    assert len(wl_data["opamps"]) == 12
    assert (PROJECT_ROOT / "memory" / "lessons_learned.json").exists()
