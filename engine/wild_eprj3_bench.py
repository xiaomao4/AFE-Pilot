"""Wild `.eprj3` Multi-Page & Mixed-Signal Batch Audit Benchmark Engine (v2.0 Phase 9C).

Provides:
  1. CLI `--input-dir <dir>` batch read-only scanner for arbitrary external `.eprj3` ZIP/folder
     projects with full-tree/archive SHA-256 immutability verification & Zip-Slip defense.
  2. Built-in 3-case realistic wild `.eprj3` stress suite (`--builtin-suite`, default):
       - W1: Multi-page MCU + Sensor Mixed-Signal Board (`Page1` STM32/USB/LDO/XTAL/LED +
             `Page2` `+5V`/`AGND` `LM358DR` clipping + `X7R` filter + European `4k7`/`4n7`/`0.1u`)
       - W2: Non-Standard Rail Audio/Conditioning Board (`5V0` + `NE5532DR` undervoltage +
             missing `C_DEC` decoupling cap + illegal `U?` test point)
       - W3: Industrial Dual-Supply Precision Board (`+5V` / `VEE(-5V)` + `TPS60403` +
             `INA199B1` + `USBLC6-2SC6` + `OPA2333AIDR` + `C0G` + `TP_*` -> 0 False Positives)
  3. Clean, repo-relative outputs (`outputs/wild_eprj3_audit_report.json` & `.md`).
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import tempfile
from typing import Any
import zipfile

from engine.audit_refactor import (
    _make_dochead_body,
    _make_sch_attr_body,
    _make_sch_component_body,
    _short_id,
)
from engine.calc_afe import DEFAULT_PARTS_PATH, PROJECT_ROOT, load_parts_catalog
from engine.project_auditor import (
    audit_project,
    clone_project_isolated,
    compute_source_hashes,
)

DEFAULT_WILD_REPORT_JSON = PROJECT_ROOT / "outputs" / "wild_eprj3_audit_report.json"
DEFAULT_WILD_SUMMARY_MD = PROJECT_ROOT / "outputs" / "wild_eprj3_audit_summary.md"


def _emit_esch2_stream(
    *,
    project_name: str,
    page_name: str,
    devices: list[dict[str, Any]],
    components: list[dict[str, Any]],
    power_flags: list[dict[str, Any]],
) -> str:
    """Emit a JLCEDA Pro 4.1.126 schema-compliant `.esch2` record stream (passes `lceda-pro format validate`)."""
    records: list[str] = []
    ticket = 1

    def _emit(rtype: str, body: dict[str, Any], rec_id: str | None = None) -> None:
        nonlocal ticket
        head: dict[str, Any] = {"type": rtype, "ticket": ticket}
        if rec_id is not None:
            head["id"] = rec_id
        ticket += 1
        records.append(
            f"{json.dumps(head, separators=(',', ':'))}||{json.dumps(body, separators=(',', ':'), ensure_ascii=False)}|"
        )

    dev_uuid_map: dict[str, str] = {}
    for d in devices:
        du = _short_id(f"wild-dev:{project_name}:{page_name}:{d['key']}:{d['title']}")
        dev_uuid_map[d["key"]] = du
        _emit("DOCHEAD", _make_dochead_body("DEVICE", du))
        _emit(
            "META",
            {
                "title": d["title"],
                "tags": [],
                "source": f"{du}|0819f05c4eef4c71ace90d822a990e87",
                "images": [],
                "attributes": {
                    "Supplier Part": d.get("lcsc", ""),
                    "Supplier Footprint": d.get("footprint", ""),
                    "Temperature Coefficient": d.get("tc", ""),
                },
            },
            rec_id="META",
        )

    # Power/Ground flag device docs
    for pf in power_flags:
        fkey = f"flag_{pf['net']}"
        if fkey not in dev_uuid_map:
            du = _short_id(f"wild-flag:{project_name}:{page_name}:{pf['net']}")
            dev_uuid_map[fkey] = du
            _emit("DOCHEAD", _make_dochead_body("DEVICE", du))
            prefix = "Ground-" if pf.get("kind") == "ground" else "Power-"
            _emit(
                "META",
                {
                    "title": f"{prefix}{pf['net']}",
                    "tags": [],
                    "source": f"{du}|0819f05c4eef4c71ace90d822a990e87",
                    "images": [],
                    "attributes": {"Net": pf["net"]},
                },
                rec_id="META",
            )

    sch_page_uuid = _short_id(f"wild-sch:{project_name}:{page_name}")
    sch_parent_uuid = _short_id(f"wild-sch-doc:{project_name}:Schematic1")
    _emit("DOCHEAD", _make_dochead_body("SCH_PAGE", sch_page_uuid))
    _emit("META", {"title": page_name, "schematic": sch_parent_uuid, "source": "", "zIndex": 1}, rec_id="META")

    comp_z = 1
    # Emit power/ground flags
    for idx, pf in enumerate(power_flags, start=1):
        cid = _short_id(f"pf:{project_name}:{page_name}:{idx}:{pf['net']}")
        fkey = f"flag_{pf['net']}"
        prefix = "Ground-" if pf.get("kind") == "ground" else "Power-"
        px = float(pf.get("x", 100.0 + idx * 40.0))
        py = float(pf.get("y", 740.0))
        _emit("COMPONENT", _make_sch_component_body(f"{prefix}{pf['net']}", px, py, 0, z_index=comp_z), rec_id=cid)
        comp_z += 1
        _emit("ATTR", _make_sch_attr_body(cid, "Device", dev_uuid_map[fkey], z_index=-2), rec_id=_short_id(f"{cid}:dev"))
        _emit("ATTR", _make_sch_attr_body(cid, "Net", pf["net"], z_index=10), rec_id=_short_id(f"{cid}:net"))

    # Emit components
    for idx, comp in enumerate(components, start=1):
        cid = _short_id(f"comp:{project_name}:{page_name}:{idx}:{comp['designator']}")
        du = dev_uuid_map[comp["dev_key"]]
        cx, cy = float(comp["x"]), float(comp["y"])
        _emit(
            "COMPONENT",
            _make_sch_component_body(comp["part_id"], cx, cy, int(comp.get("rotation", 0)), z_index=comp_z),
            rec_id=cid,
        )
        comp_z += 1
        _emit(
            "ATTR",
            _make_sch_attr_body(cid, "Designator", comp["designator"], z_index=2, x=cx - 10, y=cy + 15, value_visible=True),
            rec_id=_short_id(f"{cid}:des"),
        )
        _emit("ATTR", _make_sch_attr_body(cid, "Device", du, z_index=-2), rec_id=_short_id(f"{cid}:dev"))
        if comp.get("value") is not None:
            _emit("ATTR", _make_sch_attr_body(cid, "Value", str(comp["value"]), z_index=11), rec_id=_short_id(f"{cid}:val"))
        if comp.get("lcsc"):
            _emit("ATTR", _make_sch_attr_body(cid, "Supplier Part", str(comp["lcsc"]), z_index=10), rec_id=_short_id(f"{cid}:lcsc"))
        if comp.get("tc"):
            _emit("ATTR", _make_sch_attr_body(cid, "Temperature Coefficient", str(comp["tc"]), z_index=12), rec_id=_short_id(f"{cid}:tc"))

    return "\n".join(records) + "\n"


def build_wild_eprj3_archive(
    target_zip: Path,
    *,
    project_name: str,
    pages: list[dict[str, Any]],
) -> Path:
    """Create a multi-page `.eprj3` ZIP archive containing authentic `.esch2` sheets."""
    target_zip = target_zip.resolve()
    target_zip.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="wild_build_") as td:
        proj_dir = Path(td) / project_name
        sch_dir = proj_dir / "sch" / "Schematic1"
        sch_dir.mkdir(parents=True, exist_ok=True)
        manifest_pages: list[dict[str, str]] = []
        for p in pages:
            fname = f"{p['page_name']}.esch2"
            esch_text = _emit_esch2_stream(
                project_name=project_name,
                page_name=p["page_name"],
                devices=p["devices"],
                components=p["components"],
                power_flags=p.get("power_flags") or [],
            )
            (sch_dir / fname).write_text(esch_text, encoding="utf-8")
            manifest_pages.append({"name": p["page_name"], "file": f"sch/Schematic1/{fname}"})

        manifest = {
            "name": project_name,
            "uuid": _short_id(f"wild-proj:{project_name}"),
            "editorVersion": "4.1.126",
            "schematics": [{"name": "Schematic1", "pages": manifest_pages}],
        }
        (proj_dir / f"{project_name}.eprj3").write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )

        with zipfile.ZipFile(target_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for f in sorted(proj_dir.rglob("*")):
                if f.is_file():
                    arcname = f.relative_to(proj_dir.parent).as_posix()
                    zf.write(f, arcname=arcname)
    return target_zip


def _build_builtin_wild_cases(staging_dir: Path, catalog: dict[str, Any]) -> list[dict[str, Any]]:
    """Build the 3 realistic wild `.eprj3` stress archives (W1, W2, W3) inside `staging_dir`."""
    wl = catalog["jlc_whitelist"]
    r1_lcsc = wl["passives"]["resistor_0805_template"]["lcsc_part_id"]
    r5_lcsc = wl["passives"]["resistor_0805_5pct_template"]["lcsc_part_id"]
    c_c0g_lcsc = wl["passives"]["capacitor_0805_c0g_template"]["lcsc_part_id"]
    c_x7r_lcsc = wl["passives"]["capacitor_0805_100nf_decoupling"]["lcsc_part_id"]
    tp_lcsc = wl["mixed_signal_and_test"]["TP_SMD_5015"]["lcsc_part_id"]

    # --- Case W1: Multi-page MCU + Sensor Mixed-Signal Board (Page1 Digital, Page2 Analog LM358DR + X7R) ---
    w1_zip = staging_dir / "w1_multipage_mcu_sensor_mixed.eprj3"
    build_wild_eprj3_archive(
        w1_zip,
        project_name="w1_multipage_mcu_sensor_mixed",
        pages=[
            {
                "page_name": "Page1",
                "power_flags": [
                    {"net": "+3V3", "kind": "power", "x": 120, "y": 740},
                    {"net": "DGND", "kind": "ground", "x": 180, "y": 740},
                ],
                "devices": [
                    {"key": "mcu", "title": "STM32F103C8T6", "lcsc": "C8734", "footprint": "LQFP-48"},
                    {"key": "usb", "title": "USB-TYPE-C-16P", "lcsc": "C2765186", "footprint": "USB-C-SMD"},
                    {"key": "ldo", "title": "AMS1117-3.3", "lcsc": "C6186", "footprint": "SOT-223"},
                    {"key": "xtal", "title": "CRYSTAL-8MHZ-3225", "lcsc": "C115962", "footprint": "SMD-3225"},
                    {"key": "led", "title": "LED-0805-GREEN", "lcsc": "C2297", "footprint": "LED0805"},
                    {"key": "res", "title": "0805W8F4701T5E", "lcsc": r1_lcsc, "footprint": "R0805"},
                    {"key": "cap", "title": "0805B104K500NT", "lcsc": c_x7r_lcsc, "footprint": "C0805", "tc": "X7R"},
                ],
                "components": [
                    # Deliberately shares coordinates (200, 420) with Page2 U1 to prove cross-page overlap guard!
                    {"dev_key": "mcu", "part_id": "STM32F103C8T6", "designator": "U_MCU", "value": "STM32F103C8T6", "x": 200, "y": 420},
                    {"dev_key": "usb", "part_id": "USB-TYPE-C", "designator": "J_USB", "value": "TYPE-C", "x": 120, "y": 260},
                    {"dev_key": "ldo", "part_id": "AMS1117-3.3", "designator": "U_LDO", "value": "AMS1117-3.3", "x": 380, "y": 260},
                    {"dev_key": "xtal", "part_id": "XTAL-8M", "designator": "Y1", "value": "8MHz", "x": 520, "y": 420},
                    {"dev_key": "led", "part_id": "LED_PWR", "designator": "LED1", "value": "GREEN", "x": 660, "y": 420},
                    {"dev_key": "res", "part_id": "0805W8F", "designator": "R_PU", "value": "4k7 1%", "lcsc": r1_lcsc, "x": 760, "y": 420},
                    {"dev_key": "cap", "part_id": "C0805", "designator": "C_MCU", "value": "100n 50V X7R", "lcsc": c_x7r_lcsc, "x": 860, "y": 420},
                ],
            },
            {
                "page_name": "Page2",
                "power_flags": [
                    {"net": "+5V", "kind": "power", "x": 120, "y": 740},
                    {"net": "AGND", "kind": "ground", "x": 180, "y": 740},
                ],
                "devices": [
                    {"key": "op", "title": "LM358DR", "lcsc": "C7950", "footprint": "SOP-8"},
                    {"key": "res1", "title": "0805W8F", "lcsc": r1_lcsc, "footprint": "R0805"},
                    {"key": "cap_x", "title": "C0805-X7R", "lcsc": c_x7r_lcsc, "footprint": "C0805", "tc": "X7R"},
                    {"key": "tp", "title": "5015", "lcsc": tp_lcsc, "footprint": "TEST-SMD_L2.7-W1.0"},
                ],
                "components": [
                    {"dev_key": "op", "part_id": "LM358DR.1", "designator": "U1", "value": "LM358DR", "lcsc": "C7950", "x": 200, "y": 420},
                    {"dev_key": "res1", "part_id": "0805W8F", "designator": "R_BIAS1", "value": "10k 1%", "lcsc": r1_lcsc, "x": 160, "y": 260},
                    {"dev_key": "res1", "part_id": "0805W8F", "designator": "R_BIAS2", "value": "10k 1%", "lcsc": r1_lcsc, "x": 240, "y": 260},
                    {"dev_key": "cap_x", "part_id": "C0805", "designator": "C_BIAS", "value": "10u X7R", "lcsc": c_x7r_lcsc, "x": 320, "y": 260},
                    {"dev_key": "cap_x", "part_id": "C0805", "designator": "C_DEC", "value": "0.1u 50V X7R", "lcsc": c_x7r_lcsc, "x": 400, "y": 260},
                    {"dev_key": "cap_x", "part_id": "C0805", "designator": "C_IN", "value": "470n X7R", "lcsc": c_x7r_lcsc, "x": 480, "y": 260},
                    {"dev_key": "res1", "part_id": "0805W8F", "designator": "R_IN_BIAS", "value": "100k 1%", "lcsc": r1_lcsc, "x": 560, "y": 260},
                    {"dev_key": "res1", "part_id": "0805W8F", "designator": "R_F", "value": "330k 1%", "lcsc": r1_lcsc, "x": 360, "y": 420},
                    {"dev_key": "res1", "part_id": "0805W8F", "designator": "R_G", "value": "6k8 1%", "lcsc": r1_lcsc, "x": 440, "y": 420},
                    {"dev_key": "cap_x", "part_id": "C0805", "designator": "C_G", "value": "10u X7R", "lcsc": c_x7r_lcsc, "x": 520, "y": 420},
                    {"dev_key": "res1", "part_id": "0805W8F", "designator": "R_SK1", "value": "30k 1%", "lcsc": r1_lcsc, "x": 600, "y": 420},
                    {"dev_key": "res1", "part_id": "0805W8F", "designator": "R_SK2", "value": "18k 1%", "lcsc": r1_lcsc, "x": 680, "y": 420},
                    {"dev_key": "cap_x", "part_id": "C0805", "designator": "C_SK1", "value": "10n 50V X7R", "lcsc": c_x7r_lcsc, "tc": "X7R", "x": 760, "y": 420},
                    {"dev_key": "cap_x", "part_id": "C0805", "designator": "C_SK2", "value": "4n7 50V X7R", "lcsc": c_x7r_lcsc, "tc": "X7R", "x": 840, "y": 420},
                    {"dev_key": "res1", "part_id": "0805W8F", "designator": "R_LOAD", "value": "100k 1%", "lcsc": r1_lcsc, "x": 920, "y": 420},
                    {"dev_key": "tp", "part_id": "5015", "designator": "TP_GND", "value": "GND", "lcsc": tp_lcsc, "x": 200, "y": 600},
                    {"dev_key": "tp", "part_id": "5015", "designator": "TP_VBIAS", "value": "VBIAS", "lcsc": tp_lcsc, "x": 320, "y": 600},
                    {"dev_key": "tp", "part_id": "5015", "designator": "TP_S1", "value": "S1", "lcsc": tp_lcsc, "x": 440, "y": 600},
                    {"dev_key": "tp", "part_id": "5015", "designator": "TP_VOUT", "value": "VOUT", "lcsc": tp_lcsc, "x": 560, "y": 600},
                ],
            },
        ],
    )

    # --- Case W2: Non-Standard Rail (5V0) + NE5532DR Undervoltage + Missing C_DEC + Illegal U? TP ---
    w2_zip = staging_dir / "w2_nonstd_rail_ne5532_nodecap_badtp.eprj3"
    build_wild_eprj3_archive(
        w2_zip,
        project_name="w2_nonstd_rail_ne5532_nodecap_badtp",
        pages=[
            {
                "page_name": "Page1",
                "power_flags": [
                    {"net": "5V0", "kind": "power", "x": 120, "y": 740},
                    {"net": "AGND", "kind": "ground", "x": 180, "y": 740},
                ],
                "devices": [
                    {"key": "op", "title": "NE5532DR", "lcsc": "C7426", "footprint": "SOP-8"},
                    {"key": "res5", "title": "0805W8J", "lcsc": r5_lcsc, "footprint": "R0805"},
                    {"key": "cap_c0g", "title": "0805C0G", "lcsc": c_c0g_lcsc, "footprint": "C0805", "tc": "C0G"},
                    {"key": "cap_x", "title": "C0805-X7R", "lcsc": c_x7r_lcsc, "footprint": "C0805", "tc": "X7R"},
                    {"key": "tp", "title": "5015", "lcsc": tp_lcsc, "footprint": "TEST-SMD_L2.7-W1.0"},
                ],
                "components": [
                    {"dev_key": "op", "part_id": "NE5532DR.2", "designator": "U1", "value": "NE5532DR", "lcsc": "C7426", "x": 200, "y": 420},
                    {"dev_key": "res5", "part_id": "0805W8J", "designator": "R_BIAS1", "value": "10k 5%", "lcsc": r5_lcsc, "x": 160, "y": 260},
                    {"dev_key": "res5", "part_id": "0805W8J", "designator": "R_BIAS2", "value": "10k 5%", "lcsc": r5_lcsc, "x": 240, "y": 260},
                    {"dev_key": "cap_x", "part_id": "C0805", "designator": "C_BIAS", "value": "10u X7R", "lcsc": c_x7r_lcsc, "x": 320, "y": 260},
                    # Intentionally OMIT C_DEC decoupling cap!
                    {"dev_key": "cap_x", "part_id": "C0805", "designator": "C_IN", "value": "470n X7R", "lcsc": c_x7r_lcsc, "x": 400, "y": 260},
                    {"dev_key": "res5", "part_id": "0805W8J", "designator": "R_IN_BIAS", "value": "100k 5%", "lcsc": r5_lcsc, "x": 480, "y": 260},
                    {"dev_key": "res5", "part_id": "0805W8J", "designator": "R_F", "value": "100k 5%", "lcsc": r5_lcsc, "x": 360, "y": 420},
                    {"dev_key": "res5", "part_id": "0805W8J", "designator": "R_G", "value": "10k 5%", "lcsc": r5_lcsc, "x": 440, "y": 420},
                    {"dev_key": "cap_x", "part_id": "C0805", "designator": "C_G", "value": "10u X7R", "lcsc": c_x7r_lcsc, "x": 520, "y": 420},
                    {"dev_key": "res5", "part_id": "0805W8J", "designator": "R_SK1", "value": "30k 5%", "lcsc": r5_lcsc, "x": 600, "y": 420},
                    {"dev_key": "res5", "part_id": "0805W8J", "designator": "R_SK2", "value": "18k 5%", "lcsc": r5_lcsc, "x": 680, "y": 420},
                    {"dev_key": "cap_c0g", "part_id": "0805C0G", "designator": "C_SK1", "value": "10n C0G", "lcsc": c_c0g_lcsc, "tc": "C0G", "x": 760, "y": 420},
                    {"dev_key": "cap_c0g", "part_id": "0805C0G", "designator": "C_SK2", "value": "4n7 C0G", "lcsc": c_c0g_lcsc, "tc": "C0G", "x": 840, "y": 420},
                    {"dev_key": "res5", "part_id": "0805W8J", "designator": "R_LOAD", "value": "100k 5%", "lcsc": r5_lcsc, "x": 920, "y": 420},
                    {"dev_key": "tp", "part_id": "5015", "designator": "U?", "value": "TP", "lcsc": tp_lcsc, "x": 200, "y": 600},
                ],
            }
        ],
    )

    # --- Case W3: Industrial Dual-Supply Precision Board (+5V / VEE(-5V), TPS60403 + INA199B1 + OPA2333 + C0G + TP_* -> 0 FP) ---
    w3_zip = staging_dir / "w3_industrial_dual_rail_zero_fp.eprj3"
    build_wild_eprj3_archive(
        w3_zip,
        project_name="w3_industrial_dual_rail_zero_fp",
        pages=[
            {
                "page_name": "Page1",
                "power_flags": [
                    {"net": "+5V", "kind": "power", "x": 120, "y": 740},
                    {"net": "VEE", "kind": "power", "x": 200, "y": 740},
                    {"net": "AGND", "kind": "ground", "x": 280, "y": 740},
                ],
                "devices": [
                    {"key": "tps", "title": "TPS60403DBVR", "lcsc": "C11338", "footprint": "SOT-23-5"},
                    {"key": "csa", "title": "INA199B1DCKR", "lcsc": "C398920", "footprint": "SC-70-6"},
                    {"key": "esd", "title": "USBLC6-2SC6_C7519", "lcsc": "C7519", "footprint": "SOT-23-6"},
                    {"key": "cap_x", "title": "C0805-X7R", "lcsc": c_x7r_lcsc, "footprint": "C0805", "tc": "X7R"},
                    {"key": "res1", "title": "0805W8F", "lcsc": r1_lcsc, "footprint": "R0805"},
                ],
                "components": [
                    {"dev_key": "tps", "part_id": "TPS60403DBVR", "designator": "U_CP", "value": "TPS60403", "lcsc": "C11338", "x": 200, "y": 420},
                    {"dev_key": "cap_x", "part_id": "C0805", "designator": "C_FLY", "value": "1uF X7R", "lcsc": c_x7r_lcsc, "x": 300, "y": 420},
                    {"dev_key": "cap_x", "part_id": "C0805", "designator": "C_IN_CP", "value": "1uF X7R", "lcsc": c_x7r_lcsc, "x": 400, "y": 420},
                    {"dev_key": "cap_x", "part_id": "C0805", "designator": "C_OUT_CP", "value": "1uF X7R", "lcsc": c_x7r_lcsc, "x": 500, "y": 420},
                    {"dev_key": "csa", "part_id": "INA199B1DCKR", "designator": "U_CSA", "value": "INA199B1", "lcsc": "C398920", "x": 640, "y": 420},
                    {"dev_key": "res1", "part_id": "0805W8F", "designator": "R_SHUNT", "value": "0R1 1%", "lcsc": r1_lcsc, "x": 740, "y": 420},
                    {"dev_key": "esd", "part_id": "USBLC6-2SC6", "designator": "D_ESD1", "value": "USBLC6-2SC6", "lcsc": "C7519", "x": 860, "y": 420},
                ],
            },
            {
                "page_name": "Page2",
                "power_flags": [
                    {"net": "AVCC", "kind": "power", "x": 120, "y": 740},
                    {"net": "AGND", "kind": "ground", "x": 200, "y": 740},
                ],
                "devices": [
                    {"key": "op", "title": "OPA2333AIDR", "lcsc": "C38732", "footprint": "SOP-8"},
                    {"key": "res1", "title": "0805W8F", "lcsc": r1_lcsc, "footprint": "R0805"},
                    {"key": "cap_c0g", "title": "0805C0G", "lcsc": c_c0g_lcsc, "footprint": "C0805", "tc": "C0G"},
                    {"key": "cap_x", "title": "C0805-X7R", "lcsc": c_x7r_lcsc, "footprint": "C0805", "tc": "X7R"},
                    {"key": "tp", "title": "5015", "lcsc": tp_lcsc, "footprint": "TEST-SMD_L2.7-W1.0"},
                ],
                "components": [
                    {"dev_key": "op", "part_id": "OPA2333AIDR.1", "designator": "U1", "value": "OPA2333AIDR", "lcsc": "C38732", "x": 200, "y": 420},
                    {"dev_key": "res1", "part_id": "0805W8F", "designator": "R_BIAS1", "value": "10k 1%", "lcsc": r1_lcsc, "x": 160, "y": 260},
                    {"dev_key": "res1", "part_id": "0805W8F", "designator": "R_BIAS2", "value": "10k 1%", "lcsc": r1_lcsc, "x": 240, "y": 260},
                    {"dev_key": "cap_x", "part_id": "C0805", "designator": "C_BIAS", "value": "10uF X7R", "lcsc": c_x7r_lcsc, "x": 320, "y": 260},
                    {"dev_key": "cap_x", "part_id": "C0805", "designator": "C_DEC", "value": "100n 50V X7R", "lcsc": c_x7r_lcsc, "x": 400, "y": 260},
                    {"dev_key": "cap_x", "part_id": "C0805", "designator": "C_IN", "value": "1uF X7R", "lcsc": c_x7r_lcsc, "x": 480, "y": 260},
                    {"dev_key": "res1", "part_id": "0805W8F", "designator": "R_IN_BIAS", "value": "100k 1%", "lcsc": r1_lcsc, "x": 560, "y": 260},
                    {"dev_key": "res1", "part_id": "0805W8F", "designator": "R_F", "value": "190k 1%", "lcsc": r1_lcsc, "x": 360, "y": 420},
                    {"dev_key": "res1", "part_id": "0805W8F", "designator": "R_G", "value": "10k 1%", "lcsc": r1_lcsc, "x": 440, "y": 420},
                    {"dev_key": "cap_x", "part_id": "C0805", "designator": "C_G", "value": "10uF X7R", "lcsc": c_x7r_lcsc, "x": 520, "y": 420},
                    {"dev_key": "res1", "part_id": "0805W8F", "designator": "R_SK1", "value": "60k 1%", "lcsc": r1_lcsc, "x": 600, "y": 420},
                    {"dev_key": "res1", "part_id": "0805W8F", "designator": "R_SK2", "value": "36k 1%", "lcsc": r1_lcsc, "x": 680, "y": 420},
                    {"dev_key": "cap_c0g", "part_id": "0805C0G", "designator": "C_SK1", "value": "10nF C0G", "lcsc": c_c0g_lcsc, "tc": "C0G", "x": 760, "y": 420},
                    {"dev_key": "cap_c0g", "part_id": "0805C0G", "designator": "C_SK2", "value": "4n7 C0G", "lcsc": c_c0g_lcsc, "tc": "C0G", "x": 840, "y": 420},
                    {"dev_key": "res1", "part_id": "0805W8F", "designator": "R_LOAD", "value": "100k 1%", "lcsc": r1_lcsc, "x": 920, "y": 420},
                    {"dev_key": "tp", "part_id": "5015", "designator": "TP_GND", "value": "GND", "lcsc": tp_lcsc, "x": 200, "y": 600},
                    {"dev_key": "tp", "part_id": "5015", "designator": "TP_VBIAS", "value": "VBIAS", "lcsc": tp_lcsc, "x": 320, "y": 600},
                    {"dev_key": "tp", "part_id": "5015", "designator": "TP_S1", "value": "S1", "lcsc": tp_lcsc, "x": 440, "y": 600},
                    {"dev_key": "tp", "part_id": "5015", "designator": "TP_VOUT", "value": "VOUT", "lcsc": tp_lcsc, "x": 560, "y": 600},
                ],
            },
        ],
    )

    return [
        {
            "case_id": "W1",
            "title": "多页 MCU + 传感器混合信号板",
            "source_path": w1_zip,
            "expected_status": "FAIL",
            "expected_defect_codes": ["CLIPPING_HIGH_RAIL", "FILTER_CAP_DIELECTRIC_X7R", "NON_R2R_LARGE_SWING_RISK"],
            "operating_spec": {"vin_pp_v": 0.084, "target_gain_vv": 50.0, "target_fc_hz": 1000.0, "f_test_hz": 100.0},
            "cal_report": {"status": "PASS", "source": "not_under_test"},
        },
        {
            "case_id": "W2",
            "title": "非标 5V0 电源 + NE5532DR 欠压 + 缺去耦 + U? 位号",
            "source_path": w2_zip,
            "expected_status": "FAIL",
            "expected_defect_codes": [
                "OPAMP_SUPPLY_VIOLATION",
                "MISSING_DECOUPLING_CAP",
                "UNANNOTATED_DESIGNATOR",
                "TEST_POINT_BAD_SILKSCREEN_REF",
            ],
            "operating_spec": {"vin_pp_v": 0.1, "target_gain_vv": 11.0, "target_fc_hz": 1000.0, "f_test_hz": 100.0},
            "cal_report": {"status": "PASS", "source": "not_under_test"},
        },
        {
            "case_id": "W3",
            "title": "工业双电源精密采集板（TPS60403 + INA199B1 + OPA2333 + C0G — 0 误报基线）",
            "source_path": w3_zip,
            "expected_status": "PASS",
            "expected_defect_codes": [],
            "operating_spec": {
                "vin_pp_v": 0.15,
                "target_gain_vv": 20.0,
                "target_fc_hz": 500.0,
                "f_sig_min_hz": 5.0,
                "f_sig_max_hz": 250.0,
                "f_test_hz": 50.0,
            },
            "cal_report": {"status": "PASS", "source": "factory_cal_verified"},
        },
    ]


def audit_wild_eprj3_entry(
    source_path: Path,
    *,
    work_root: Path,
    case_id: str,
    title: str,
    expected_status: str | None = None,
    expected_defect_codes: list[str] | None = None,
    operating_spec: dict[str, Any] | None = None,
    cal_report: dict[str, Any] | None = None,
    validate_format: bool = True,
    mc_trials: int = 30,
    parts_path: Path = DEFAULT_PARTS_PATH,
) -> dict[str, Any]:
    """Audit one external/wild `.eprj3` ZIP or folder in a strictly isolated SHA-256 guarded sandbox."""
    before_hashes = compute_source_hashes(source_path)
    case_work = work_root / case_id
    cloned = clone_project_isolated(source_path, case_work, clone_prefix=f"wild-{case_id.lower()}")
    audit = audit_project(
        cloned,
        work_dir=case_work / "audit_out",
        mode="offline",
        operating_spec=operating_spec,
        cal_report=cal_report,
        mc_trials=mc_trials,
        validate_format=validate_format,
        check_decoupling=True,
        parts_path=parts_path,
    )
    after_hashes = compute_source_hashes(source_path)
    immutable_ok = before_hashes == after_hashes

    found_codes = sorted({d["code"] for d in audit["defects"]})
    exp_codes = expected_defect_codes or []
    matched_expected = all(c in found_codes for c in exp_codes)
    status_match = (expected_status is None) or (audit["overall_status"] == expected_status)
    verdict_ok = immutable_ok and status_match and matched_expected

    ex = audit["extracted_summary"]
    pr = ex.get("power_rails") or {}
    return {
        "case_id": case_id,
        "title": title,
        "source_name": source_path.name,
        "source_immutable_verified": immutable_ok,
        "format_validate_ok": bool((audit.get("format_validate") or {}).get("ok", True)),
        "page_count": int(ex.get("page_count", 1)),
        "pages": ex.get("pages") or [],
        "inferred_vcc_pos_v": pr.get("vcc_pos_v"),
        "inferred_vcc_neg_v": pr.get("vcc_neg_v"),
        "is_dual_supply": bool(pr.get("is_dual_supply", False)),
        "ground_aliases": pr.get("ground_aliases") or [],
        "primary_opamp": ex.get("opamp"),
        "detected_aux_analog_parts": ex.get("detected_aux_analog_parts") or [],
        "ignored_digital_count": len(ex.get("ignored_digital_components") or []),
        "ignored_digital_components": ex.get("ignored_digital_components") or [],
        "filter_cap_dielectrics": ex.get("filter_cap_dielectrics") or {},
        "test_point_designators": ex.get("test_point_designators") or [],
        "overall_status": audit["overall_status"],
        "expected_status": expected_status,
        "defect_count": int(audit["defect_count"]),
        "found_defect_codes": found_codes,
        "expected_defect_codes": exp_codes,
        "red_team_score_100": int(audit["red_team"]["score_100"]),
        "visual_score_100": int(audit["visual_audit"]["score_100"]),
        "spice_status": audit["spice"]["status"],
        "thd_pct": round(float((audit["spice"]["metrics"] or {}).get("thd_pct", 0.0)), 4),
        "mc_yield_pct": round(float(audit["spice"]["monte_carlo_yield_pct"]), 2),
        "benchmark_assertion_pass": verdict_ok,
    }


def _render_summary_md(report: dict[str, Any]) -> str:
    s = report["summary"]
    lines = [
        "# AFE-Pilot v2.0 野生 `.eprj3` 工程多页/非标实战体检汇总（Phase 9C）",
        "",
        f"- **生成时间（UTC）**：`{report['generated_at_utc']}`",
        f"- **模式**：`{report['mode']}`",
        f"- **总计样本数**：`{s['total_cases']}` · **源工程 SHA-256 全部零改动**：`{s['all_source_immutable']}` · "
        f"**`format validate` 全过**：`{s['all_format_valid']}` · **预期判别全命中**：`{s['passed_assertions']}/{s['total_cases']}` · "
        f"**健康工业板 0 误报**：`{s['zero_false_positive_verified']}`",
        "",
        "## 一、野生 `.eprj3` 压测明细对照表",
        "",
        "| 用例 | 场景说明 | 页数 | 推断供电轨 / 地别名 | 主运放 & 扩展模拟器件 | 安全隔离数字件 | 实测状态 (预期) | 检出核心缺陷码 | 红队 / 视觉 | SHA-256 不变 |",
        "| :---: | :--- | :---: | :--- | :--- | :---: | :---: | :--- | :---: | :---: |",
    ]
    for r in report["cases"]:
        rails = f"+{r['inferred_vcc_pos_v']}V" + (f" / {r['inferred_vcc_neg_v']}V" if r["is_dual_supply"] else "")
        gnds = "/".join(r["ground_aliases"]) or "GND"
        aux = ", ".join(r["detected_aux_analog_parts"]) if r["detected_aux_analog_parts"] else "—"
        codes = ", ".join(f"`{c}`" for c in r["found_defect_codes"][:5]) if r["found_defect_codes"] else "无（0 缺陷 / 0 误报）"
        exp_str = f" (预期 `{r['expected_status']}`)" if r.get("expected_status") else ""
        lines.append(
            f"| **{r['case_id']}** | {r['title']} | {r['page_count']} | `{rails}` / `{gnds}` | "
            f"`{r['primary_opamp']}`<br>{aux} | {r['ignored_digital_count']} | "
            f"**{r['overall_status']}**{exp_str} | {codes} | "
            f"{r['red_team_score_100']} / {r['visual_score_100']} | {'PASS' if r['source_immutable_verified'] else 'FAIL'} |"
        )
    lines.extend(
        [
            "",
            "## 二、批量扫描任意外部 `.eprj3` 目录命令",
            "",
            "```powershell",
            "# 运行内置 3 组野生压测样本（W1/W2/W3）",
            ".venv\\Scripts\\python.exe -m engine.wild_eprj3_bench",
            "",
            "# 对任意外部文件夹内全部 .eprj3（ZIP 或解压工程）执行只读隔离批量体检",
            ".venv\\Scripts\\python.exe -m engine.wild_eprj3_bench --input-dir path\\to\\external_eprj3_folder",
            "```",
            "",
        ]
    )
    return "\n".join(lines)


def run_wild_eprj3_benchmark(
    *,
    input_dir: Path | None = None,
    report_json: Path | None = DEFAULT_WILD_REPORT_JSON,
    summary_md: Path | None = DEFAULT_WILD_SUMMARY_MD,
    validate_format: bool = True,
    mc_trials: int = 30,
    parts_path: Path = DEFAULT_PARTS_PATH,
) -> dict[str, Any]:
    """Run either the built-in 3-case wild `.eprj3` stress suite or scan an external `--input-dir`."""
    catalog = load_parts_catalog(parts_path)
    results: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="afe_wild_bench_") as td:
        tmp_root = Path(td)
        work_root = tmp_root / "work"
        work_root.mkdir(parents=True, exist_ok=True)

        if input_dir is not None:
            mode = "external_input_dir"
            src_dir = input_dir.resolve()
            if not src_dir.exists():
                raise FileNotFoundError(f"Input directory not found: {src_dir}")
            # Discover top-level ZIP .eprj3 files or unzipped project folders containing .eprj3 manifests
            candidates: list[Path] = []
            seen_dirs: set[Path] = set()
            for p in sorted(src_dir.rglob("*.eprj3")):
                if p.is_file() and zipfile.is_zipfile(p):
                    candidates.append(p)
                elif p.is_file() and p.parent not in seen_dirs:
                    seen_dirs.add(p.parent)
                    candidates.append(p)
            for idx, cand in enumerate(candidates, start=1):
                results.append(
                    audit_wild_eprj3_entry(
                        cand,
                        work_root=work_root,
                        case_id=f"EXT{idx}",
                        title=f"外部工程 {cand.stem}",
                        validate_format=validate_format,
                        mc_trials=mc_trials,
                        parts_path=parts_path,
                    )
                )
        else:
            mode = "builtin_wild_suite"
            staging = tmp_root / "staging"
            staging.mkdir(parents=True, exist_ok=True)
            cases = _build_builtin_wild_cases(staging, catalog)
            for c in cases:
                results.append(
                    audit_wild_eprj3_entry(
                        c["source_path"],
                        work_root=work_root,
                        case_id=c["case_id"],
                        title=c["title"],
                        expected_status=c["expected_status"],
                        expected_defect_codes=c["expected_defect_codes"],
                        operating_spec=c["operating_spec"],
                        cal_report=c["cal_report"],
                        validate_format=validate_format,
                        mc_trials=mc_trials,
                        parts_path=parts_path,
                    )
                )

    w3 = next((r for r in results if r["case_id"] == "W3"), None)
    summary = {
        "total_cases": len(results),
        "passed_assertions": sum(1 for r in results if r["benchmark_assertion_pass"]),
        "all_source_immutable": all(r["source_immutable_verified"] for r in results) if results else True,
        "all_format_valid": all(r["format_validate_ok"] for r in results) if results else True,
        "zero_false_positive_verified": bool(w3 is not None and w3["overall_status"] == "PASS" and w3["defect_count"] == 0),
    }
    report = {
        "schema_version": "2.0.0",
        "phase": "9C",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "mode": mode,
        "summary": summary,
        "cases": results,
    }

    if report_json is not None:
        report_json.parent.mkdir(parents=True, exist_ok=True)
        report_json.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if summary_md is not None:
        summary_md.parent.mkdir(parents=True, exist_ok=True)
        summary_md.write_text(_render_summary_md(report), encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="AFE-Pilot v2.0 Wild .eprj3 Multi-Page Batch Auditor (Phase 9C).")
    parser.add_argument("--input-dir", type=Path, default=None, help="External directory of .eprj3 ZIP/folders to scan read-only.")
    parser.add_argument("--report-json", type=Path, default=DEFAULT_WILD_REPORT_JSON)
    parser.add_argument("--summary-md", type=Path, default=DEFAULT_WILD_SUMMARY_MD)
    parser.add_argument("--mc-trials", type=int, default=30)
    parser.add_argument("--skip-format-validate", action="store_true")
    args = parser.parse_args()

    rep = run_wild_eprj3_benchmark(
        input_dir=args.input_dir,
        report_json=args.report_json,
        summary_md=args.summary_md,
        validate_format=not args.skip_format_validate,
        mc_trials=args.mc_trials,
    )
    s = rep["summary"]
    print(
        f"[WILD-EPRJ3] Cases={s['total_cases']} | Assertions={s['passed_assertions']}/{s['total_cases']} | "
        f"Immutable={s['all_source_immutable']} | FormatValid={s['all_format_valid']} | ZeroFP={s['zero_false_positive_verified']}"
    )
    for r in rep["cases"]:
        print(
            f"  - {r['case_id']} ({r['page_count']}p, opamp={r['primary_opamp']}, dig_ignored={r['ignored_digital_count']}): "
            f"{r['overall_status']} (defects={r['defect_count']}, RT={r['red_team_score_100']}, Vis={r['visual_score_100']}) -> {r['found_defect_codes']}"
        )
    return 0 if s["passed_assertions"] == s["total_cases"] and s["all_source_immutable"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
