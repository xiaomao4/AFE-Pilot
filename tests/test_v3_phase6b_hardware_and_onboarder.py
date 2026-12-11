"""Phase 6B regression tests: v4.0.0 hardware whitelist, physical SPICE models, JLCPCB SMT setup fee model,
domestic-alt Pareto branch, dynamic part onboarder (4-gate pipeline), and 9th MCP tool `onboard_custom_part`."""

from __future__ import annotations

import json
import math
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

import numpy as np
import pytest

from engine.calc_afe import AFESpec, DEFAULT_PARTS_PATH, load_parts_catalog
from engine.pareto_explorer import compute_smt_setup_cost, explore_pareto_branches
from engine.part_onboarder import onboard_part
from engine.run_sim import ERROR_PATTERNS, resolve_ngspice

PROJECT_ROOT = Path(__file__).resolve().parent.parent
MODELS_DIR = PROJECT_ROOT / "models"


def _run_ngspice_cir(cir_text: str, work_dir: Path, name: str) -> tuple[str, Path]:
    cir_path = (work_dir / f"{name}.cir").resolve()
    cir_path.write_text(cir_text, encoding="utf-8")
    proc = subprocess.run(
        [resolve_ngspice(), "-b", cir_path.name],
        cwd=str(work_dir),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30.0,
    )
    combined = proc.stdout + "\n" + proc.stderr
    assert proc.returncode == 0, f"ngspice failed for {name}: rc={proc.returncode}\n{combined[-800:]}"
    for pat in ERROR_PATTERNS:
        assert pat.search(combined) is None, f"ngspice error pattern {pat.pattern} in {name}:\n{combined[-800:]}"
    return combined, cir_path


