"""Phase 7B regression tests: Multi-topology schematic/PCB planning (`ina_afe`, `tia_afe`, `notch_50hz`),
ADC Kickback RC driver transient settling loop (`ngspice-47`), and 12-tool MCP Server verification."""

from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

import pytest

from engine.adc_driver_loop import ADC_PRESETS, design_and_verify_adc_kickback
from engine.calc_afe import DEFAULT_PARTS_PATH, PROJECT_ROOT, load_parts_catalog
from engine.eda_bridge import verify_topology_board_offline
from engine.memory_store import DEFAULT_MEMORY_PATH
from engine.topologies import (
    INASpec,
    Notch50HzSpec,
    TIASpec,
    design_and_sim_ina_afe,
    design_and_sim_notch_50hz,
    design_and_sim_tia_afe,
)

LOCAL_ABS_LEAK_PATTERNS = [
    re.compile(r"[A-Za-z]:[\\/]+Users[\\/]", re.IGNORECASE),
    re.compile(r"D:[\\/]+vscode[\\/]", re.IGNORECASE),
    re.compile(r"file:///", re.IGNORECASE),
]


@pytest.mark.parametrize("topology", ["ina_afe", "tia_afe", "notch_50hz"])
def test_multitopo_eda_bridge_ina_tia_notch_offline_verification(topology: str) -> None:
    """Verify ina_afe, tia_afe, and notch_50hz deterministic schematic/PCB plans, TP_* designators, and pin_map decoupling."""
    cfg = load_parts_catalog(DEFAULT_PARTS_PATH)
    if topology == "ina_afe":
        params = design_and_sim_ina_afe(INASpec())
    elif topology == "tia_afe":
        params = design_and_sim_tia_afe(TIASpec())
    else:
        params = design_and_sim_notch_50hz(Notch50HzSpec())

    ver = verify_topology_board_offline(params, cfg, topology=topology, enable_test_points=True, with_pcb=True)
    assert ver["overall_valid"] is True, f"{topology} invalid: sch={ver['schematic_issues']} pcb={ver['pcb_issues']} cons={ver['consistency_issues']}"
    assert ver["schematic_layout_valid"] is True
    assert ver["pcb_layout_valid"] is True
    assert ver["consistency_issues"] == []
    assert set(ver["tp_designators"]) == {"TP_GND", "TP_S1", "TP_VBIAS", "TP_VOUT"}

    # Ensure zero U? / U2-style illegal test point designators
    for p in ver["schematic_layout"]["placements"]:
        if p.get("role") == "test_point_smd":
            assert str(p["designator"]).startswith("TP_")

    # Iron law check: INA333 pin mapping strictly follows configs/jlc_basic_parts.json pin_map
    if topology == "ina_afe":
        ina_pm = cfg["jlc_whitelist"]["instrumentation_amps"]["INA333"]["pin_map"]
        u1_pins = ver["u1_directional_pin_map"]
        assert u1_pins[ina_pm["rg1"]] == "INA_RG1"
        assert u1_pins[ina_pm["rg2"]] == "INA_RG2"
        assert u1_pins[ina_pm["in_pos"]] == "IN_P"
        assert u1_pins[ina_pm["in_neg"]] == "IN_N"
        assert u1_pins[ina_pm["vcc"]] == "VCC"
        assert u1_pins[ina_pm["vee"]] == "GND"
        assert u1_pins[ina_pm["ref"]] == "VBIAS"
        assert u1_pins[ina_pm["out"]] == "S1_OUT"


def test_multitopo_opamp_dynamic_subpart_and_single_symbol_iron_laws() -> None:
    """Verify OPA2350 swapped .2/.1 sub-parts and COS722 single-symbol 8-pin dual op-amp handling in tia_afe."""
    cfg = load_parts_catalog(DEFAULT_PARTS_PATH)

    # OPA2350 has swapped .2 (ChA+PWR) / .1 (ChB)
    p_opa = design_and_sim_tia_afe(TIASpec(opamp="OPA2350"))
    v_opa = verify_topology_board_offline(p_opa, cfg, topology="tia_afe", enable_test_points=True)
    assert v_opa["overall_valid"] is True
    u1_slots_opa = [p for p in v_opa["schematic_layout"]["placements"] if p["designator"] == "U1"]
    assert len(u1_slots_opa) == 2
    assert u1_slots_opa[0]["sub_part_name"].endswith(".2")
    assert u1_slots_opa[1]["sub_part_name"].endswith(".1")

    # COS722 is a single-symbol 8-pin combined dual op-amp -> MUST place only 1 symbol slot for U1!
    p_cos = design_and_sim_tia_afe(TIASpec(opamp="COS722"))
    v_cos = verify_topology_board_offline(p_cos, cfg, topology="tia_afe", enable_test_points=True)
    assert v_cos["overall_valid"] is True
    u1_slots_cos = [p for p in v_cos["schematic_layout"]["placements"] if p["designator"] == "U1"]
    assert len(u1_slots_cos) == 1
    assert u1_slots_cos[0]["role"] == "opamp_single_symbol_dual"


