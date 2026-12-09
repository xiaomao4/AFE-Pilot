"""Unit tests validating the CLI-verified JLCEDA whitelist in configs/jlc_basic_parts.json."""

from __future__ import annotations

import json
import re
from pathlib import Path

PARTS_PATH = Path(__file__).resolve().parent.parent / "configs" / "jlc_basic_parts.json"


def _load_parts() -> dict:
    return json.loads(PARTS_PATH.read_text(encoding="utf-8"))


def _assert_valid_part_entry(entry: dict, *, expected_pin_count: int) -> None:
    sid = entry["lcsc_part_id"]
    assert re.match(r"^C\d+$", sid), f"Invalid LCSC part ID: {sid!r}"
    assert not re.match(r"^C99", sid), f"Community pseudo-ID forbidden in whitelist: {sid!r}"
    for key in ("device_name", "device_uuid", "library_uuid", "footprint_name", "footprint_uuid", "symbol_uuid"):
        val = entry.get(key)
        assert isinstance(val, str) and len(val.strip()) > 0, f"Missing/empty {key} in {sid}"
    assert entry["pin_count"] == expected_pin_count
    assert len(entry["pins"]) == expected_pin_count


def test_jlc_whitelist_opamps_have_exact_8pin_channel_maps() -> None:
    data = _load_parts()
    wl = data["jlc_whitelist"]

    for opamp_key, expected_pkg in [("LM358", "SOP-8"), ("MCP6002", "SOIC-8")]:
        entry = wl["opamps"][opamp_key]
        _assert_valid_part_entry(entry, expected_pin_count=8)
        assert expected_pkg in entry["footprint_name"] or entry["supplier_footprint"] == expected_pkg
        assert data["opamps"][opamp_key]["package"] == expected_pkg
        assert data["opamps"][opamp_key]["jlc_part"]["lcsc_part_id"] == entry["lcsc_part_id"]

        pm = entry["pin_map"]
        assert pm["channel_a"]["out"] == "1"
        assert pm["channel_a"]["in_neg"] == "2"
        assert pm["channel_a"]["in_pos"] == "3"
        assert pm["power"]["gnd"] == "4"
        assert pm["channel_b"]["in_pos"] == "5"
        assert pm["channel_b"]["in_neg"] == "6"
        assert pm["channel_b"]["out"] == "7"
        assert pm["power"]["vcc"] == "8"

        # Every sub_part_name referenced by pin_map must exist in sub_parts
        valid_subparts = {sp["sub_part_name"] for sp in entry["sub_parts"]}
        assert pm["channel_a"]["sub_part_name"] in valid_subparts
        assert pm["channel_b"]["sub_part_name"] in valid_subparts
        assert pm["power"]["sub_part_name"] in valid_subparts


def test_jlc_whitelist_passives_and_headers_complete() -> None:
    data = _load_parts()
    wl = data["jlc_whitelist"]

    passives = wl["passives"]
    _assert_valid_part_entry(passives["resistor_0805_template"], expected_pin_count=2)
    assert "0805" in passives["resistor_0805_template"]["footprint_name"]

    _assert_valid_part_entry(passives["capacitor_0805_100nf_decoupling"], expected_pin_count=2)
    assert "0805" in passives["capacitor_0805_100nf_decoupling"]["footprint_name"]

    _assert_valid_part_entry(passives["capacitor_0805_c0g_template"], expected_pin_count=2)
    assert "0805" in passives["capacitor_0805_c0g_template"]["footprint_name"]

    headers = wl["headers_2p54mm"]
    for size_key, pin_cnt in [("1x1P", 1), ("1x2P", 2), ("1x3P", 3), ("1x4P", 4)]:
        hdr = headers[size_key]
        _assert_valid_part_entry(hdr, expected_pin_count=pin_cnt)
        assert "2.54" in hdr["footprint_name"]
        assert [p["pin_number"] for p in hdr["pins"]] == [str(i) for i in range(1, pin_cnt + 1)]