def test_v4_whitelist_schema_and_all_new_parts_pin_maps() -> None:
    """Verify configs/jlc_basic_parts.json v4.0.0 schema, 16 newly verified CLI parts, SMT model, and iron-law pin_maps."""
    cfg = load_parts_catalog(DEFAULT_PARTS_PATH)
    assert cfg["metadata"]["version"] == "4.0.0"

    smt = cfg["smt_cost_model"]
    assert smt["basic_part_setup_fee_cny"] == 0.0
    assert smt["extended_part_setup_fee_cny"] == 20.0

    # All 12 dual op-amps present with jlc_part_type & dynamic sub_part_name
    expected_new_opamps = {
        "GS8552": ("C157716", "extended", ".1", ".2"),
        "TP5552": ("C139523", "extended", ".1", ".2"),
        "COS722": ("C693063", "extended", ".1", ".1"),
        "LM358_BASIC": ("C7950", "basic", ".1", ".1"),
        "OPA2350": ("C55904", "extended", ".2", ".1"),  # Swapped sub-parts verified via live CLI!
        "TL072": ("C6962", "extended", ".1", ".2"),
        "OPA2188": ("C17271", "extended", ".1", ".2"),
    }
    for key, (lcsc, jtype, sp_a, sp_b) in expected_new_opamps.items():
        op = cfg["opamps"][key]
        wl = cfg["jlc_whitelist"]["opamps"][key]
        assert op["jlc_part"]["lcsc_part_id"] == lcsc
        assert op["jlc_part_type"] == jtype
        assert wl["lcsc_part_id"] == lcsc
        assert wl["jlc_part_type"] == jtype
        assert wl["pin_map"]["channel_a"]["sub_part_name"].endswith(sp_a)
        assert wl["pin_map"]["channel_b"]["sub_part_name"].endswith(sp_b)
        assert op["vcc_min_v"] < op["vcc_max_v"]
        assert op["gbw_hz"] > 0 and op["noise_nv_rt_hz"] > 0

    # TL072 supply constraint >= 7V (must be filtered on 5V)
    assert cfg["opamps"]["TL072"]["vcc_min_v"] >= 7.0

    # HV INAs (8-pin decoupled pin_map)
    for key, lcsc in (("AD620", "C9675"), ("INA128", "C22233")):
        assert cfg["instrumentation_amps"][key]["jlc_part"]["lcsc_part_id"] == lcsc
        pm = cfg["jlc_whitelist"]["instrumentation_amps"][key]["pin_map"]
        assert len(pm) >= 8
        assert {"in_pos", "in_neg", "rg1", "rg2", "vcc", "vee", "ref", "out"}.issubset(pm.keys())

    # Current-sense amp INA199B1 (6-pin)
    csa = cfg["current_sense_amps"]["INA199B1"]
    assert csa["jlc_part"]["lcsc_part_id"] == "C398920"
    assert csa["fixed_gain_vv"] == 50.0
    assert len(cfg["jlc_whitelist"]["current_sense_amps"]["INA199B1"]["pin_map"]) >= 6

    # Single-symbol 8-pin dual op-amps must explicitly carry is_single_symbol_dual_opamp=True
    for s_key in ("COS722", "LM358_BASIC"):
        assert cfg["opamps"][s_key]["is_single_symbol_dual_opamp"] is True
        assert cfg["jlc_whitelist"]["opamps"][s_key]["is_single_symbol_dual_opamp"] is True

    # Negative charge pump TPS60403 (5-pin, explicit vcc_min_v/vcc_max_v = 1.6..5.5V)
    inv = cfg["power_inverters"]["TPS60403"]
    assert inv["jlc_part"]["lcsc_part_id"] == "C11338"
    assert inv["vcc_min_v"] == 1.6 and inv["vcc_max_v"] == 5.5
    assert len(cfg["jlc_whitelist"]["power_inverters"]["TPS60403"]["pin_map"]) >= 5

    # ESD/TVS arrays (6-pin)
    for key, lcsc in (("USBLC6_2SC6", "C7519"), ("SRV05_4", "C85364")):
        assert cfg["references_and_protection"][key]["jlc_part"]["lcsc_part_id"] == lcsc

    # 0603 compact passives + 0.1% thin film has NO fabricated C-ID
    passives_wl = cfg["jlc_whitelist"]["passives"]
    assert passives_wl["resistor_0603_1pct_template"]["lcsc_part_id"] == "C25804"
    assert passives_wl["resistor_0603_1pct_template"]["jlc_part_type"] == "basic"
    assert passives_wl["capacitor_0603_x7r_100nf_template"]["lcsc_part_id"] == "C14663"
    assert passives_wl["capacitor_0603_x7r_100nf_template"]["jlc_part_type"] == "basic"
    assert passives_wl["capacitor_0603_c0g_10nf_template"]["lcsc_part_id"] == "C82282"
    thin_film = cfg["resistors"]["grade_tiers"]["0.1pct_thin_film"]
    assert "lcsc_part_id" not in thin_film
    assert thin_film["onboard_via"] == "engine/part_onboarder.py"


