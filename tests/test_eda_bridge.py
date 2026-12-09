"""Unit tests for engine/eda_bridge.py zoned layout, netlist parser, comparator, and repair planner."""

from __future__ import annotations

import copy
import json
from pathlib import Path

from engine.eda_bridge import (
    DEFAULT_PARAMS_PATH,
    DEFAULT_PARTS_PATH,
    build_expected_topology,
    compare_topology,
    decode_jlceda_csv_bytes,
    parse_jlceda_netlist,
    plan_pcb_layout,
    plan_repairs,
    plan_zoned_layout,
    validate_layout_geometry,
    validate_pcb_layout_geometry,
)


def _load_inputs() -> tuple[dict, dict]:
    params = json.loads(DEFAULT_PARAMS_PATH.read_text(encoding="utf-8"))
    parts = json.loads(DEFAULT_PARTS_PATH.read_text(encoding="utf-8"))
    return params, parts


def _build_perfect_mock_jlceda_netlist(params: dict) -> str:
    """Create a realistic JLCEDA Pro v4.1.126 JSON netlist (`pinInfoMap`) with split U1.1 / U1.2."""
    topo = build_expected_topology(params)

    def _to_pin_info_map(pin_dict: dict[str, str]) -> dict[str, dict[str, str]]:
        return {k: {"name": k, "number": k, "net": v} for k, v in pin_dict.items()}

    comps = {
        "gge_u1a": {
            "props": {"Designator": "U1.1"},
            "pinInfoMap": _to_pin_info_map({k: topo.directional_pins["U1"][k] for k in ("1", "2", "3", "4", "8")}),
        },
        "gge_u1b": {
            "props": {"Designator": "U1.2"},
            "pinInfoMap": _to_pin_info_map({k: topo.directional_pins["U1"][k] for k in ("5", "6", "7")}),
        },
    }
    for idx, des in enumerate(("J_PWR", "J_IN", "J_OUT"), start=1):
        comps[f"gge_j{idx}"] = {
            "props": {"Designator": des},
            "pinInfoMap": _to_pin_info_map(dict(topo.directional_pins[des])),
        }
    for idx, (des, (na, nb)) in enumerate(topo.symmetric_passives.items(), start=1):
        # Intentionally reverse pin 1/2 order on resistors to verify symmetry tolerance
        pdict = {"1": nb, "2": na} if des.startswith("R_") else {"1": na, "2": nb}
        comps[f"gge_p{idx}"] = {"props": {"Designator": des}, "pinInfoMap": _to_pin_info_map(pdict)}
    return json.dumps({"version": "2.0", "components": comps})


def test_zoned_layout_valid_for_mcp6002_and_lm358() -> None:
    params, parts = _load_inputs()

    # MCP6002 case (sub-part .2 = ChA+PWR, .1 = ChB; both share base designator U1 for single SOIC-8 PCB package)
    layout_mc = plan_zoned_layout(params, parts)
    assert validate_layout_geometry(layout_mc) == []
    by_des = {c["slot_key"]: c for c in layout_mc["placements"]}
    assert by_des["U1.1"]["designator"] == "U1"
    assert by_des["U1.2"]["designator"] == "U1"
    assert by_des["U1.1"]["sub_part_name"] == "MCP6002-I/SN.2"
    assert by_des["U1.2"]["sub_part_name"] == "MCP6002-I/SN.1"
    # Verify left-to-right signal flow progression
    assert by_des["J_PWR"]["x"] < by_des["R_BIAS1"]["x"] < by_des["U1.1"]["x"] < by_des["U1.2"]["x"] < by_des["J_OUT"]["x"]

    # LM358 case (sub-part .1 = ChA+PWR, .2 = ChB)
    params_lm = copy.deepcopy(params)
    params_lm["opamp"]["part_name"] = "LM358"
    layout_lm = plan_zoned_layout(params_lm, parts)
    assert validate_layout_geometry(layout_lm) == []
    by_des_lm = {c["slot_key"]: c for c in layout_lm["placements"]}
    assert by_des_lm["U1.1"]["designator"] == "U1"
    assert by_des_lm["U1.2"]["designator"] == "U1"
    assert by_des_lm["U1.1"]["sub_part_name"] == "LM358DRG.1"
    assert by_des_lm["U1.2"]["sub_part_name"] == "LM358DRG.2"