@pytest.mark.parametrize("preset_key", ["mcu_sar_12bit_1msps", "ads1115_16bit_860sps"])
def test_adc_kickback_direct_fail_and_rc_buffered_settles_under_half_lsb(preset_key: str, tmp_path: Path) -> None:
    """Verify real ngspice-47 exposes direct-drive kickback failure (>0.5 LSB) and RC buffer heals to <0.5 LSB."""
    out_json = tmp_path / f"{preset_key}_report.json"
    out_png = tmp_path / f"{preset_key}_settling.png"
    rep = design_and_verify_adc_kickback(
        ADC_PRESETS[preset_key],
        work_dir=tmp_path / f"{preset_key}_work",
        out_json=out_json,
        out_png=out_png,
    )
    assert rep["status"] == "PASS"
    assert rep["direct_drive_baseline"]["settled_pass"] is False
    assert rep["direct_drive_baseline"]["settling_error_lsb"] > 0.5
    assert rep["rc_buffered_solution"]["settled_pass"] is True
    assert rep["rc_buffered_solution"]["settling_error_lsb"] < 0.5
    assert rep["rc_buffered_solution"]["peak_kickback_droop_mv"] < rep["direct_drive_baseline"]["peak_kickback_droop_mv"] * 0.1
    assert out_json.exists()
    assert out_png.exists() and out_png.stat().st_size > 20_000


def _send_ndjson(proc: subprocess.Popen[bytes], payload: dict[str, Any]) -> dict[str, Any]:
    assert proc.stdin is not None and proc.stdout is not None
    proc.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
    proc.stdin.flush()
    line = proc.stdout.readline()
    assert line, "MCP server closed stdout unexpectedly"
    return json.loads(line.decode("utf-8"))


def test_mcp_server_12_tools_and_phase7b_stdio_calls(tmp_path: Path) -> None:
    """Verify real stdio MCP server exposes 12 tools, runs #12 & multi-topology #8 cleanly, and has zero leaks/mutation."""
    mem_before = DEFAULT_MEMORY_PATH.read_bytes() if DEFAULT_MEMORY_PATH.exists() else None
    wl_before = DEFAULT_PARTS_PATH.read_bytes()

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
        names = {t["name"] for t in tools}
        assert len(tools) == 12
        assert "design_adc_kickback_filter" in names

        # Tool #8: multi-topology dry_run=True for ina_afe
        r8 = _send_ndjson(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "build_afe_in_jlceda",
                    "arguments": {"topology": "ina_afe", "dry_run": True, "enable_test_points": True},
                },
            },
        )
        assert r8["result"]["isError"] is False
        s8 = r8["result"]["structuredContent"]
        assert s8["topology"] == "ina_afe"
        assert s8["overall_valid"] is True
        assert set(s8["tp_designators"]) == {"TP_GND", "TP_S1", "TP_VBIAS", "TP_VOUT"}

        # Tool #12: design_adc_kickback_filter in isolated tmp_path
        r12 = _send_ndjson(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "design_adc_kickback_filter",
                    "arguments": {
                        "adc_preset": "mcu_sar_12bit_1msps",
                        "output_dir": str(tmp_path / "mcp_kick"),
                    },
                },
            },
        )
        assert r12["result"]["isError"] is False
        s12 = r12["result"]["structuredContent"]
        assert s12["status"] == "PASS"
        assert s12["rc_buffered_solution"]["settling_error_lsb"] < 0.5
    finally:
        if proc.stdin:
            proc.stdin.close()
        proc.wait(timeout=15)
        assert proc.returncode == 0

    if mem_before is not None:
        assert DEFAULT_MEMORY_PATH.read_bytes() == mem_before
    assert DEFAULT_PARTS_PATH.read_bytes() == wl_before

    # Zero local path leaks in updated Phase 7B docs & new engine
    for rel in ("SKILL.md", "AGENTS.md", "engine/adc_driver_loop.py", "engine/mcp_server.py"):
        txt = (PROJECT_ROOT / rel).read_text(encoding="utf-8")
        for pat in LOCAL_ABS_LEAK_PATTERNS:
            assert pat.search(txt) is None, f"Absolute path leak in {rel}"
