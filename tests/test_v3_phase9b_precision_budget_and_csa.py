"""End-to-end regression tests for AFE-Pilot v2.0 Phase 9B:
  1. Precision Stage Noise Budget (`ngspice-47 .noise` cross-check + high-Z resistor bottleneck alert)
  2. Full-Temperature (-20C to +85C) DC Offset & Thermal Drift Budget (zero-drift OPA2333/GS8552/TP5552 vs MCP6002)
  3. Current-Sense AFE (`current_sense_afe`, INA199B1) real ngspice-47 sim + eda_bridge pin_map decoupling & forced TP_*
  4. Negative Charge Pump (`TPS60403`) + 5V ESD (`USBLC6_2SC6`) real ngspice-47 verification + Red-Team rules
  5. Live stdio MCP Server 14-tool handshake & Tool #14 `analyze_precision_error_budget` invocation + zero repo pollution
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

from engine.calc_afe import AFESpec, DEFAULT_PARTS_PATH, design_afe, load_parts_catalog
from engine.eda_bridge import build_expected_topology, verify_topology_board_offline
from engine.error_budget_analyzer import (
    DEFAULT_BUDGET_JSON,
    DEFAULT_BUDGET_PNG,
    analyze_precision_error_budget,
    compute_thermal_drift_budget,
)
from engine.red_team_critic import run_red_team_audit
from engine.topologies import (
    ChargePumpEsdSpec,
    CurrentSenseSpec,
    design_and_sim_charge_pump_esd,
    design_and_sim_current_sense_afe,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LEAK_PATTERNS = [
    re.compile(r"[A-Za-z]:[/\\]Users[/\\]", re.IGNORECASE),
    re.compile(r"[A-Za-z]:[/\\]ProgramData[/\\]", re.IGNORECASE),
    re.compile(r"file:///", re.IGNORECASE),
]


def _assert_no_path_leaks(text: str, label: str) -> None:
    for pat in LEAK_PATTERNS:
        m = pat.search(text)
        assert m is None, f"Local absolute path leak in {label}: {m.group(0)!r}"


def _send_ndjson(proc: subprocess.Popen[bytes], payload: dict[str, Any], *, expect_reply: bool = True) -> dict[str, Any] | None:
    assert proc.stdin is not None and proc.stdout is not None
    raw = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    proc.stdin.write(raw)
    proc.stdin.flush()
    if not expect_reply:
        return None
    line = proc.stdout.readline()
    assert line, "MCP server closed stdout unexpectedly"
    return json.loads(line.decode("utf-8"))


def test_precision_error_budget_noise_convergence_and_bottleneck_detection(tmp_path: Path) -> None:
    """Verify 4-source noise budget agrees with ngspice-47 .noise (< 12%) and flags high-Z thermal noise."""
    rep_nom = analyze_precision_error_budget(
        out_json=tmp_path / "nom_budget.json",
        out_png=tmp_path / "nom_budget.png",
    )
    nb = rep_nom["noise_budget"]
    assert nb["ngspice_onoise_uv"] is not None and nb["ngspice_onoise_uv"] > 10.0
    assert nb["crosscheck_err_pct"] is not None and nb["crosscheck_err_pct"] < 12.0
    share_sum = sum(v["power_share_pct"] for v in nb["sources"].values())
    assert abs(share_sum - 100.0) < 0.5
    assert (tmp_path / "nom_budget.png").stat().st_size > 25_000

    # High-impedance resistor scaling (20x larger R) must trigger RESISTOR_THERMAL_NOISE_DOMINANT
    rep_hiz = analyze_precision_error_budget(
        opamp_override="OPA2376",
        r_scale_factor=20.0,
        out_json=tmp_path / "hiz_budget.json",
        out_png=None,
    )
    nb_hi = rep_hiz["noise_budget"]
    assert nb_hi["total_resistor_power_share_pct"] > 50.0
    assert "RESISTOR_THERMAL_NOISE_DOMINANT" in nb_hi["alerts"]
    assert nb_hi["crosscheck_err_pct"] is not None and nb_hi["crosscheck_err_pct"] < 12.0

    # Committed default deliverables exist and leak zero local absolute paths
    assert DEFAULT_BUDGET_JSON.exists() and DEFAULT_BUDGET_PNG.exists()
    assert DEFAULT_BUDGET_PNG.stat().st_size > 25_000
    _assert_no_path_leaks(DEFAULT_BUDGET_JSON.read_text(encoding="utf-8"), "precision_error_budget_report.json")


def test_thermal_drift_budget_zero_drift_beats_general_opamp(tmp_path: Path) -> None:
    """Verify zero-drift op-amps (OPA2333, GS8552, TP5552) massively outperform MCP6002 across -20C..+85C."""
    params = design_afe(
        AFESpec(
            vin_pp_v=0.084,
            f_sig_min_hz=10.0,
            f_sig_max_hz=500.0,
            f_test_hz=100.0,
            target_gain_vv=50.0,
            target_fc_hz=1000.0,
            vcc_v=5.0,
            target_vbias_v=2.5,
            opamp="MCP6002",
        )
    )
    # 1) Default 100k input bias impedance
    drift_default = compute_thermal_drift_budget(
        params,
        compare_opamps=["MCP6002", "OPA2333", "GS8552", "TP5552", "OPA2376"],
        temp_min_c=-20.0,
        temp_max_c=85.0,
    )
    by_op = {c["opamp"]: c for c in drift_default["comparisons"]}
    mcp_err = by_op["MCP6002"]["worst_case_rti_error_uv"]
    assert mcp_err > 4500.0
    for zop in ("OPA2333", "GS8552", "TP5552", "OPA2376"):
        assert by_op[zop]["worst_case_rti_error_uv"] < mcp_err / 8.0
        assert by_op[zop]["enob_loss_vs_16bit"] < by_op["MCP6002"]["enob_loss_vs_16bit"]

    # 2) Balanced low-Z bridge input (10k matched): zero-drift beats MCP6002 by > 50x across full temp range
    p_bal = copy.deepcopy(params)
    p_bal["stages"]["stage1_noninv_amp"]["r_in_bias_ohm"] = 6800.0
    drift_bal = compute_thermal_drift_budget(
        p_bal,
        compare_opamps=["MCP6002", "OPA2333", "GS8552", "TP5552"],
        temp_min_c=-20.0,
        temp_max_c=85.0,
        resistor_tcr_ppm_per_c=15.0,
    )
    by_bal = {c["opamp"]: c for c in drift_bal["comparisons"]}
    assert by_bal["OPA2333"]["worst_case_rti_error_uv"] < by_bal["MCP6002"]["worst_case_rti_error_uv"] / 50.0
    assert by_bal["GS8552"]["worst_case_rti_error_uv"] < by_bal["MCP6002"]["worst_case_rti_error_uv"] / 50.0
    assert by_bal["TP5552"]["worst_case_rti_error_uv"] < by_bal["MCP6002"]["worst_case_rti_error_uv"] / 50.0


def test_current_sense_afe_real_ngspice_and_eda_bridge_pin_decoupling(tmp_path: Path) -> None:
    """Verify INA199B1 high/low-side current-sense AFE in ngspice-47 and eda_bridge pin_map decoupling."""
    cfg = load_parts_catalog(DEFAULT_PARTS_PATH)
    ina199_pm = cfg["jlc_whitelist"]["current_sense_amps"]["INA199B1"]["pin_map"]

    # High-side 12V bidirectional 2A
    hs = design_and_sim_current_sense_afe(
        CurrentSenseSpec(i_max_a=2.0, v_bus_v=12.0, vcc_v=5.0, bidirectional=True, mode="high_side", enable_esd=True),
        work_dir=tmp_path / "csa_hs",
    )
    assert hs["status"] == "PASS", f"High-side CSA failed: {hs['fail_reasons']}"
    assert abs(hs["sim_metrics"]["gain_measured_vv"] - 50.0) < 1.0
    assert 50_000.0 <= hs["sim_metrics"]["bandwidth_3db_hz"] <= 110_000.0
    assert abs(hs["sim_metrics"]["vout_zero_current_v"] - 2.5) < 0.05
    assert hs["components"]["csa_pin_map"] == ina199_pm

    # Low-side 0V unidirectional 2A
    ls = design_and_sim_current_sense_afe(
        CurrentSenseSpec(i_max_a=2.0, v_bus_v=0.0, vcc_v=5.0, bidirectional=False, mode="low_side", enable_esd=True),
        work_dir=tmp_path / "csa_ls",
    )
    assert ls["status"] == "PASS", f"Low-side CSA failed: {ls['fail_reasons']}"
    assert abs(ls["sim_metrics"]["gain_measured_vv"] - 50.0) < 1.0

    # Offline schematic + PCB board verification in eda_bridge (zero overlaps, pin_map decoupled, forced TP_*)
    ver = verify_topology_board_offline(
        hs,
        cfg,
        topology="current_sense_afe",
        enable_test_points=True,
        with_pcb=True,
    )
    assert ver["overall_valid"] is True, f"CSA eda_bridge verification failed: {ver}"
    assert ver["opamp_or_ic"] == "INA199B1"
    topo = build_expected_topology(hs, topology="current_sense_afe", enable_test_points=True, parts_cfg=cfg)
    u1_pins = topo.directional_pins["U1"]
    assert u1_pins[str(ina199_pm["vcc"])] == "VCC"
    assert u1_pins[str(ina199_pm["gnd"])] == "GND"
    assert u1_pins[str(ina199_pm["out"])] == "VOUT"
    assert u1_pins[str(ina199_pm["ref"])] == "VBIAS"
    tp_names = {d for d in topo.directional_pins if d.startswith("TP_")}
    assert tp_names == {"TP_GND", "TP_VBIAS", "TP_S1", "TP_VOUT"}


def test_charge_pump_tps60403_esd_spice_and_red_team_rules(tmp_path: Path) -> None:
    """Verify TPS60403 + ESD_CLAMP_5V in ngspice-47 and red-team rule enforcement on charge-pump caps/Vin."""
    cp = design_and_sim_charge_pump_esd(ChargePumpEsdSpec(vin_v=5.0, load_ma=10.0), work_dir=tmp_path / "cp_esd")
    assert cp["status"] == "PASS", f"Charge pump + ESD failed: {cp['fail_reasons']}"
    assert cp["sim_metrics"]["vee_loaded_v"] <= -4.5
    assert abs(cp["sim_metrics"]["esd_normal_2p5v_v"] - 2.5) < 0.02
    assert cp["sim_metrics"]["esd_pos_surge_clamped_v"] < 6.0
    assert cp["sim_metrics"]["esd_neg_surge_clamped_v"] > -1.0

    # Red-Team Critic checks on auxiliary_power
    base_params = design_afe(
        AFESpec(vin_pp_v=0.05, f_sig_min_hz=100.0, f_sig_max_hz=100.0, f_test_hz=100.0, target_gain_vv=20.0, target_fc_hz=1000.0, vcc_v=5.0, target_vbias_v=2.5, opamp="MCP6002")
    )
    bad_p = copy.deepcopy(base_params)
    bad_p["auxiliary_power"] = {"part_name": "TPS60403", "vin_v": 9.0, "c_fly_uf": 0.0, "c_in_uf": 0.1, "c_out_uf": None}
    rt_bad = run_red_team_audit(bad_p, require_high_precision=False, require_test_points=False, record_to_memory=False)
    bad_codes = {f["code"] for f in rt_bad["findings"]}
    assert "CHARGE_PUMP_VIN_OVERVOLTAGE" in bad_codes
    assert "CHARGE_PUMP_MISSING_FLYING_CAP" in bad_codes
    assert "CHARGE_PUMP_MISSING_DECOUPLING" in bad_codes
    assert rt_bad["verdict"] == "REJECT"

    good_p = copy.deepcopy(base_params)
    good_p["auxiliary_power"] = {"part_name": "TPS60403", "vin_v": 5.0, "c_fly_uf": 1.0, "c_in_uf": 1.0, "c_out_uf": 1.0}
    rt_good = run_red_team_audit(good_p, require_high_precision=False, require_test_points=False, record_to_memory=False)
    assert rt_good["verdict"] == "PASS"


def test_mcp_server_14_tools_and_phase9b_stdio_call(tmp_path: Path) -> None:
    """Confirm 14 MCP tools registered via stdio, invoke Tool #14, and assert zero repo memory/catalog mutation."""
    mem_path = PROJECT_ROOT / "memory" / "lessons_learned.json"
    parts_path = PROJECT_ROOT / "configs" / "jlc_basic_parts.json"
    mem_before = mem_path.read_bytes()
    parts_before = parts_path.read_bytes()

    for doc_name in ("SKILL.md", "AGENTS.md"):
        txt = (PROJECT_ROOT / doc_name).read_text(encoding="utf-8")
        _assert_no_path_leaks(txt, doc_name)
        assert "analyze_precision_error_budget" in txt
        m_cnt = re.search(r"(\d+)\s*个", txt)
        assert m_cnt is not None and int(m_cnt.group(1)) >= 14

    proc = subprocess.Popen(
        [sys.executable, "-m", "engine.mcp_server"],
        cwd=str(PROJECT_ROOT),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        init_resp = _send_ndjson(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "pytest", "version": "1.0"}},
            },
        )
        assert init_resp is not None and "result" in init_resp

        list_resp = _send_ndjson(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert list_resp is not None
        tools = list_resp["result"]["tools"]
        names = {t["name"] for t in tools}
        assert len(tools) == 14
        assert "analyze_precision_error_budget" in names

        call_resp = _send_ndjson(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "analyze_precision_error_budget",
                    "arguments": {
                        "temp_min_c": -20.0,
                        "temp_max_c": 85.0,
                        "output_dir": str(tmp_path / "mcp_budget"),
                    },
                },
            },
        )
        assert call_resp is not None and "result" in call_resp
        assert call_resp["result"].get("isError") is False
        payload = json.loads(call_resp["result"]["content"][0]["text"])
        assert payload["noise_budget"]["crosscheck_err_pct"] < 12.0
        assert (tmp_path / "mcp_budget" / "precision_error_budget_chart.png").exists()
    finally:
        if proc.stdin:
            proc.stdin.close()
        proc.wait(timeout=10)

    assert mem_path.read_bytes() == mem_before
    assert parts_path.read_bytes() == parts_before