def test_netlist_comparator_passes_exact_match_and_catches_faults() -> None:
    params, _ = _load_inputs()
    expected = build_expected_topology(params)

    # 1. Exact match passes (even with split U1.1/U1.2 and swapped 2-pin resistor ends)
    perfect_raw = _build_perfect_mock_jlceda_netlist(params)
    parsed = parse_jlceda_netlist(perfect_raw)
    diff_ok = compare_topology(expected, parsed)
    assert diff_ok["match"] is True
    assert diff_ok["mismatch_count"] == 0

    # 2. Missing VDD power pin on U1.8 is caught and produces an ATTACH_NET repair
    missing_pwr = copy.deepcopy(parsed)
    missing_pwr["U1"]["8"] = ""
    diff_pwr = compare_topology(expected, missing_pwr)
    assert diff_pwr["match"] is False
    assert any(m["kind"] == "FLOATING_PIN" and m["designator"] == "U1" and m["pin_number"] == "8" for m in diff_pwr["mismatches"])
    repairs = plan_repairs([], [], diff_pwr)
    assert any(r["action"] == "ATTACH_NET" and r["designator"] == "U1" and r["pin_number"] == "8" and r["expected_net"] == "VCC" for r in repairs)

    # 3. Swapped IN+ / IN- on Stage 1 (U1.2 <-> U1.3) is caught immediately
    swapped = copy.deepcopy(parsed)
    swapped["U1"]["2"], swapped["U1"]["3"] = swapped["U1"]["3"], swapped["U1"]["2"]
    diff_swap = compare_topology(expected, swapped)
    assert diff_swap["match"] is False
    assert sum(1 for m in diff_swap["mismatches"] if m["kind"] == "PIN_NET_MISMATCH" and m["designator"] == "U1") == 2

    # 4. Short-circuit between distinct nets (S1_OUT shorted to VOUT) is caught
    shorted = copy.deepcopy(parsed)
    shorted["U1"]["1"] = "VOUT"
    diff_short = compare_topology(expected, shorted)
    assert diff_short["match"] is False
    assert any(m["kind"] == "SHORT_CIRCUIT" for m in diff_short["mismatches"])


def test_pcb_structured_layout_and_csv_decoder() -> None:
    params, _ = _load_inputs()
    pcb = plan_pcb_layout(params, board_w_mm=50.0, board_h_mm=40.0)
    assert validate_pcb_layout_geometry(pcb) == []
    by_des = {c["designator"]: c for c in pcb["components"]}
    assert len(by_des) == 18
    # Verify left->center->right flow and C_DEC tightly hugging U1
    assert by_des["J_IN"]["x_mm"] < by_des["U1"]["x_mm"] < by_des["J_OUT"]["x_mm"]
    dist_dec = ((by_des["U1"]["x_mm"] - by_des["C_DEC"]["x_mm"]) ** 2 + (by_des["U1"]["y_mm"] - by_des["C_DEC"]["y_mm"]) ** 2) ** 0.5
    assert dist_dec <= 8.0

    # Verify UTF-16LE CSV decoding used by JLCEDA BOM/CPL exports
    utf16_sample = "Designator\tMid X\tMid Y\nU1\t27.0mm\t21.0mm\r\n".encode("utf-16")
    decoded = decode_jlceda_csv_bytes(utf16_sample)
    assert "Designator\tMid X\tMid Y\nU1\t27.0mm\t21.0mm\n" == decoded