@pytest.mark.parametrize(
    "opamp_key,vcc_v",
    [
        ("GS8552", 5.0),
        ("TP5552", 5.0),
        ("COS722", 5.0),
        ("LM358_BASIC", 5.0),
        ("OPA2350", 5.0),
        ("TL072", 15.0),
        ("OPA2188", 12.0),
    ],
)
def test_v4_new_opamps_spice_smoke(opamp_key: str, vcc_v: float, tmp_path: Path) -> None:
    """Real ngspice-47 .op + .ac + .noise + overdriven rail-clamp smoke test for all 7 newly added op-amps."""
    cfg = load_parts_catalog(DEFAULT_PARTS_PATH)
    op = cfg["opamps"][opamp_key]
    subckt = op["spice_subckt"]
    vbias = vcc_v * 0.5
    voh_exp = vcc_v - op["voh_drop_v"]
    vol_exp = op["vol_offset_v"]
    ac_dat = (tmp_path / f"{opamp_key}_ac.dat").resolve()
    tr_dat = (tmp_path / f"{opamp_key}_tr.dat").resolve()
    lib_path = (MODELS_DIR / "opamp_models.lib").resolve()

    cir = (
        f"* Phase 6B Op-Amp Smoke: {opamp_key}\n"
        f".include \"{lib_path.as_posix()}\"\n"
        f"Vcc vcc 0 DC {vcc_v}\n"
        f"Vbias vbias 0 DC {vbias}\n"
        f"Vin vin vbias DC 0 AC 1 SIN(0 {vcc_v * 0.3:.3f} 100)\n"
        f"X1 vin inv vcc 0 vout {subckt}\n"
        f"R1 inv vbias 1k\n"
        f"Rf vout inv 9k\n"
        f"Rload vout vbias 100k\n"
        f".control\n"
        f"set wr_vecnames\n"
        f"set wr_singlescale\n"
        f"op\n"
        f"print v(vout)\n"
        f"ac dec 25 10 50Meg\n"
        f"wrdata {ac_dat.name} vm(vout)\n"
        f"noise v(vout) Vin dec 20 10 100k\n"
        f"setplot noise2\n"
        f"print onoise_total\n"
        f"tran 50u 25m 5m\n"
        f"wrdata {tr_dat.name} v(vout)\n"
        f"quit 0\n"
        f".endc\n"
        f".end\n"
    )
    out, _ = _run_ngspice_cir(cir, tmp_path, f"smoke_{opamp_key}")

    m_op = re.search(r"v\(vout\)\s*=\s*([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)", out)
    assert m_op is not None
    assert abs(float(m_op.group(1)) - vbias) < 0.05

    m_ns = re.search(r"onoise_total\s*=\s*([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)", out)
    assert m_ns is not None
    assert float(m_ns.group(1)) > 0.0

    ac_arr = np.loadtxt(ac_dat, skiprows=1)
    gain_10hz = float(ac_arr[0, 1])
    assert abs(gain_10hz - 10.0) / 10.0 < 0.03, f"{opamp_key} passband gain={gain_10hz}"
    assert float(ac_arr[-1, 1]) < gain_10hz * 0.707, f"{opamp_key} missing high-freq GBW roll-off"

    tr_arr = np.loadtxt(tr_dat, skiprows=1)
    vmax = float(np.max(tr_arr[:, 1]))
    vmin = float(np.min(tr_arr[:, 1]))
    assert abs(vmax - voh_exp) < 0.25, f"{opamp_key} VOH clamp={vmax:.3f} vs {voh_exp:.3f}"
    assert abs(vmin - vol_exp) < 0.25, f"{opamp_key} VOL clamp={vmin:.3f} vs {vol_exp:.3f}"


