"""Phase 11C (S2) regression suite: Capacitive-Load Middlebrook Loop Stability, Small-Signal Step Cross-Check, Joint R_iso + ADC Kickback Optimization, and SPICE Model Provenance."""

from __future__ import annotations

from dataclasses import replace
import hashlib
import json
from pathlib import Path

from engine.adc_driver_loop import ADC_PRESETS, design_and_verify_adc_kickback
from engine.calc_afe import DEFAULT_PARTS_PATH, PROJECT_ROOT, load_parts_catalog
from engine.mcp_schema_linter import lint_mcp_tool_schemas
from engine.mcp_server import handle_jsonrpc_message, list_tool_descriptors
from engine.stability_analyzer import (
    DEFAULT_PROVENANCE_PATH,
    DEFAULT_S2_PLOT_PNG,
    DEFAULT_S2_REPORT_JSON,
    evaluate_capacitive_stability,
    load_spice_model_provenance,
    synthesize_optimal_r_iso,
)

PHASE11C_FILES = (
    DEFAULT_PROVENANCE_PATH,
    PROJECT_ROOT / "engine" / "stability_analyzer.py",
    PROJECT_ROOT / "engine" / "adc_driver_loop.py",
    PROJECT_ROOT / "engine" / "mcp_server.py",
    PROJECT_ROOT / "models" / "opamp_models.lib",
    DEFAULT_S2_REPORT_JSON,
    Path(__file__).resolve(),
)


