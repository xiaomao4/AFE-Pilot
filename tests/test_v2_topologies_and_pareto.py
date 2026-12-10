"""Phase 2 v2.0 verification tests: fuzzy spec parser, 3 new analog topologies, and Pareto explorer."""

from __future__ import annotations

import json
from pathlib import Path

from engine.calc_afe import AFESpec, PROJECT_ROOT, load_parts_catalog
from engine.pareto_explorer import (
    DEFAULT_PARETO_JSON,
    DEFAULT_PARETO_MD,
    DEFAULT_PARETO_PNG,
    explore_pareto_branches,
    filter_eligible_opamps,
)
from engine.spec_parser import parse_fuzzy_requirement
from engine.topologies import (
    INASpec,
    Notch50HzSpec,
    TIASpec,
    design_and_sim_ina_afe,
    design_and_sim_notch_50hz,
    design_and_sim_tia_afe,
)


def test_spec_parser_bridge_photodiode_and_biopotential() -> None:
    # 1. Wheatstone bridge weak differential signal (mostly unspecified -> must ask follow-up questions)
    r1 = parse_fuzzy_requirement("帮我设计一个测电桥微弱差分信号的模拟前端")
    assert r1["recommended_topology"] == "ina_afe"
    assert r1["needs_clarification"] is True
    assert {"vcc_v", "vin_pp_v", "target_fc_hz", "enable_notch_50hz", "enable_adc_ads1115"}.issubset(
        set(r1["missing_boundaries"])
    )
    assert len(r1["clarification_questions"]) >= 4
    assert r1["resolved_spec"]["vcc_v"] == 5.0

    # 2. Photodiode photocurrent TIA with partial explicit constraints
    r2 = parse_fuzzy_requirement("光电二极管微弱光电流检测，最大10uA，5V单电源供电")
    assert r2["recommended_topology"] == "tia_afe"
    assert r2["extracted_specs"]["vcc_v"] == 5.0
    assert abs(r2["extracted_specs"]["iin_max_a"] - 10e-6) < 1e-12
    assert "vcc_v" not in r2["missing_boundaries"]
    assert "iin_max_a" not in r2["missing_boundaries"]
    assert "target_fc_hz" in r2["missing_boundaries"]

    # 3. 50Hz-notched biopotential frontend with ADC output
    r3 = parse_fuzzy_requirement("带50Hz工频抑制的生物电前端，需要ADS1115 I2C输出")
    assert r3["recommended_topology"] == "notch_50hz"
    assert r3["extracted_specs"]["enable_notch_50hz"] is True
    assert r3["extracted_specs"]["enable_adc_ads1115"] is True
    assert "vcc_v" in r3["missing_boundaries"]


def test_topology_ina_afe_real_ngspice_and_pin_decoupling() -> None:
    res = design_and_sim_ina_afe(
        INASpec(
            vin_diff_pp_v=0.020,
            target_gain_vv=100.0,
            vcc_v=5.0,
            target_vref_v=2.5,
            target_fc_hz=200.0,
            f_test_hz=20.0,
            use_ref3025=True,
            enable_lpf=True,
        )
    )
    assert res["status"] == "PASS", f"ina_afe failed: {res['fail_reasons']}"
    m = res["sim_metrics"]
    assert abs(m["dc_vout_v"] - 2.5) < 0.02
    assert abs(m["gain_err_vs_nominal_pct"]) < 2.0
    assert m["clipping_detected"] is False
    assert m["thd_pct"] < 0.5
    assert m["snr_db"] > 65.0

    # Verify strict logical SPICE port <-> physical JLCEDA pin_map decoupling
    pm = res["pin_mapping"]
    assert pm["lcsc_part_id"] == "C19450"
    assert pm["spice_port_order"] == ["inp", "inn", "rg1", "rg2", "vcc", "vee", "ref", "out"]
    l2p = pm["logical_to_physical_pin"]
    assert l2p["inp"]["pin_number"] == "3"
    assert l2p["inn"]["pin_number"] == "2"
    assert l2p["rg1"]["pin_number"] == "1"
    assert l2p["rg2"]["pin_number"] == "8"
    assert l2p["vcc"]["pin_number"] == "7"
    assert l2p["vee"]["pin_number"] == "4"
    assert l2p["ref"]["pin_number"] == "5"
    assert l2p["out"]["pin_number"] == "6"


def test_topology_tia_afe_stability_and_undercompensated_peaking_detection() -> None:
    # 1. Properly phase-compensated TIA -> flat passband, peaking <= 2 dB, PASS
    res_ok = design_and_sim_tia_afe(
        TIASpec(
            iin_max_a=20e-6,
            target_rf_ohm=100_000.0,
            c_pd_f=20e-12,
            vcc_v=5.0,
            vbias_v=0.25,
            opamp="OPA2376",
        )
    )
    assert res_ok["status"] == "PASS", f"tia_afe failed: {res_ok['fail_reasons']}"
    m_ok = res_ok["sim_metrics"]
    assert m_ok["stable"] is True
    assert m_ok["peaking_db"] <= 2.0
    assert abs(m_ok["zt_err_pct"]) < 2.0
    assert m_ok["clipping_detected"] is False

    # 2. Deliberately under-compensated TIA (large C_pd=200pF + tiny Cf=0.5pF on 1MHz opamp) -> catches peaking!
    res_peak = design_and_sim_tia_afe(
        TIASpec(
            iin_max_a=20e-6,
            target_rf_ohm=100_000.0,
            c_pd_f=200e-12,
            vcc_v=5.0,
            vbias_v=0.25,
            opamp="MCP6002",
            cf_override_f=0.5e-12,
        )
    )
    assert res_peak["sim_metrics"]["peaking_db"] > 2.0
    assert res_peak["sim_metrics"]["stable"] is False
    assert res_peak["status"] == "FAIL"