def test_v4_new_ina_current_sense_charge_pump_and_esd_spice_smoke(tmp_path: Path) -> None:
    """Real ngspice-47 verification of AD620_AFE, INA128_AFE, INA199B1_AFE, TPS60403_AFE, and ESD_CLAMP_5V."""
    ina_lib = (MODELS_DIR / "ina_models.lib").resolve()
    aux_lib = (MODELS_DIR / "afe_aux_models.lib").resolve()

    # 1. AD620_AFE (G = 1 + 49.4k / 4.94k = 11) and INA128_AFE (G = 1 + 50k / 5k = 11) on 15V
    for subckt, rg in (("AD620_AFE", "4.94k"), ("INA128_AFE", "5k")):
        ac_dat = (tmp_path / f"{subckt}_ac.dat").resolve()
        cir = (
            f".include \"{ina_lib.as_posix()}\"\n"
            f"Vcc vcc 0 DC 15\n"
            f"Vref vref 0 DC 7.5\n"
            f"Vin inp vref DC 0 AC 1\n"
            f"X1 inp vref rg1 rg2 vcc 0 vref vout {subckt}\n"
            f"Rg rg1 rg2 {rg}\n"
            f"Rload vout vref 100k\n"
            f".control\n"
            f"set wr_vecnames\nset wr_singlescale\n"
            f"ac dec 20 10 1Meg\n"
            f"wrdata {ac_dat.name} vm(vout)\n"
            f"noise v(vout) Vin dec 10 10 10k\n"
            f"setplot noise2\nprint onoise_total\n"
            f"quit 0\n.endc\n.end\n"
        )
        out, _ = _run_ngspice_cir(cir, tmp_path, f"smoke_{subckt}")
        ac_arr = np.loadtxt(ac_dat, skiprows=1)
        assert abs(float(ac_arr[0, 1]) - 11.0) / 11.0 < 0.03
        m_ns = re.search(r"onoise_total\s*=\s*([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)", out)
        assert m_ns is not None and float(m_ns.group(1)) > 0.0

    # 2. INA199B1_AFE (fixed 50 V/V shunt amp)
    csa_ac = (tmp_path / "ina199_ac.dat").resolve()
    cir_csa = (
        f".include \"{ina_lib.as_posix()}\"\n"
        f"Vcc vcc 0 DC 5\n"
        f"Vcm vcm 0 DC 12\n"
        f"Vshunt inp vcm DC 0.02 AC 1\n"
        f"Vref vref 0 DC 1.0\n"
        f"X1 inp vcm vcc 0 vref vout INA199B1_AFE\n"
        f"Rload vout 0 100k\n"
        f".control\nset wr_vecnames\nset wr_singlescale\n"
        f"op\nprint v(vout)\n"
        f"ac dec 20 10 1Meg\nwrdata {csa_ac.name} vm(vout)\n"
        f"quit 0\n.endc\n.end\n"
    )
    out_csa, _ = _run_ngspice_cir(cir_csa, tmp_path, "smoke_ina199")
    m_vout = re.search(r"v\(vout\)\s*=\s*([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)", out_csa)
    # 50 * 0.02V + 1.0V ref = 2.0V
    assert m_vout is not None and abs(float(m_vout.group(1)) - 2.0) < 0.05
    csa_arr = np.loadtxt(csa_ac, skiprows=1)
    assert abs(float(csa_arr[0, 1]) - 50.0) / 50.0 < 0.02

    # 3. TPS60403_AFE (+5V -> ~-4.96V under 2k load) & ESD_CLAMP_5V (clamps +12V surge, transparent at 2.5V)
    cir_aux = (
        f".include \"{aux_lib.as_posix()}\"\n"
        f"Vin vcc 0 DC 5.0\n"
        f"Xcp vcc 0 vneg TPS60403_AFE\n"
        f"Rcp_load vneg 0 2k\n"
        f"Vnorm n_norm_src 0 DC 2.5\n"
        f"Rnorm n_norm_src io_norm 1k\n"
        f"Xesd1 io_norm vcc 0 ESD_CLAMP_5V\n"
        f"Vsurge n_surge_src 0 DC 12.0\n"
        f"Rsurge n_surge_src io_surge 1k\n"
        f"Xesd2 io_surge vcc 0 ESD_CLAMP_5V\n"
        f".control\nop\nprint v(vneg) v(io_norm) v(io_surge)\nquit 0\n.endc\n.end\n"
    )
    out_aux, _ = _run_ngspice_cir(cir_aux, tmp_path, "smoke_aux")
    m_neg = re.search(r"v\(vneg\)\s*=\s*([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)", out_aux)
    m_norm = re.search(r"v\(io_norm\)\s*=\s*([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)", out_aux)
    m_surge = re.search(r"v\(io_surge\)\s*=\s*([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)", out_aux)
    assert m_neg is not None and -5.05 < float(m_neg.group(1)) < -4.7
    assert m_norm is not None and abs(float(m_norm.group(1)) - 2.5) < 0.02
    assert m_surge is not None and 5.3 < float(m_surge.group(1)) < 6.2