def _sha256_bytes(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def test_capacitive_load_degrades_phase_margin_and_triggers_step_ringing(tmp_path: Path) -> None:
    """Direct nF capacitive load on unity-gain MCP6002 & calibrated micro-power OPA2333 must expose PM < 45 deg + step ringing."""
    r_mcp = evaluate_capacitive_stability(
        opamp="MCP6002",
        c_load_f=10e-9,
        r_iso_ohm=0.0,
        vcc_v=5.0,
        work_dir=tmp_path / "mcp_10nf",
    )
    assert r_mcp["stability_pass"] is False
    assert r_mcp["phase_margin_deg"] is not None and r_mcp["phase_margin_deg"] < 30.0
    assert r_mcp["step_overshoot_pct"] > 35.0
    assert r_mcp["ringing_cycles"] >= 1.5
    assert r_mcp["cross_check_consistent"] is True

    # Calibrated micro-power OPA2333 (Ro=360 ohm) also degrades sharply under 4.7 nF direct load
    r_opa = evaluate_capacitive_stability(
        opamp="OPA2333",
        c_load_f=4.7e-9,
        r_iso_ohm=0.0,
        vcc_v=5.0,
        work_dir=tmp_path / "opa2333_4n7",
    )
    assert r_opa["stability_pass"] is False
    assert r_opa["phase_margin_deg"] is not None and r_opa["phase_margin_deg"] < 40.0
    assert r_opa["step_overshoot_pct"] > 25.0
    assert r_opa["cross_check_consistent"] is True


def test_r_iso_auto_compensation_restores_pm_and_damps_step_overshoot(tmp_path: Path) -> None:
    """Verify synthesize_optimal_r_iso inserts E24 R_iso restoring PM >= 45 deg, damping overshoot, and rendering Bode+Step artifacts."""
    out_json = tmp_path / "s2_report.json"
    out_png = tmp_path / "s2_plot.png"
    rep = synthesize_optimal_r_iso(
        opamp="MCP6002",
        c_load_f=10e-9,
        vcc_v=5.0,
        work_dir=tmp_path / "riso_work",
        out_json=out_json,
        out_png=out_png,
    )
    assert rep["status"] == "PASS"
    assert rep["improvement"]["before_unstable_pm_lt_45"] is True
    assert rep["improvement"]["after_stable_pm_ge_45"] is True
    assert rep["before_unisolated"]["phase_margin_deg"] < 30.0
    assert rep["after_r_iso_compensated"]["phase_margin_deg"] >= 50.0
    assert rep["after_r_iso_compensated"]["step_overshoot_pct"] < 15.0
    assert rep["after_r_iso_compensated"]["step_overshoot_pct"] < rep["before_unisolated"]["step_overshoot_pct"] * 0.35
    assert rep["improvement"]["cross_check_consistent"] is True
    assert out_json.exists() and out_png.exists() and out_png.stat().st_size > 20_000


def test_ac_pm_vs_transient_overshoot_monotonic_consistency(tmp_path: Path) -> None:
    """Sweeping increasing R_iso on MCP6002 + 10 nF MUST monotonically increase AC phase margin and decrease transient overshoot."""
    r_values = (0.0, 15.0, 47.0, 100.0)
    pms: list[float] = []
    overshoots: list[float] = []
    for r_val in r_values:
        res = evaluate_capacitive_stability(
            opamp="MCP6002",
            c_load_f=10e-9,
            r_iso_ohm=r_val,
            vcc_v=5.0,
            work_dir=tmp_path / f"sweep_r{int(r_val)}",
        )
        assert res["cross_check_consistent"] is True
        assert res["phase_margin_deg"] is not None
        pms.append(float(res["phase_margin_deg"]))
        overshoots.append(float(res["step_overshoot_pct"]))

    assert pms[0] < pms[1] < pms[2] < pms[3], f"Expected strictly increasing PM across R_iso={r_values}, got {pms}"
    assert overshoots[0] > overshoots[1] > overshoots[2] > overshoots[3], (
        f"Expected strictly decreasing step overshoot across R_iso={r_values}, got {overshoots}"
    )


def test_joint_r_iso_and_adc_kickback_dual_objective_optimization(tmp_path: Path) -> None:
    """Verify ADC driver joint optimization simultaneously satisfies < 0.5 LSB settling AND hold-phase PM >= 45 deg."""
    # 1. Standard MCP6002 on 12-bit 1MSPS SAR ADC
    rep_mcp = design_and_verify_adc_kickback(
        ADC_PRESETS["mcu_sar_12bit_1msps"],
        work_dir=tmp_path / "joint_mcp",
    )
    assert rep_mcp["status"] == "PASS"
    assert rep_mcp["rc_buffered_solution"]["settled_pass"] is True
    assert rep_mcp["rc_buffered_solution"]["settling_error_lsb"] < 0.5
    stab_mcp = rep_mcp["stability_summary"]
    assert stab_mcp["stability_pass"] is True
    assert stab_mcp["phase_margin_deg"] >= 45.0
    assert stab_mcp["unisolated_cap_pm_deg"] < 45.0
    assert rep_mcp["model_provenance"]["confidence_tier"] == "calibrated_datasheet_behavioral"

    # 2. Domestic zero-drift proxy GS8552 on 12-bit SAR ADC -> must converge AND surface proxy_degraded_confidence!
    spec_gs = replace(ADC_PRESETS["mcu_sar_12bit_1msps"], opamp="GS8552")
    rep_gs = design_and_verify_adc_kickback(spec_gs, work_dir=tmp_path / "joint_gs")
    assert rep_gs["status"] == "PASS"
    assert rep_gs["rc_buffered_solution"]["settling_error_lsb"] < 0.5
    assert rep_gs["stability_summary"]["stability_pass"] is True
    assert rep_gs["stability_summary"]["phase_margin_deg"] >= 45.0
    assert rep_gs["model_provenance"]["confidence_tier"] == "proxy_degraded_confidence"
    assert rep_gs["model_provenance"]["bench_verification_required"] is True


def test_spice_model_provenance_coverage_and_honest_proxy_degradation() -> None:
    """Verify spice_model_provenance.json covers all 22 active SPICE parts and honestly degrades domestic proxies & INAs."""
    cat = load_parts_catalog(DEFAULT_PARTS_PATH)
    prov_reg = load_spice_model_provenance(DEFAULT_PROVENANCE_PATH)
    models = prov_reg["models"]

    expected_active: dict[str, str] = {}
    for grp in ("opamps", "instrumentation_amps", "current_sense_amps", "power_inverters", "references_and_protection"):
        for pk, info in (cat.get(grp) or {}).items():
            if isinstance(info, dict) and info.get("spice_subckt"):
                expected_active[pk] = str(info["spice_subckt"])

    assert len(expected_active) == 22
    for pk, subckt in expected_active.items():
        assert pk in models, f"Missing active SPICE part {pk} in configs/spice_model_provenance.json"
        assert models[pk]["spice_subckt"] == subckt
        assert models[pk]["model_source"] == "datasheet_behavioral_proxy"

    # Domestic proxy op-amps MUST carry degraded confidence + mandatory bench verification
    for dom in ("GS8552", "TP5552", "COS722"):
        assert models[dom]["confidence_tier"] == "proxy_degraded_confidence"
        assert models[dom]["bench_verification_required"] is True

    # INAs / CSA / TL431 MUST honestly report output_cl_loop_modeled = False
    for non_loop in ("INA333", "AD620", "INA128", "INA199B1", "TL431"):
        assert models[non_loop]["modeled_effects"]["output_cl_loop_modeled"] is False
        assert models[non_loop]["confidence_tier"] == "proxy_degraded_confidence"

    # Calibrated Ro values match models/opamp_models.lib
    lib_text = (PROJECT_ROOT / "models" / "opamp_models.lib").read_text(encoding="utf-8")
    assert "Rout n_cl out 360" in lib_text
    assert models["OPA2333"]["modeled_effects"]["open_loop_ro_ohm"] == 360.0
    assert models["OPA2188"]["modeled_effects"]["open_loop_ro_ohm"] == 100.0


def test_phase11c_mcp_compatibility_zero_leaks_and_zero_pollution(tmp_path: Path) -> None:
    """Assert 14 frozen MCP tools (0 Schema errors), #12/#4 stability+provenance enrichment, 0 path leaks & 0 state pollution."""
    mem_sha_before = _sha256_bytes(PROJECT_ROOT / "memory" / "lessons_learned.json")
    wl_sha_before = _sha256_bytes(DEFAULT_PARTS_PATH)

    descriptors = list_tool_descriptors()
    assert len(descriptors) == 14
    lint_rep = lint_mcp_tool_schemas(descriptors, enforce_frozen_count=14)
    assert lint_rep["error_count"] == 0
    assert lint_rep["warning_count"] == 0

    # #12 design_adc_kickback_filter with domestic proxy op-amp GS8552
    r12 = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 12,
            "method": "tools/call",
            "params": {
                "name": "design_adc_kickback_filter",
                "arguments": {"adc_preset": "mcu_sar_12bit_1msps", "opamp": "GS8552", "output_dir": str(tmp_path / "mcp12")},
            },
        }
    )
    assert r12 is not None and "error" not in r12
    txt12 = r12["result"]["content"][0]["text"]
    assert len(txt12) < 3200
    d12 = json.loads(txt12)
    assert d12["status"] == "PASS"
    assert d12["stability_summary"]["stability_pass"] is True
    assert d12["stability_summary"]["phase_margin_deg"] >= 45.0
    assert d12["model_provenance"]["confidence_tier"] == "proxy_degraded_confidence"
    assert d12["model_provenance"]["bench_verification_required"] is True

    # #4 simulate_and_heal_afe standard_afe surfaces model_provenance
    r4 = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "simulate_and_heal_afe",
                "arguments": {
                    "topology": "standard_afe",
                    "spec": {"vcc_v": 5.0, "vin_pp_v": 0.084, "target_gain_vv": 50.0, "target_fc_hz": 1000.0, "opamp": "MCP6002"},
                    "max_iters": 2,
                    "use_memory": False,
                    "memory_path": str(tmp_path / "iso_mem.json"),
                    "output_dir": str(tmp_path / "mcp4"),
                },
            },
        }
    )
    assert r4 is not None and "error" not in r4
    d4 = json.loads(r4["result"]["content"][0]["text"])
    assert d4["status"] == "PASS"
    assert d4["model_provenance"]["part_name"] == "MCP6002"
    assert d4["model_provenance"]["model_source"] == "datasheet_behavioral_proxy"

    # Standard S2 deliverables exist & zero local path leaks
    assert DEFAULT_S2_REPORT_JSON.exists()
    assert DEFAULT_S2_PLOT_PNG.exists() and DEFAULT_S2_PLOT_PNG.stat().st_size > 20_000
    banned = ("C:/" + "Users/", "C:\\" + "Users\\", "Program" + "Data", "file:" + "///")
    leaks: list[str] = []
    for fp in PHASE11C_FILES:
        content = fp.read_text(encoding="utf-8")
        for pat in banned:
            if pat.lower() in content.lower():
                leaks.append(f"{fp.name} matched {pat!r}")
    assert not leaks, f"Local absolute path leak(s): {leaks}"

    assert _sha256_bytes(PROJECT_ROOT / "memory" / "lessons_learned.json") == mem_sha_before
    assert _sha256_bytes(DEFAULT_PARTS_PATH) == wl_sha_before
