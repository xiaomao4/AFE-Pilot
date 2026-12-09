"""Deterministically build & merge the CLI-verified JLCEDA whitelist into configs/jlc_basic_parts.json.

Reads raw CLI probe dumps (`workspace/jlc_probe/whitelist_probe_raw.json` and
`workspace/jlc_probe/whitelist_probe_round2.json`) so ZERO UUIDs, LCSC part IDs,
footprint names, or pin numbers are ever hand-typed or guessed.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PARTS_JSON = PROJECT_ROOT / "configs" / "jlc_basic_parts.json"
PROBE_RAW = PROJECT_ROOT / "workspace" / "jlc_probe" / "whitelist_probe_raw.json"
PROBE_R2 = PROJECT_ROOT / "workspace" / "jlc_probe" / "whitelist_probe_round2.json"


def _extract_pins(geom: dict[str, Any], sub_part_name: str | None = None) -> list[dict[str, Any]]:
    pins = []
    for p in geom.get("pins") or []:
        pins.append(
            {
                "pin_number": str(p["pinNumber"]),
                "pin_name": str(p["pinName"]),
                "sub_part_name": sub_part_name,
                "side": p.get("side"),
                "x": p.get("x"),
                "y": p.get("y"),
                "length": p.get("length"),
                "direction": p.get("direction"),
            }
        )
    pins.sort(key=lambda x: (int(x["pin_number"]) if x["pin_number"].isdigit() else 999, x["pin_number"]))
    return pins


def _build_entry(
    inspected: dict[str, Any],
    *,
    role: str,
    fallback_footprint_name: str | None = None,
    notes: str = "",
) -> dict[str, Any]:
    s = inspected["searchItem"]
    d = inspected["deviceDetail"] or {}
    prop = d.get("property") or {}
    op = prop.get("otherProperty") or s.get("otherProperty") or {}
    assoc = d.get("association") or {}
    sm = inspected.get("symbolMeta") or {}

    supplier_id = str(prop.get("supplierId") or s.get("supplierId") or "").strip()
    if not supplier_id or re.match(r"^C99", supplier_id, re.I):
        raise ValueError(f"Invalid or community pseudo LCSC ID for {role}: {supplier_id!r}")

    device_uuid = str(d.get("uuid") or s.get("uuid") or "").strip()
    library_uuid = str(d.get("libraryUuid") or s.get("libraryUuid") or "").strip()
    device_name = str(d.get("name") or s.get("name") or "").strip()
    footprint_uuid = str(assoc.get("footprintUuid") or s.get("footprintUuid") or "").strip()
    footprint_name = (
        s.get("footprintName")
        or (s.get("footprint") or {}).get("name")
        or fallback_footprint_name
        or op.get("Supplier Footprint")
        or ""
    )
    symbol_uuid = str(assoc.get("symbolUuid") or s.get("symbolUuid") or sm.get("uuid") or "").strip()
    symbol_library_uuid = str(
        (assoc.get("symbol") or {}).get("libraryUuid")
        or (s.get("symbol") or {}).get("libraryUuid")
        or sm.get("libraryUuid")
        or library_uuid
    ).strip()
    symbol_name = str(sm.get("name") or s.get("symbolName") or device_name).strip()

    for field_name, val in [
        ("device_uuid", device_uuid),
        ("library_uuid", library_uuid),
        ("device_name", device_name),
        ("footprint_uuid", footprint_uuid),
        ("symbol_uuid", symbol_uuid),
    ]:
        if not val:
            raise ValueError(f"Missing required field {field_name} for {role} ({supplier_id})")

    sub_part_names = list(d.get("subPartNames") or sm.get("subPartNames") or [])
    sub_geoms = inspected.get("subPartGeometries") or {}

    all_pins: list[dict[str, Any]] = []
    sub_parts_info: list[dict[str, Any]] = []

    if len(sub_part_names) > 1 and sub_geoms:
        for spn in sub_part_names:
            g = sub_geoms.get(spn)
            if not isinstance(g, dict):
                raise ValueError(f"Missing geometry for subPart {spn} of {device_name}")
            sp_pins = _extract_pins(g, sub_part_name=spn)
            all_pins.extend(sp_pins)
            sub_parts_info.append(
                {
                    "sub_part_name": spn,
                    "pin_count": len(sp_pins),
                    "body_bbox": g.get("bodyBBox"),
                    "full_bbox": g.get("fullBBox"),
                    "pin_numbers": [p["pin_number"] for p in sp_pins],
                }
            )
    else:
        g = inspected.get("symbolGeometryDefault")
        if not isinstance(g, dict) and sub_geoms:
            g = next(iter(sub_geoms.values()))
        spn = sub_part_names[0] if sub_part_names else None
        sp_pins = _extract_pins(g, sub_part_name=spn)
        all_pins.extend(sp_pins)
        sub_parts_info.append(
            {
                "sub_part_name": spn,
                "pin_count": len(sp_pins),
                "body_bbox": g.get("bodyBBox"),
                "full_bbox": g.get("fullBBox"),
                "pin_numbers": [p["pin_number"] for p in sp_pins],
            }
        )

    all_pins.sort(key=lambda x: (int(x["pin_number"]) if x["pin_number"].isdigit() else 999, x["pin_number"]))

    return {
        "role": role,
        "lcsc_part_id": supplier_id,
        "device_name": device_name,
        "device_uuid": device_uuid,
        "library_uuid": library_uuid,
        "manufacturer": prop.get("manufacturer") or s.get("manufacturer") or "",
        "manufacturer_part": prop.get("manufacturerId") or s.get("manufacturerId") or "",
        "jlcpcb_part_class": op.get("JLCPCB Part Class") or "",
        "supplier_footprint": op.get("Supplier Footprint") or "",
        "footprint_name": footprint_name,
        "footprint_uuid": footprint_uuid,
        "symbol_name": symbol_name,
        "symbol_uuid": symbol_uuid,
        "symbol_library_uuid": symbol_library_uuid,
        "designator_prefix": prop.get("designator") or op.get("Designator") or "",
        "is_multi_part": len(sub_part_names) > 1,
        "sub_parts": sub_parts_info,
        "pin_count": len(all_pins),
        "pins": all_pins,
        "description": d.get("description") or s.get("description") or "",
        "notes": notes,
    }


def _annotate_dual_opamp_channels(entry: dict[str, Any]) -> dict[str, Any]:
    """Derive and verify exact channel A / channel B / power pin & sub-part mapping from probed pins."""
    by_num = {p["pin_number"]: p for p in entry["pins"]}
    if set(by_num.keys()) != {"1", "2", "3", "4", "5", "6", "7", "8"}:
        raise ValueError(f"Expected 8 pins 1..8 for dual op-amp {entry['device_name']}, got {sorted(by_num.keys())}")

    # Verify standard dual op-amp pin semantics against real probed pin_name strings
    def _assert_match(pin_no: str, pattern: str, label: str) -> None:
        pname = by_num[pin_no]["pin_name"]
        if not re.search(pattern, pname, re.I):
            raise ValueError(
                f"Pin {pin_no} of {entry['device_name']} has unexpected name {pname!r} (expected {label})"
            )

    _assert_match("1", r"1OUT|OUT\s*A|OUT1|VOUTA", "CH_A OUT")
    _assert_match("2", r"1IN-|IN\s*A-|IN1-|VINA-", "CH_A IN-")
    _assert_match("3", r"1IN\+|IN\s*A\+|IN1\+|VINA\+", "CH_A IN+")
    _assert_match("4", r"GND|VEE|VSS|VCC-|-VS|V-", "GND/VEE/VSS")
    _assert_match("5", r"2IN\+|IN\s*B\+|IN2\+|VINB\+", "CH_B IN+")
    _assert_match("6", r"2IN-|IN\s*B-|IN2-|VINB-", "CH_B IN-")
    _assert_match("7", r"2OUT|OUT\s*B|OUT2|VOUTB", "CH_B OUT")
    _assert_match("8", r"VCC|VDD|\+VS|V\+", "VCC/VDD")

    entry["pin_map"] = {
        "channel_a": {
            "sub_part_name": by_num["1"]["sub_part_name"],
            "out": "1",
            "in_neg": "2",
            "in_pos": "3",
            "pin_names": {
                "1": by_num["1"]["pin_name"],
                "2": by_num["2"]["pin_name"],
                "3": by_num["3"]["pin_name"],
            },
        },
        "channel_b": {
            "sub_part_name": by_num["7"]["sub_part_name"],
            "in_pos": "5",
            "in_neg": "6",
            "out": "7",
            "pin_names": {
                "5": by_num["5"]["pin_name"],
                "6": by_num["6"]["pin_name"],
                "7": by_num["7"]["pin_name"],
            },
        },
        "power": {
            "sub_part_name": by_num["8"]["sub_part_name"],
            "vcc": "8",
            "gnd": "4",
            "pin_names": {
                "8": by_num["8"]["pin_name"],
                "4": by_num["4"]["pin_name"],
            },
        },
    }
    return entry


def main() -> int:
    raw1 = json.loads(PROBE_RAW.read_text(encoding="utf-8"))
    raw2 = json.loads(PROBE_R2.read_text(encoding="utf-8"))
    parts = json.loads(PARTS_JSON.read_text(encoding="utf-8"))

    r1_res = raw1["probe"]["results"]
    r2_basic = raw2["probe"]["basicParts"]
    r2_hdr = raw2["probe"]["headers"]

    # 1. Dual op-amps
    lm358_primary = _annotate_dual_opamp_channels(
        _build_entry(
            r1_res["opamp_lm358_sop8"]["inspected"][0],  # C5145450 LM358DRG SOP-8 2-part triangle
            role="dual_opamp_lm358_sop8",
            notes="2-part op-amp triangle symbol (SOP-8): .1 = Channel A + VCC/VEE, .2 = Channel B.",
        )
    )
    lm358_basic_alt = _annotate_dual_opamp_channels(
        _build_entry(
            r2_basic["C7950"]["inspected"][0],  # C7950 onsemi LM358DR2G JLCPCB Basic Part (single 8-pin box)
            role="dual_opamp_lm358_basic_alt",
            fallback_footprint_name="SOIC-8_L4.9-W3.9-P1.27-LS6.0-BL",
            notes="JLCPCB Basic Part alternate (onsemi LM358DR2G, single 8-pin box symbol).",
        )
    )
    lm358_primary["alternates"] = [lm358_basic_alt]

    mcp6002_primary = _annotate_dual_opamp_channels(
        _build_entry(
            r1_res["opamp_mcp6002_soic8"]["inspected"][0],  # C116706 MICROCHIP MCP6002-I/SN SOIC-8 2-part triangle
            role="dual_opamp_mcp6002_soic8",
            notes=(
                "2-part op-amp triangle symbol (SOIC-8). CAUTION: .1 is Channel B (pins 5,6,7) "
                "and .2 is Channel A + Power (pins 1,2,3,4,8); always use pin_map.*.sub_part_name."
            ),
        )
    )

    # 2. 0805 SMD passive templates & decoupling cap
    res_0805 = _build_entry(
        r2_basic["C17414"]["inspected"][0],  # C17414 UNI-ROYAL 10k 1% 0805 Basic Part
        role="resistor_0805_template",
        fallback_footprint_name="R0805",
        notes="JLCPCB Basic Part 0805 1% 1/8W resistor template; override Value property for other E24 values.",
    )
    cap_0805_100nf = _build_entry(
        r2_basic["C49678"]["inspected"][0],  # C49678 YAGEO 100nF 50V X7R 0805 Basic Part
        role="capacitor_0805_100nf_decoupling",
        fallback_footprint_name="C0805",
        notes="JLCPCB Basic Part 0805 100nF 50V X7R power decoupling cap & general 0805 X7R cap template.",
    )
    cap_0805_c0g = _build_entry(
        r1_res["capacitor_0805_10nf_c0g"]["inspected"][0],  # C49326666 10nF 50V C0G 0805
        role="capacitor_0805_c0g_template",
        fallback_footprint_name="C0805",
        notes="0805 50V C0G/NP0 precision filter capacitor template (C0805).",
    )

    # 3. 2.54mm straight single-row pin headers (1x1P .. 1x4P)
    hdr_1x1 = _build_entry(
        r2_hdr["header_2p54_1x1p"]["verified"][1],  # C20381514 SAMTEC TS-101-G-A-2 HDR-TH_1P-P2.54-V-M
        role="header_2p54_1x1p",
        notes="Single-pin 2.54mm vertical through-hole header (test point / single signal pin).",
    )
    hdr_1x2 = _build_entry(
        r2_hdr["header_2p54_1x2p"]["verified"][0],  # C3202445 CJT A2541WV-2P HDR-TH_2P-P2.54-V-M
        role="header_2p54_1x2p",
        notes="1x2P 2.54mm vertical header for VCC/GND power input or VIN/GND, VOUT/GND signal ports.",
    )
    hdr_1x3 = _build_entry(
        r2_hdr["header_2p54_1x3p"]["verified"][1],  # C609572 CJT A2541WV-3P HDR-TH_3P-P2.54-V-M
        role="header_2p54_1x3p",
        notes="1x3P 2.54mm vertical header (e.g. VCC/VBIAS/GND or 3-pin analog port).",
    )
    hdr_1x4 = _build_entry(
        r2_hdr["header_2p54_1x4p"]["verified"][1],  # C59481 排针 1*4P HDR-TH_4P-P2.54-V-M
        role="header_2p54_1x4p",
        notes="1x4P 2.54mm vertical header for combined VCC/GND/VIN/VOUT interface.",
    )

    # Update metadata & opamp package + jlc_part references (backward-compatible with Week 1)
    parts["metadata"]["version"] = "2.0.0"
    parts["metadata"]["jlc_whitelist_verified_at_utc"] = datetime.now(timezone.utc).isoformat()
    parts["metadata"]["jlc_cli_version"] = raw1["probe"]["env"]["editorVersion"]
    parts["metadata"]["jlc_library_uuid_system"] = lm358_primary["library_uuid"]

    parts["opamps"]["LM358"]["package"] = "SOP-8"
    parts["opamps"]["LM358"]["jlc_part"] = {
        "lcsc_part_id": lm358_primary["lcsc_part_id"],
        "device_name": lm358_primary["device_name"],
        "device_uuid": lm358_primary["device_uuid"],
        "library_uuid": lm358_primary["library_uuid"],
        "footprint_name": lm358_primary["footprint_name"],
        "footprint_uuid": lm358_primary["footprint_uuid"],
        "pin_map": lm358_primary["pin_map"],
    }
    parts["opamps"]["MCP6002"]["package"] = "SOIC-8"
    parts["opamps"]["MCP6002"]["jlc_part"] = {
        "lcsc_part_id": mcp6002_primary["lcsc_part_id"],
        "device_name": mcp6002_primary["device_name"],
        "device_uuid": mcp6002_primary["device_uuid"],
        "library_uuid": mcp6002_primary["library_uuid"],
        "footprint_name": mcp6002_primary["footprint_name"],
        "footprint_uuid": mcp6002_primary["footprint_uuid"],
        "pin_map": mcp6002_primary["pin_map"],
    }

    parts["jlc_whitelist"] = {
        "verified_cli_version": raw1["probe"]["env"]["editorVersion"],
        "verified_mode": raw1["mode_query"]["mode"],
        "verified_at_utc": parts["metadata"]["jlc_whitelist_verified_at_utc"],
        "opamps": {
            "LM358": lm358_primary,
            "MCP6002": mcp6002_primary,
        },
        "passives": {
            "resistor_0805_template": res_0805,
            "capacitor_0805_100nf_decoupling": cap_0805_100nf,
            "capacitor_0805_c0g_template": cap_0805_c0g,
        },
        "headers_2p54mm": {
            "1x1P": hdr_1x1,
            "1x2P": hdr_1x2,
            "1x3P": hdr_1x3,
            "1x4P": hdr_1x4,
        },
    }

    PARTS_JSON.write_text(json.dumps(parts, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"[OK] Updated {PARTS_JSON.as_posix()} (version={parts['metadata']['version']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