def test_pareto_smt_setup_fee_model_and_domestic_alt_branch(tmp_path: Path) -> None:
    """Verify JLCPCB SMT extended-part setup fee math (Qty=5 vs 100) and 4-branch domestic RRIO Pareto convergence."""
    cfg = load_parts_catalog(DEFAULT_PARTS_PATH)
    # Unit check on compute_smt_setup_cost
    sample_passives = {
        "R1": {"kind": "R", "value": 10000.0},
        "R2": {"kind": "R", "value": 47000.0},
        "C1": {"kind": "C", "value": 10e-9},
    }
    sample_tols = {"R1": 1.0, "R2": 5.0, "C1": 5.0}
    smt_q5 = compute_smt_setup_cost(
        opamp_name="TP5552",
        passives=sample_passives,
        tol_map=sample_tols,
        use_ref3025=False,
        unit_bom_cny=2.0,
        catalog=cfg,
        batch_qty=5,
    )
    smt_q100 = compute_smt_setup_cost(
        opamp_name="TP5552",
        passives=sample_passives,
        tol_map=sample_tols,
        use_ref3025=False,
        unit_bom_cny=2.0,
        catalog=cfg,
        batch_qty=100,
    )
    assert smt_q5["unique_extended_parts"] >= 1
    assert math.isclose(
        smt_q5["effective_cost_qty5_cny"],
        2.0 + smt_q5["extended_setup_fee_total_cny"] / 5.0,
        rel_tol=1e-4,
    )
    assert smt_q5["effective_cost_qty5_cny"] > smt_q100["effective_cost_qty100_cny"] > 2.0

    # End-to-end 4-branch Pareto exploration with domestic RRIO alt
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
    rep = explore_pareto_branches(
        spec,
        mc_trials=20,
        work_root=tmp_path / "work",
        out_json=tmp_path / "pareto_dom.json",
        out_md=tmp_path / "pareto_dom.md",
        out_png=tmp_path / "pareto_dom.png",
        include_domestic_alt=True,
        batch_qty=5,
    )
    assert len(rep["branches"]) == 4
    excluded_names = {e["part_name"] for e in rep["excluded_opamps"]}
    assert "NE5532" in excluded_names
    assert "TL072" in excluded_names

    by_id = {b["branch_id"]: b for b in rep["branches"]}
    assert "branch_2b_domestic_alt" in by_id
    dom = by_id["branch_2b_domestic_alt"]
    bal = by_id["branch_2_balanced"]
    assert dom["opamp"] == "TP5552"
    assert dom["clipping_detected"] is False
    assert dom["bom"]["total_board_cny"] < bal["bom"]["total_board_cny"]
    assert dom["metrics"]["snr_db"] > bal["metrics"]["snr_db"]
    assert dom["bom"]["smt_cost"]["effective_cost_qty5_cny"] > dom["bom"]["smt_cost"]["effective_cost_qty100_cny"]
    assert (tmp_path / "pareto_dom.png").exists() and (tmp_path / "pareto_dom.png").stat().st_size > 20_000


def _sample_valid_opamp_spec(name: str = "TLV9062_TEST", lcsc: str = "C2061224") -> dict[str, Any]:
    return {
        "part_name": name,
        "lcsc_part_id": lcsc,
        "category": "opamp",
        "mpn": "TLV9062IDR",
        "manufacturer": "TI",
        "jlc_part_type": "extended",
        "footprint_name": "SOIC-8_L4.9-W3.9-P1.27-LS6.0-BL",
        "channels": 2,
        "vcc_min_v": 1.8,
        "vcc_max_v": 5.5,
        "voh_drop_v": 0.03,
        "vol_offset_v": 0.03,
        "gbw_hz": 10e6,
        "slew_rate_v_per_us": 6.5,
        "noise_nv_rt_hz": 10.0,
        "unit_price_cny": 1.45,
        "pin_map": {
            "power": {"vcc": "8", "gnd": "4"},
            "channel_a": {"in_p": "3", "in_n": "2", "out": "1", "sub_part_name": ".1"},
            "channel_b": {"in_p": "5", "in_n": "6", "out": "7", "sub_part_name": ".2"},
        },
    }