def test_topology_notch_50hz_real_ngspice_depth_and_flatness() -> None:
    res = design_and_sim_notch_50hz(
        Notch50HzSpec(
            f_notch_hz=50.0,
            notch_q=4.0,
            vcc_v=5.0,
            target_vbias_v=2.5,
            vin_pp_v=1.0,
            opamp="MCP6002",
        )
    )
    assert res["status"] == "PASS", f"notch_50hz failed: {res['fail_reasons']}"
    m = res["sim_metrics"]
    assert abs(m["dc_vout_v"] - 2.5) < 0.02
    assert m["notch_depth_50hz_db"] >= 20.0
    assert m["tran_50hz_rejection_db"] >= 20.0
    assert abs(m["passband_gain_10hz_db"]) < 0.5
    assert abs(m["passband_gain_300hz_db"]) < 0.5


def test_pareto_explorer_supply_filter_and_3branch_e2e() -> None:
    catalog = load_parts_catalog()

    # 1. Supply-rail hard constraint filtering
    elig_5v, excl_5v = filter_eligible_opamps(5.0, catalog)
    assert "NE5532" not in elig_5v
    assert any(e["part_name"] == "NE5532" for e in excl_5v)
    assert {"LM358", "MCP6002", "OPA2333", "OPA2376"}.issubset(set(elig_5v.keys()))

    elig_3v3, excl_3v3 = filter_eligible_opamps(3.3, catalog)
    assert "NE5532" not in elig_3v3
    assert any(e["part_name"] == "NE5532" for e in excl_3v3)

    elig_12v, excl_12v = filter_eligible_opamps(12.0, catalog)
    assert "NE5532" in elig_12v and "LM358" in elig_12v
    assert "MCP6002" not in elig_12v

    # 2. Full 3-branch real ngspice + Monte Carlo Pareto exploration
    spec = AFESpec(
        vin_pp_v=0.060,
        f_sig_min_hz=10.0,
        f_sig_max_hz=500.0,
        target_gain_vv=50.0,
        target_fc_hz=1000.0,
        vcc_v=5.0,
        target_vbias_v=2.5,
        f_test_hz=100.0,
    )
    report = explore_pareto_branches(
        spec,
        mc_trials=50,
        work_root=PROJECT_ROOT / "workspace" / "pareto",
        out_json=DEFAULT_PARETO_JSON,
        out_md=DEFAULT_PARETO_MD,
        out_png=DEFAULT_PARETO_PNG,
        seed=42,
    )

    assert len(report["branches"]) == 3
    assert any(e["part_name"] == "NE5532" for e in report["excluded_opamps"])

    by_id = {b["branch_id"]: b for b in report["branches"]}
    b1 = by_id["branch_1_low_cost"]
    b2 = by_id["branch_2_balanced"]
    b3 = by_id["branch_3_precision_low_noise"]

    assert b1["opamp"] == "LM358"
    assert b1["clipping_detected"] is True
    assert b1["pareto_status"] == "ELIMINATED"

    assert b2["opamp"] == "MCP6002"
    assert b2["sim_pass"] is True and b2["clipping_detected"] is False
    assert b2["monte_carlo"]["joint_yield_pct"] >= 95.0
    assert b2["pareto_status"] == "PARETO_OPTIMAL"

    assert b3["opamp"] == "OPA2376"
    assert b3["sim_pass"] is True and b3["clipping_detected"] is False
    assert b3["use_ref3025"] is True
    assert b3["metrics"]["snr_db"] > b2["metrics"]["snr_db"] + 4.0
    assert b3["bom"]["total_board_cny"] > b2["bom"]["total_board_cny"] > b1["bom"]["total_board_cny"]
    assert b3["pareto_status"] == "PARETO_OPTIMAL"

    assert report["recommendation"]["recommended_branch_id"] == "branch_2_balanced"

    # Artifacts exist and are valid
    assert DEFAULT_PARETO_JSON.exists() and DEFAULT_PARETO_JSON.stat().st_size > 500
    assert DEFAULT_PARETO_MD.exists() and DEFAULT_PARETO_MD.stat().st_size > 300
    assert DEFAULT_PARETO_PNG.exists() and DEFAULT_PARETO_PNG.stat().st_size > 20_000
    parsed = json.loads(DEFAULT_PARETO_JSON.read_text(encoding="utf-8"))
    assert parsed["recommendation"]["recommended_opamp"] == "MCP6002"