def test_part_onboarder_accepts_valid_and_rejects_invalid_parts_isolated(tmp_path: Path) -> None:
    """Verify 4-gate part onboarder accepts valid opamp/INA/CSA with real ngspice smoke and strictly rejects invalid specs."""
    whitelist_before = DEFAULT_PARTS_PATH.read_bytes()
    opamp_lib_before = (MODELS_DIR / "opamp_models.lib").read_bytes()

    reg_path = tmp_path / "custom_registry.json"
    lib_path = tmp_path / "custom_models.lib"

    # 1. Valid Op-Amp -> ONBOARDED
    r_op = onboard_part(
        _sample_valid_opamp_spec(),
        mode="offline",
        custom_registry_path=reg_path,
        custom_models_lib_path=lib_path,
        work_dir=tmp_path / "smoke_op",
    )
    assert r_op["status"] == "ONBOARDED"
    assert r_op["registered"] is True
    assert r_op["spice_smoke_metrics"]["gain_error_pct"] < 2.0
    assert r_op["spice_smoke_metrics"]["onoise_total_vrms"] > 0.0

    # 2. Valid INA -> ONBOARDED
    ina_spec = {
        "part_name": "AD8221_TEST",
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
    }
    r_ina = onboard_part(
        ina_spec,
        mode="offline",
        custom_registry_path=reg_path,
        custom_models_lib_path=lib_path,
        work_dir=tmp_path / "smoke_ina",
    )
    assert r_ina["status"] == "ONBOARDED"
    assert r_ina["spice_smoke_metrics"]["gain_error_pct"] < 3.0

    # 3. Valid Current-Sense Amp -> ONBOARDED
    csa_spec = {
        "part_name": "INA180A2_TEST",
        "lcsc_part_id": "C184995",
        "category": "current_sense",
        "footprint_name": "SOT-23-5",
        "vcc_min_v": 2.7,
        "vcc_max_v": 5.5,
        "voh_drop_v": 0.05,
        "vol_offset_v": 0.02,
        "gbw_hz": 210e3,
        "slew_rate_v_per_us": 2.0,
        "noise_nv_rt_hz": 40.0,
        "fixed_gain_vv": 50.0,
        "pin_map": {"out": "1", "gnd": "2", "in_p": "3", "in_n": "4", "vcc": "5", "ref": "6"},
    }
    r_csa = onboard_part(
        csa_spec,
        mode="offline",
        custom_registry_path=reg_path,
        custom_models_lib_path=lib_path,
        work_dir=tmp_path / "smoke_csa",
    )
    assert r_csa["status"] == "ONBOARDED"
    assert r_csa["spice_smoke_metrics"]["gain_error_pct"] < 2.0

    # Verify custom registry & lib contents
    reg_data = json.loads(reg_path.read_text(encoding="utf-8"))
    assert "TLV9062_TEST" in reg_data["opamps"]
    assert "AD8221_TEST" in reg_data["instrumentation_amplifiers"]
    assert "INA180A2_TEST" in reg_data["current_sense_amplifiers"]
    lib_txt = lib_path.read_text(encoding="utf-8")
    assert ".subckt TLV9062_TEST_AFE" in lib_txt
    assert ".subckt AD8221_TEST_AFE" in lib_txt
    assert ".subckt INA180A2_TEST_AFE" in lib_txt

    # 4. Five invalid specs MUST be strictly REJECTED without mutating registry
    bad_cases = [
        ("placeholder_lcsc", {**_sample_valid_opamp_spec("BAD1"), "lcsc_part_id": "C991234"}),
        ("inverted_supply", {**_sample_valid_opamp_spec("BAD2"), "vcc_min_v": 10.0, "vcc_max_v": 5.0}),
        ("impossible_rail_drop", {**_sample_valid_opamp_spec("BAD3"), "vcc_min_v": 2.0, "voh_drop_v": 1.5, "vol_offset_v": 1.0}),
        ("missing_pin_map", {k: v for k, v in _sample_valid_opamp_spec("BAD4").items() if k != "pin_map"}),
        (
            "invalid_sub_part_name",
            {
                **_sample_valid_opamp_spec("BAD5"),
                "pin_map": {
                    "power": {"vcc": "8", "gnd": "4"},
                    "channel_a": {"in_p": "3", "in_n": "2", "out": "1", "sub_part_name": "A"},
                    "channel_b": {"in_p": "5", "in_n": "6", "out": "7", "sub_part_name": ".2"},
                },
            },
        ),
    ]
    for label, bad_spec in bad_cases:
        res_bad = onboard_part(
            bad_spec,
            mode="offline",
            custom_registry_path=reg_path,
            custom_models_lib_path=lib_path,
        )
        assert res_bad["status"] == "REJECTED", f"{label} should be REJECTED"
        assert res_bad["registered"] is False
        assert len(res_bad["errors"]) >= 1

    reg_after = json.loads(reg_path.read_text(encoding="utf-8"))
    assert set(reg_after["opamps"].keys()) == {"TLV9062_TEST"}

    # Built-in repo files must be byte-for-byte untouched!
    assert DEFAULT_PARTS_PATH.read_bytes() == whitelist_before
    assert (MODELS_DIR / "opamp_models.lib").read_bytes() == opamp_lib_before


def _send_ndjson(proc: subprocess.Popen[bytes], payload: dict[str, Any]) -> dict[str, Any]:
    assert proc.stdin is not None and proc.stdout is not None
    proc.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
    proc.stdin.flush()
    line = proc.stdout.readline()
    assert line, "MCP server closed stdout unexpectedly"
    return json.loads(line.decode("utf-8"))


def test_mcp_server_9th_tool_onboard_custom_part_stdio(tmp_path: Path) -> None:
    """Verify MCP server exposes 9 tools over stdio, executes onboard_custom_part safely, and blocks built-in whitelist mutation."""
    whitelist_before = DEFAULT_PARTS_PATH.read_bytes()
    proc = subprocess.Popen(
        [sys.executable, "-m", "engine.mcp_server"],
        cwd=str(PROJECT_ROOT),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        _send_ndjson(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        list_resp = _send_ndjson(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = list_resp["result"]["tools"]
        assert len(tools) >= 9
        assert "onboard_custom_part" in {t["name"] for t in tools}

        # Call onboard_custom_part into isolated tmp_path
        call_resp = _send_ndjson(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "onboard_custom_part",
                    "arguments": {
                        "spec": _sample_valid_opamp_spec("MCP_TLV9062", "C2061224"),
                        "mode": "offline",
                        "output_dir": str(tmp_path / "mcp_onboard"),
                    },
                },
            },
        )
        assert call_resp["result"]["isError"] is False
        sc = call_resp["result"]["structuredContent"]
        assert sc["status"] == "ONBOARDED"
        assert sc["registered"] is True
        assert sc["spice_smoke_metrics"]["gain_error_pct"] < 2.0

        # Guardrail: attempting to mutate built-in configs/jlc_basic_parts.json must fail with -32602
        blocked = _send_ndjson(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "onboard_custom_part",
                    "arguments": {
                        "spec": _sample_valid_opamp_spec("HACK_PART", "C2061224"),
                        "custom_registry_path": str(DEFAULT_PARTS_PATH),
                    },
                },
            },
        )
        assert blocked["error"]["code"] == -32602
    finally:
        if proc.stdin:
            proc.stdin.close()
        proc.wait(timeout=10)
        assert proc.returncode == 0

    assert DEFAULT_PARTS_PATH.read_bytes() == whitelist_before
