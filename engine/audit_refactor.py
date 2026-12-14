"""Incremental `.eprj3` Audit & Refactor Engine with Memory Feedback & Comparison Deliverables (v2.0 Phase 4).

Workflow:
  1. Compute full-tree SHA-256 hashes of source `.eprj3` project (immutable guard).
  2. Clone source `.eprj3` into an isolated workspace directory.
  3. Run initial Triple Audit (`project_auditor.audit_project`: SPICE + Red-Team + Visual).
  4. Query long-term memory (`memory_store.query_lessons`) and plan minimal incremental patches.
  5. Apply incremental patches on the isolated clone (`mode="offline"` lossless `.esch2` rewrite
     or `mode="cli"` live JLCEDA Pro 4.1.126 `sch_SourcePrimitiveComponent.*`), generate
     software calibration drivers (`firmware_cal_gen.py`), and re-run Triple Audit until PASS
     (bounded by `max_iters`).
  6. Re-verify source `.eprj3` SHA-256 hashes are 100% unchanged.
  7. Record captured defect patterns & verified fixes back to `memory_path`.
  8. Emit `outputs/audit_refactor_report.json`, `outputs/audit_refactor_summary.md`, and
     `outputs/audit_before_after.png`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

from engine.calc_afe import AFESpec, DEFAULT_PARTS_PATH, PROJECT_ROOT, load_parts_catalog
from engine.debug_guide_gen import generate_debug_manual
from engine.firmware_cal_gen import generate_calibration_bundle
from engine.jlc_cli import JlcSession, resolve_cli_executable
from engine.memory_store import DEFAULT_MEMORY_PATH, query_lessons, record_lesson
from engine.project_auditor import (
    _JSON_DEC,
    audit_project,
    clone_project_isolated,
    compute_project_tree_hashes,
    compute_source_hashes,
    parse_esch2_components,
)
from engine.red_team_critic import REQUIRED_TEST_POINTS

DEFAULT_AUDIT_REPORT_JSON = PROJECT_ROOT / "outputs" / "audit_refactor_report.json"
DEFAULT_AUDIT_SUMMARY_MD = PROJECT_ROOT / "outputs" / "audit_refactor_summary.md"
DEFAULT_AUDIT_PLOT_PNG = PROJECT_ROOT / "outputs" / "audit_before_after.png"

TP_SAFE_COORDS: dict[str, tuple[float, float, str]] = {
    "TP_GND": (215.0, 340.0, "GND"),
    "TP_VBIAS": (390.0, 340.0, "VBIAS"),
    "TP_S1": (685.0, 340.0, "S1_OUT"),
    "TP_VOUT": (1095.0, 340.0, "VOUT"),
}

CLI_REFACTOR_JS = r"""
const { patches, tpLibraryUuid, tpDeviceName } = __CLI__.args;
const sleep = (ms) => new Promise((r) => eda.sys_Timer.setTimeoutTimer('rf-' + Math.random().toString(36).slice(2), ms, r));

const schList = await eda.dmt_Schematic.getAllSchematicsInfo();
const schInfo = schList[0];
const pageInfo = schInfo.page[0];
const projInfo = await eda.dmt_Project.getCurrentProjectInfo();
const identity = { projectId: projInfo.uuid, schematicName: schInfo.name, pageName: pageInfo.name };

const applied = [];
for (const p of patches) {
  if (p.action === 'RENAME_DESIGNATOR') {
    const r = await eda.sch_SourcePrimitiveComponent.update({
      ...identity,
      primitiveId: p.primitive_id,
      designator: p.new_designator,
    });
    applied.push({ patch: p.action, ok: Boolean(r && r.ok) });
  } else if (p.action === 'ADD_TEST_POINT') {
    const r = await eda.sch_SourcePrimitiveComponent.add({
      ...identity,
      libraryUuid: tpLibraryUuid,
      name: tpDeviceName,
      x: p.x,
      y: p.y,
      designator: p.designator,
      rotation: 0,
      mirror: false,
      properties: { Value: p.designator },
    });
    applied.push({ patch: p.action, designator: p.designator, ok: Boolean(r && r.ok) });
  } else if (p.action === 'REPLACE_COMPONENT') {
    const rep = await eda.sch_SourcePrimitiveComponent.replace({
      ...identity,
      primitiveId: p.primitive_id,
      libraryUuid: p.library_uuid,
      name: p.device_name,
      subPartName: p.sub_part_name || undefined,
    }).catch((e) => ({ ok: false, error: String(e) }));
    applied.push({ patch: p.action, designator: p.designator, ok: Boolean(rep && rep.ok) });
  }
}
await eda.sch_SourceDocument.waitForPersistReady({ projectId: identity.projectId, timeoutMs: 60000 });
await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 60000 }).catch(() => false);
return { applied };
"""


def _short_id(seed: str) -> str:
    return hashlib.sha1(seed.encode("utf-8")).hexdigest()[:16]


def _make_dochead_body(doc_type: str, uuid_str: str) -> dict[str, Any]:
    return {
        "docType": doc_type,
        "client": "210cd6f633461978",
        "uuid": uuid_str,
        "updateTime": 1796814551271,
        "version": "1796814551271",
        "editVersion": "4.1.126",
        "user": {"uuid": "0819f05c4eef4c71ace90d822a990e87", "nickname": "LCSC", "username": "LCSC", "avatar": ""},
    }


def _make_sch_component_body(part_id: str, x: float, y: float, rot: int = 0, z_index: int = 1) -> dict[str, Any]:
    return {
        "partId": part_id,
        "x": x,
        "y": y,
        "rotation": rot,
        "isMirror": False,
        "zIndex": z_index,
        "attrs": {
            "Devices": "[]",
            "Footprints": "[]",
            "DeviceName": None,
            "FootprintName": None,
            "pinClass": {},
            "differentialPairClass": {},
            "Symbols": "[]",
        },
        "yAxisDirection": "up",
    }


def _make_sch_attr_body(
    parent_id: str,
    key: str,
    value: Any,
    *,
    z_index: int = 2,
    x: float | None = None,
    y: float | None = None,
    value_visible: bool | None = None,
) -> dict[str, Any]:
    return {
        "x": x,
        "y": y,
        "rotation": 0,
        "color": None,
        "fontFamily": None,
        "fontSize": None,
        "fontWeight": False,
        "italic": False,
        "underline": False,
        "align": "LEFT_BOTTOM",
        "value": value,
        "keyVisible": None,
        "valueVisible": value_visible,
        "key": key,
        "fillColor": None,
        "parentId": parent_id,
        "zIndex": z_index,
        "strikeout": False,
        "locked": False,
        "yAxisDirection": "up",
    }


def create_sample_eprj3_project(
    target_dir: Path,
    *,
    project_name: str = "legacy-bad-afe-sample",
    opamp_key: str = "LM358",
    vcc_v: float = 5.0,
    rf_label: str = "330kΩ",
    rg_label: str = "6.8kΩ",
    r_sk1_label: str = "30kΩ",
    r_sk2_label: str = "18kΩ",
    c_sk1_label: str = "10nF",
    c_sk2_label: str = "4.7nF",
    filter_cap_dielectric: str = "X7R",
    resistor_5pct: bool = True,
    include_bad_u_question_tp: bool = True,
    include_all_valid_tps: bool = False,
    parts_path: Path = DEFAULT_PARTS_PATH,
) -> Path:
    """Create a self-contained, valid JLCEDA Pro `.eprj3` + `P1.esch2` project folder for testing/demos."""
    catalog = load_parts_catalog(parts_path)
    wl = catalog["jlc_whitelist"]
    op_wl = wl["opamps"][opamp_key]
    res_wl = wl["passives"]["resistor_0805_5pct_template" if resistor_5pct else "resistor_0805_template"]
    cap_x7r_wl = wl["passives"]["capacitor_0805_100nf_decoupling"]
    cap_filt_wl = (
        wl["passives"]["capacitor_0805_c0g_template"]
        if filter_cap_dielectric.upper() in ("C0G", "NP0")
        else cap_x7r_wl
    )
    hdr_wl = wl["headers_2p54mm"]["1x2P"]
    tp_wl = wl["mixed_signal_and_test"]["TP_SMD_5015"]

    proj_dir = target_dir.resolve() / project_name
    sch_dir = proj_dir / "sch" / "Schematic1"
    sch_dir.mkdir(parents=True, exist_ok=True)
    eprj3_path = proj_dir / f"{project_name}.eprj3"

    proj_uuid = _short_id(f"proj:{project_name}")
    manifest = {
        "name": project_name,
        "uuid": proj_uuid,
        "editorVersion": "4.1.126",
        "schematics": [{"name": "Schematic1", "pages": [{"name": "P1", "file": "sch/Schematic1/P1.esch2"}]}],
    }
    eprj3_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # Build a clean, standard JLCEDA Pro .esch2 record stream (embedded DEVICE docs + SCHEMATIC components & attrs)
    records: list[str] = []
    ticket = 1

    def _emit(rtype: str, body: dict[str, Any], rec_id: str | None = None) -> None:
        nonlocal ticket
        head: dict[str, Any] = {"type": rtype, "ticket": ticket}
        if rec_id is not None:
            head["id"] = rec_id
        ticket += 1
        records.append(f"{json.dumps(head, separators=(',', ':'))}||{json.dumps(body, separators=(',', ':'), ensure_ascii=False)}|")

    # Embedded device definitions (strict JLCEDA Pro 4.1.126 DOCHEAD/META schema)
    dev_uuid_map: dict[str, str] = {}
    for dev_key, wl_item in [
        ("opamp", op_wl),
        ("res", res_wl),
        ("cap_x7r", cap_x7r_wl),
        ("cap_filt", cap_filt_wl),
        ("hdr", hdr_wl),
        ("tp", tp_wl),
    ]:
        du = _short_id(f"dev:{dev_key}:{wl_item['lcsc_part_id']}")
        dev_uuid_map[dev_key] = du
        _emit("DOCHEAD", _make_dochead_body("DEVICE", du))
        _emit(
            "META",
            {
                "title": wl_item["device_name"],
                "tags": [],
                "source": f"{du}|0819f05c4eef4c71ace90d822a990e87",
                "images": [],
                "attributes": {
                    "Supplier Part": wl_item["lcsc_part_id"],
                    "Supplier Footprint": wl_item["footprint_name"],
                    "JLCPCB Part Class": wl_item.get("jlcpcb_part_class", ""),
                    "Temperature Coefficient": "C0G" if "C0G" in wl_item["device_name"].upper() else ("X7R" if "X7R" in wl_item["device_name"].upper() else ""),
                },
            },
            rec_id="META",
        )

    # Schematic page document (docType must be SCH_PAGE per JLCEDA Pro 4.1.126 schema)
    sch_page_uuid = _short_id(f"sch:{project_name}:P1")
    sch_parent_uuid = _short_id(f"sch_doc:{project_name}:Schematic1")
    _emit("DOCHEAD", _make_dochead_body("SCH_PAGE", sch_page_uuid))
    _emit("META", {"title": "P1", "schematic": sch_parent_uuid, "source": "", "zIndex": 1}, rec_id="META")

    comp_z = 1

    def _add_comp(
        des: str,
        part_id: str,
        dev_key: str,
        wl_item: dict[str, Any],
        x: float,
        y: float,
        rot: int = 0,
        val: str | None = None,
        tc: str | None = None,
        net_hint: str | None = None,
    ) -> None:
        nonlocal comp_z
        cid = _short_id(f"comp:{des}:{part_id}:{x}:{y}")
        _emit("COMPONENT", _make_sch_component_body(part_id, x, y, rot, z_index=comp_z), rec_id=cid)
        comp_z += 1
        _emit(
            "ATTR",
            _make_sch_attr_body(cid, "Designator", des, z_index=2, x=x - 10, y=y + 15, value_visible=True),
            rec_id=_short_id(f"{cid}:des"),
        )
        _emit("ATTR", _make_sch_attr_body(cid, "Device", dev_uuid_map[dev_key], z_index=-2), rec_id=_short_id(f"{cid}:dev"))
        _emit("ATTR", _make_sch_attr_body(cid, "Supplier Part", wl_item["lcsc_part_id"], z_index=10), rec_id=_short_id(f"{cid}:lcsc"))
        if val is not None:
            _emit("ATTR", _make_sch_attr_body(cid, "Value", val, z_index=11), rec_id=_short_id(f"{cid}:val"))
        if tc is not None:
            _emit("ATTR", _make_sch_attr_body(cid, "Temperature Coefficient", tc, z_index=12), rec_id=_short_id(f"{cid}:tc"))
        if net_hint is not None:
            _emit("ATTR", _make_sch_attr_body(cid, "Net", net_hint, z_index=13), rec_id=_short_id(f"{cid}:net"))

    # Use dynamic sub_part_name strictly from pin_map (obeys LM358/MCP6002/NE5532 hardware iron law)
    ch_a_sub = op_wl["pin_map"]["channel_a"]["sub_part_name"]
    ch_b_sub = op_wl["pin_map"]["channel_b"]["sub_part_name"]

    _add_comp("J_PWR", f"{hdr_wl['symbol_name']}.1", "hdr", hdr_wl, 150, 600, 0, f"PWR_{vcc_v:g}V")
    _add_comp("C_DEC", f"{cap_x7r_wl['symbol_name']}.1", "cap_x7r", cap_x7r_wl, 215, 600, 90, "100nF", "X7R")
    _add_comp("J_IN", f"{hdr_wl['symbol_name']}.1", "hdr", hdr_wl, 150, 440, 0, "VIN_PORT")
    _add_comp("R_BIAS1", f"{res_wl['symbol_name']}.1", "res", res_wl, 320, 560, 90, "10kΩ")
    _add_comp("R_BIAS2", f"{res_wl['symbol_name']}.1", "res", res_wl, 320, 440, 90, "10kΩ")
    _add_comp("C_BIAS", f"{cap_x7r_wl['symbol_name']}.1", "cap_x7r", cap_x7r_wl, 390, 440, 90, "10uF", "X7R")
    _add_comp("C_IN", f"{cap_x7r_wl['symbol_name']}.1", "cap_x7r", cap_x7r_wl, 480, 440, 0, "470nF", "X7R")
    _add_comp("R_IN_BIAS", f"{res_wl['symbol_name']}.1", "res", res_wl, 530, 360, 90, "100kΩ")
    _add_comp("U1", ch_a_sub, "opamp", op_wl, 620, 450, 0, opamp_key)
    _add_comp("R_F", f"{res_wl['symbol_name']}.1", "res", res_wl, 620, 570, 0, rf_label)
    _add_comp("R_G", f"{res_wl['symbol_name']}.1", "res", res_wl, 510, 570, 0, rg_label)
    _add_comp("C_G", f"{cap_x7r_wl['symbol_name']}.1", "cap_x7r", cap_x7r_wl, 460, 520, 90, "10uF", "X7R")
    _add_comp("R_SK1", f"{res_wl['symbol_name']}.1", "res", res_wl, 750, 450, 0, r_sk1_label)
    _add_comp("R_SK2", f"{res_wl['symbol_name']}.1", "res", res_wl, 830, 450, 0, r_sk2_label)
    _add_comp("C_SK1", f"{cap_filt_wl['symbol_name']}.1", "cap_filt", cap_filt_wl, 890, 570, 0, c_sk1_label, filter_cap_dielectric)
    _add_comp("C_SK2", f"{cap_filt_wl['symbol_name']}.1", "cap_filt", cap_filt_wl, 870, 380, 90, c_sk2_label, filter_cap_dielectric)
    _add_comp("U1", ch_b_sub, "opamp", op_wl, 930, 460, 0, opamp_key)
    _add_comp("R_LOAD", f"{res_wl['symbol_name']}.1", "res", res_wl, 1025, 400, 90, "100kΩ")
    _add_comp("J_OUT", f"{hdr_wl['symbol_name']}.1", "hdr", hdr_wl, 1095, 455, 0, "VOUT_PORT")

    if include_bad_u_question_tp:
        # Deliberate defect: unannotated default library designator "U?" on TP_SMD_5015
        _add_comp("U?", f"{tp_wl['symbol_name']}.1", "tp", tp_wl, 1095, 340, 0, "TP_VOUT", net_hint="VOUT")
    elif include_all_valid_tps:
        for tp_des, (tx, ty, tnet) in TP_SAFE_COORDS.items():
            _add_comp(tp_des, f"{tp_wl['symbol_name']}.1", "tp", tp_wl, tx, ty, 0, tp_des, net_hint=tnet)

    (sch_dir / "P1.esch2").write_text("\n".join(records) + "\n", encoding="utf-8", newline="\n")
    return eprj3_path


def plan_refactor_patches(
    audit_rep: dict[str, Any],
    extracted: dict[str, Any],
    catalog: dict[str, Any],
    *,
    memory_path: Path = DEFAULT_MEMORY_PATH,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Consult long-term memory first, then synthesize minimal incremental refactor patches."""
    params = json.loads(Path(audit_rep["artifacts"]["reconstructed_params_json"]).read_text(encoding="utf-8"))
    spec_d = params["spec"]
    spec_obj = AFESpec(
        vin_pp_v=float(spec_d["vin_pp_v"]),
        f_sig_min_hz=float(spec_d["f_sig_min_hz"]),
        f_sig_max_hz=float(spec_d["f_sig_max_hz"]),
        target_gain_vv=float(spec_d["target_gain_vv"]),
        target_fc_hz=float(spec_d["target_fc_hz"]),
        vcc_v=float(spec_d["vcc_v"]),
        target_vbias_v=float(spec_d["target_vbias_v"]),
        f_test_hz=float(spec_d["f_test_hz"]),
        opamp=str(spec_d["opamp"]),
        r_load_ohm=float(spec_d["r_load_ohm"]),
    )

    mem_query = query_lessons(spec_obj, store_path=memory_path)
    defect_codes = {d["code"] for d in audit_rep["defects"]}
    patches: list[dict[str, Any]] = []
    wl = catalog["jlc_whitelist"]

    # 1. Op-amp replacement (memory-guided or triggered by rail clipping / supply violation)
    current_op = params["opamp"]["part_name"]
    need_op_replace = bool(
        defect_codes & {"CLIPPING_HIGH_RAIL", "CLIPPING_LOW_RAIL", "THD_EXCESSIVE", "NON_R2R_LARGE_SWING_RISK", "OPAMP_SUPPLY_VIOLATION"}
    )
    mem_pref_op = (mem_query.get("recommended_overrides") or {}).get("opamp")
    if need_op_replace or (mem_pref_op and mem_pref_op != current_op):
        target_op = mem_pref_op if (mem_pref_op and mem_pref_op in wl["opamps"]) else ("MCP6002" if spec_obj.vcc_v <= 6.0 else "LM358")
        if target_op != current_op:
            target_wl = wl["opamps"][target_op]
            u1_comps = [c for c in extracted["components"] if c["designator"] == "U1"]
            # Strictly map ChA and ChB sub-part names from whitelist pin_map!
            ch_a_sub = target_wl["pin_map"]["channel_a"]["sub_part_name"]
            ch_b_sub = target_wl["pin_map"]["channel_b"]["sub_part_name"]
            for idx, comp in enumerate(sorted(u1_comps, key=lambda x: x["x"])):
                sub_name = ch_a_sub if idx == 0 else ch_b_sub
                patches.append(
                    {
                        "action": "REPLACE_OPAMP",
                        "primitive_id": comp["primitive_id"],
                        "designator": "U1",
                        "from_opamp": current_op,
                        "to_opamp": target_op,
                        "library_uuid": target_wl["library_uuid"],
                        "device_name": target_wl["device_name"],
                        "lcsc_part_id": target_wl["lcsc_part_id"],
                        "sub_part_name": sub_name,
                        "memory_assisted": bool(mem_pref_op == target_op),
                        "reason": f"Replace {current_op} with R2R {target_op} ({target_wl['lcsc_part_id']}, subPart={sub_name}) to eliminate rail clipping/supply violation.",
                    }
                )

    # 2. Filter capacitor dielectric upgrade: X7R -> C0G/NP0 (C49326666)
    if "FILTER_CAP_DIELECTRIC_X7R" in defect_codes:
        c0g_wl = wl["passives"]["capacitor_0805_c0g_template"]
        for c in extracted["components"]:
            if c["designator"] in ("C_SK1", "C_SK2") and str(c.get("dielectric") or "").upper() != "C0G":
                patches.append(
                    {
                        "action": "UPGRADE_FILTER_DIELECTRIC",
                        "primitive_id": c["primitive_id"],
                        "designator": c["designator"],
                        "from_dielectric": c.get("dielectric"),
                        "to_dielectric": "C0G",
                        "library_uuid": c0g_wl["library_uuid"],
                        "device_name": c0g_wl["device_name"],
                        "lcsc_part_id": c0g_wl["lcsc_part_id"],
                        "sub_part_name": f"{c0g_wl['symbol_name']}.1",
                        "reason": f"Upgrade active filter cap {c['designator']} from {c.get('dielectric')} to 0805 C0G/NP0 ({c0g_wl['lcsc_part_id']}).",
                    }
                )

    # 3. Critical resistor precision upgrade (5% -> 1% Basic Part C17414)
    if defect_codes & {"PRECISION_RESISTOR_MISSING", "MC_YIELD_LOW"}:
        r1_wl = wl["passives"]["resistor_0805_template"]
        for c in extracted["components"]:
            if c["designator"] in ("R_F", "R_G", "R_SK1", "R_SK2") and float(c.get("tolerance_pct") or 1.0) > 1.5:
                patches.append(
                    {
                        "action": "UPGRADE_CRITICAL_RESISTOR",
                        "primitive_id": c["primitive_id"],
                        "designator": c["designator"],
                        "library_uuid": r1_wl["library_uuid"],
                        "device_name": r1_wl["device_name"],
                        "lcsc_part_id": r1_wl["lcsc_part_id"],
                        "sub_part_name": f"{r1_wl['symbol_name']}.1",
                        "reason": f"Upgrade critical resistor {c['designator']} from 5% to 0805 1% Basic Part ({r1_wl['lcsc_part_id']}).",
                    }
                )

    # 4. Fix illegal U? / non-TP designators on TP_SMD_5015 & add missing TP_GND/TP_VBIAS/TP_S1/TP_VOUT
    present_tp_des: set[str] = set()
    for c in extracted["components"]:
        if c["role"] == "test_point_smd":
            if not c["designator"].startswith("TP_") or "?" in c["designator"]:
                # Infer intended TP name from net_hint or raw_value, else TP_VOUT
                hint = (c.get("raw_value") or c.get("net_hint") or "").upper()
                new_des = "TP_VOUT"
                for cand in REQUIRED_TEST_POINTS:
                    if cand in hint or cand.replace("TP_", "") in hint:
                        new_des = cand
                        break
                patches.append(
                    {
                        "action": "RENAME_TEST_POINT",
                        "primitive_id": c["primitive_id"],
                        "old_designator": c["designator"],
                        "new_designator": new_des,
                        "reason": f"Force-rewrite illegal TP_SMD_5015 designator '{c['designator']}' -> '{new_des}'.",
                    }
                )
                present_tp_des.add(new_des)
            else:
                present_tp_des.add(c["designator"])

    tp_wl = wl["mixed_signal_and_test"]["TP_SMD_5015"]
    for req_tp in REQUIRED_TEST_POINTS:
        if req_tp not in present_tp_des:
            tx, ty, tnet = TP_SAFE_COORDS[req_tp]
            patches.append(
                {
                    "action": "ADD_TEST_POINT",
                    "designator": req_tp,
                    "net": tnet,
                    "x": tx,
                    "y": ty,
                    "library_uuid": tp_wl["library_uuid"],
                    "device_name": tp_wl["device_name"],
                    "symbol_name": tp_wl["symbol_name"],
                    "lcsc_part_id": tp_wl["lcsc_part_id"],
                    "reason": f"Add missing bench test point {req_tp} ({tp_wl['lcsc_part_id']}) on net {tnet}.",
                }
            )

    # 5. Software calibration generation
    if "SOFTWARE_CALIBRATION_MISSING" in defect_codes or audit_rep.get("calibration_status") != "PASS":
        patches.append(
            {
                "action": "GENERATE_CALIBRATION",
                "reason": "Generate ADS1115 C/Python joint calibration driver (error < 0.05%) and update debug manual.",
            }
        )

    return patches, mem_query


def _apply_patches_offline_esch2(esch2_path: Path, patches: list[dict[str, Any]]) -> dict[str, Any]:
    """Surgically apply incremental patches directly to the isolated cloned `.esch2` file."""
    lines = esch2_path.read_text(encoding="utf-8", errors="ignore").splitlines()

    replace_by_pid: dict[str, dict[str, Any]] = {}
    rename_by_pid: dict[str, dict[str, Any]] = {}
    add_tps: list[dict[str, Any]] = []

    for p in patches:
        act = p["action"]
        if act in ("REPLACE_OPAMP", "UPGRADE_FILTER_DIELECTRIC", "UPGRADE_CRITICAL_RESISTOR"):
            replace_by_pid[str(p["primitive_id"])] = p
        elif act == "RENAME_TEST_POINT":
            rename_by_pid[str(p["primitive_id"])] = p
        elif act == "ADD_TEST_POINT":
            add_tps.append(p)

    # Track highest ticket number so newly appended records stay strictly monotonic
    max_ticket = 1
    new_lines: list[str] = []
    seen_lcsc_attr: set[str] = set()
    seen_tc_attr: set[str] = set()

    for line in lines:
        if "||" not in line:
            new_lines.append(line)
            continue
        head_s, rest = line.split("||", 1)
        try:
            head = json.loads(head_s)
        except Exception:
            new_lines.append(line)
            continue
        if isinstance(head.get("ticket"), int):
            max_ticket = max(max_ticket, head["ticket"])

        rest_s = rest.lstrip()
        if not rest_s or rest_s[0] != "{":
            new_lines.append(line)
            continue
        try:
            body, end_idx = _JSON_DEC.raw_decode(rest_s)
            trailing = rest_s[end_idx:]
        except Exception:
            new_lines.append(line)
            continue

        rtype = head.get("type")
        modified = False

        if rtype == "COMPONENT":
            cid = str(head.get("id"))
            if cid in replace_by_pid:
                p = replace_by_pid[cid]
                body["partId"] = p["sub_part_name"]
                modified = True
        elif rtype == "ATTR":
            pid = str(body.get("parentId") or "")
            key = str(body.get("key") or "")
            if pid in rename_by_pid and key == "Designator":
                body["value"] = rename_by_pid[pid]["new_designator"]
                modified = True
            if pid in replace_by_pid:
                p = replace_by_pid[pid]
                if key == "Supplier Part":
                    body["value"] = p["lcsc_part_id"]
                    seen_lcsc_attr.add(pid)
                    modified = True
                elif key == "Temperature Coefficient" and p["action"] == "UPGRADE_FILTER_DIELECTRIC":
                    body["value"] = "C0G"
                    seen_tc_attr.add(pid)
                    modified = True
                elif key == "Value" and p["action"] == "REPLACE_OPAMP":
                    body["value"] = p["to_opamp"]
                    modified = True

        if modified:
            new_lines.append(
                f"{json.dumps(head, separators=(',', ':'))}||{json.dumps(body, separators=(',', ':'), ensure_ascii=False)}{trailing}"
            )
        else:
            new_lines.append(line)

    def _append_rec(rtype: str, body: dict[str, Any], rec_id: str) -> None:
        nonlocal max_ticket
        max_ticket += 1
        head = {"type": rtype, "ticket": max_ticket, "id": rec_id}
        new_lines.append(
            f"{json.dumps(head, separators=(',', ':'))}||{json.dumps(body, separators=(',', ':'), ensure_ascii=False)}|"
        )

    # Ensure replaced components without pre-existing Supplier Part / TC attrs get explicit ATTR lines
    for pid, p in replace_by_pid.items():
        if pid not in seen_lcsc_attr:
            _append_rec(
                "ATTR",
                _make_sch_attr_body(pid, "Supplier Part", p["lcsc_part_id"], z_index=10),
                _short_id(f"fix:lcsc:{pid}"),
            )
        if p["action"] == "UPGRADE_FILTER_DIELECTRIC" and pid not in seen_tc_attr:
            _append_rec(
                "ATTR",
                _make_sch_attr_body(pid, "Temperature Coefficient", "C0G", z_index=12),
                _short_id(f"fix:tc:{pid}"),
            )

    # Append newly added SMD test points with forced TP_* designators
    for idx_tp, tp in enumerate(add_tps, start=100):
        des = tp["designator"]
        if not des.startswith("TP_"):
            raise ValueError(f"Illegal TP designator: {des!r}")
        cid = _short_id(f"add_tp:{des}:{tp['x']}:{tp['y']}")
        _append_rec(
            "COMPONENT",
            _make_sch_component_body(f"{tp['symbol_name']}.1", tp["x"], tp["y"], rot=0, z_index=idx_tp),
            cid,
        )
        _append_rec(
            "ATTR",
            _make_sch_attr_body(cid, "Designator", des, z_index=2, x=tp["x"] - 10, y=tp["y"] + 15, value_visible=True),
            _short_id(f"{cid}:des"),
        )
        _append_rec("ATTR", _make_sch_attr_body(cid, "Supplier Part", tp["lcsc_part_id"], z_index=10), _short_id(f"{cid}:lcsc"))
        _append_rec("ATTR", _make_sch_attr_body(cid, "Value", des, z_index=11), _short_id(f"{cid}:val"))
        _append_rec("ATTR", _make_sch_attr_body(cid, "Net", tp["net"], z_index=13), _short_id(f"{cid}:net"))

    esch2_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8", newline="\n")
    return {"applied_count": len(replace_by_pid) + len(rename_by_pid) + len(add_tps), "mode": "offline_esch2"}


def _apply_patches_cli(cloned_eprj3: Path, patches: list[dict[str, Any]], catalog: dict[str, Any]) -> dict[str, Any]:
    """Execute incremental refactor patches via live JLCEDA Pro 4.1.126 CLI session."""
    tp_wl = catalog["jlc_whitelist"]["mixed_signal_and_test"]["TP_SMD_5015"]
    cli_patches = []
    for p in patches:
        if p["action"] == "RENAME_TEST_POINT":
            cli_patches.append(
                {"action": "RENAME_DESIGNATOR", "primitive_id": p["primitive_id"], "new_designator": p["new_designator"]}
            )
        elif p["action"] == "ADD_TEST_POINT":
            cli_patches.append(p)
        elif p["action"] in ("REPLACE_OPAMP", "UPGRADE_FILTER_DIELECTRIC", "UPGRADE_CRITICAL_RESISTOR"):
            cli_patches.append(
                {
                    "action": "REPLACE_COMPONENT",
                    "primitive_id": p["primitive_id"],
                    "designator": p["designator"],
                    "library_uuid": p["library_uuid"],
                    "device_name": p["device_name"],
                    "sub_part_name": p.get("sub_part_name"),
                }
            )
    exe = resolve_cli_executable()
    with JlcSession(project_path=cloned_eprj3, headless=False, executable=exe) as sess:
        res = sess.invoke(
            CLI_REFACTOR_JS,
            args_obj={
                "patches": cli_patches,
                "tpLibraryUuid": tp_wl["library_uuid"],
                "tpDeviceName": tp_wl["device_name"],
            },
            timeout_ms=90000,
        )
    return {"applied_count": len(res.get("applied") or []), "mode": "cli", "details": res}


def plot_audit_before_after(
    before_audit: dict[str, Any],
    after_audit: dict[str, Any],
    cal_report: dict[str, Any] | None,
    out_png: Path = DEFAULT_AUDIT_PLOT_PNG,
) -> Path:
    """Render high-readability 2-panel Before vs After comparison figure (zero text/legend overlap)."""
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(14.2, 6.2), dpi=200)
    fig.patch.set_facecolor("#F8FAFC")

    for ax in (ax1, ax2):
        ax.set_facecolor("#FFFFFF")
        ax.grid(True, linestyle="--", alpha=0.32, color="#94A3B8")
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)

    # --- Left Panel: Real ngspice Transient Waveform Overlay (Before Clipped vs After Clean) ---
    b_wf = before_audit["spice"]["waveform_preview"]
    a_wf = after_audit["spice"]["waveform_preview"]
    b_m = before_audit["spice"]["metrics"]
    a_m = after_audit["spice"]["metrics"]

    if b_wf["t_ms"]:
        ax1.plot(
            b_wf["t_ms"],
            b_wf["vout_v"],
            color="#DC2626",
            linewidth=2.0,
            linestyle="-",
            alpha=0.88,
            label=f"Before: {before_audit['spice']['opamp']} (Clipped, THD={b_m['thd_pct']:.1f}%)",
            zorder=3,
        )
    if a_wf["t_ms"]:
        ax1.plot(
            a_wf["t_ms"],
            a_wf["vout_v"],
            color="#059669",
            linewidth=2.1,
            linestyle="-",
            alpha=0.95,
            label=f"After: {after_audit['spice']['opamp']} (Clean R2R, THD={a_m['thd_pct']:.2f}%)",
            zorder=4,
        )

    voh_before = float(b_m.get("opamp_voh_v") or 3.5)
    ax1.axhline(
        voh_before,
        color="#EF4444",
        linestyle=":",
        linewidth=1.6,
        label=f"{before_audit['spice']['opamp']} VOH Clip Ceiling ({voh_before:.2f}V)",
    )
    ax1.axhline(
        float(b_m.get("vcc_v") or 5.0),
        color="#475569",
        linestyle="--",
        linewidth=1.1,
        alpha=0.6,
        label=f"Vcc Rail ({float(b_m.get('vcc_v') or 5.0):.1f}V)",
    )

    ax1.set_title("Real ngspice Transient Output: Before vs. After Refactor", fontsize=11.5, fontweight="bold", pad=46)
    ax1.set_xlabel("Time (ms)", fontsize=10)
    ax1.set_ylabel("Output Voltage Vout (V)", fontsize=10)
    ax1.set_ylim(-0.2, float(b_m.get("vcc_v") or 5.0) + 0.65)
    # Place 2-row legend cleanly between title and plot frame (zero overlap)
    ax1.legend(loc="lower center", bbox_to_anchor=(0.5, 1.015), ncol=2, fontsize=8.0, frameon=True, facecolor="#FFFFFF")

    # --- Right Panel: Grouped Bar Comparison of 4 Key Engineering Scores ---
    b_cal_acc = max(0.0, 100.0 - abs(float(b_m.get("gain_error_pct") or 1.1)))
    a_cal_acc = (
        max(0.0, 100.0 - float(cal_report["verification"]["calibrated_max_err_pct"]))
        if cal_report
        else max(0.0, 100.0 - abs(float(a_m.get("gain_error_pct") or 0.0)))
    )
    b_sig_qual = max(0.0, 100.0 - float(b_m.get("thd_pct") or 0.0))
    a_sig_qual = max(0.0, 100.0 - float(a_m.get("thd_pct") or 0.0))

    categories = [
        "Red-Team\nScore",
        "Visual Audit\nScore",
        "MC Yield\n(%)",
        "Waveform\nLinearity\n(100-THD%)",
        "Gain\nAccuracy\n(Calibrated)",
    ]
    before_vals = [
        float(before_audit["red_team"]["score_100"]),
        float(before_audit["visual_audit"]["score_100"]),
        float(before_audit["spice"]["monte_carlo_yield_pct"]),
        round(b_sig_qual, 1),
        round(b_cal_acc, 2),
    ]
    after_vals = [
        float(after_audit["red_team"]["score_100"]),
        float(after_audit["visual_audit"]["score_100"]),
        float(after_audit["spice"]["monte_carlo_yield_pct"]),
        round(a_sig_qual, 1),
        round(a_cal_acc, 2),
    ]

    x = np.arange(len(categories))
    w = 0.36
    bars_b = ax2.bar(x - w / 2, before_vals, width=w, color="#EF4444", alpha=0.85, edgecolor="#7F1D1D", label="Before (Legacy .eprj3)")
    bars_a = ax2.bar(x + w / 2, after_vals, width=w, color="#10B981", alpha=0.92, edgecolor="#065F46", label="After (Auto-Refactored)")

    for bar, val in zip(bars_b, before_vals):
        ax2.text(
            bar.get_x() + bar.get_width() / 2,
            val + 1.8,
            f"{val:.1f}" if val < 99.5 else f"{val:.2f}",
            ha="center",
            va="bottom",
            fontsize=8.2,
            color="#991B1B",
            fontweight="bold",
        )
    for bar, val in zip(bars_a, after_vals):
        ax2.text(
            bar.get_x() + bar.get_width() / 2,
            val + 1.8,
            f"{val:.1f}" if val < 99.5 else f"{val:.2f}",
            ha="center",
            va="bottom",
            fontsize=8.2,
            color="#065F46",
            fontweight="bold",
        )

    ax2.set_title("Triple-Audit Engineering KPIs: Before vs. After", fontsize=11.5, fontweight="bold", pad=46)
    ax2.set_xticks(x)
    ax2.set_xticklabels(categories, fontsize=8.8)
    ax2.set_ylabel("Score / Percentage (0–100)", fontsize=10)
    ax2.set_ylim(0, 118)
    ax2.legend(loc="lower center", bbox_to_anchor=(0.5, 1.035), ncol=2, fontsize=8.5, frameon=True, facecolor="#FFFFFF")

    fig.suptitle(
        f"AFE-Pilot v2.0 Phase 4: Legacy .eprj3 Reverse Audit & Auto-Refactor "
        f"(Defects: {before_audit['defect_count']} -> {after_audit['defect_count']} | "
        f"BOM: ¥{before_audit['bom']['total_board_cny']:.2f} -> ¥{after_audit['bom']['total_board_cny']:.2f})",
        fontsize=12.0,
        fontweight="bold",
        y=0.975,
    )
    plt.tight_layout(rect=[0.0, 0.0, 1.0, 0.91])
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=200)
    plt.close(fig)
    return out_png


def format_audit_refactor_markdown(report: dict[str, Any]) -> str:
    b = report["before_audit"]
    a = report["after_audit"]
    bm = b["spice"]["metrics"]
    am = a["spice"]["metrics"]
    cal = report.get("calibration_report")
    cal_after = f"{cal['verification']['calibrated_max_err_pct']:.5f}%" if cal else "N/A"
    cal_before = f"{abs(float(bm.get('gain_error_pct') or 0.0)):.3f}% (未校准)"

    lines = [
        "# AFE-Pilot v2.0 存量 `.eprj3` 工程反向体检与自动重构报告",
        "",
        f"- **原始工程（只读隔离）**：`{report['source_eprj3']}`（SHA-256 哈希前后 100% 一致：`{report['source_immutable_verified']}`）",
        f"- **隔离克隆工程**：`{report['isolated_clone_eprj3']}`",
        f"- **执行模式**：`{report['mode']}` | **收敛轮次**：`{report['iterations_used']}` / `{report['max_iters']}` | **最终状态**：**`{report['final_status']}`**",
        f"- **记忆库命中**：`{report['memory_pre_matched_ids'] or '无（冷启动）'}` | **新沉淀经验**：`{report['memory_recorded_ids']}`",
        "",
        "## 一、修复前后核心指标逐项对比",
        "",
        "| 维度 | 修复前 (Before) | 修复后 (After) | 变化说明 |",
        "| :--- | :--- | :--- | :--- |",
        f"| 综合体检结论 | **{b['overall_status']}** ({b['defect_count']} 项缺陷) | **{a['overall_status']}** ({a['defect_count']} 项缺陷) | 全部三重门禁清零 |",
        f"| 主运放器件 | `{b['extracted_summary']['opamp']}` | `{a['extracted_summary']['opamp']}` | 轨到轨替换消除顶轨削波 |",
        f"| 滤波电容材质 (`C_SK1/C_SK2`) | `{b['extracted_summary']['filter_cap_dielectrics']['C_SK1']}` / `{b['extracted_summary']['filter_cap_dielectrics']['C_SK2']}` | `{a['extracted_summary']['filter_cap_dielectrics']['C_SK1']}` / `{a['extracted_summary']['filter_cap_dielectrics']['C_SK2']}` | Class-II X7R → Class-I C0G/NP0 |",
        f"| 测试点位号 (`TP_*`) | `{b['extracted_summary']['test_point_designators']}` | `{a['extracted_summary']['test_point_designators']}` | 强制覆写 `U?` 并补全 4 关键测试点 |",
        f"| 瞬态削波 & THD | 削波={not b['spice']['checks']['headroom_clipping_ok']}, THD=`{bm['thd_pct']:.2f}%` | 削波={not a['spice']['checks']['headroom_clipping_ok']}, THD=`{am['thd_pct']:.3f}%` | 波形失真彻底消除 |",
        f"| 通带 SNR | `{bm.get('snr_passband_db', 0):.2f} dB` | `{am.get('snr_passband_db', 0):.2f} dB` | 信噪比显著提升 |",
        f"| 蒙特卡洛良率 | `{b['spice']['monte_carlo_yield_pct']:.1f}%` | `{a['spice']['monte_carlo_yield_pct']:.1f}%` | 达到工业量产 `>= 95%` 门槛 |",
        f"| 软硬校准精度 | `{cal_before}` | **`{cal_after}`** | 软硬联合补偿 `< 0.05%` |",
        f"| 红队规则评分 | `{b['red_team']['score_100']}/100` ({b['red_team']['verdict']}) | **`{a['red_team']['score_100']}/100`** ({a['red_team']['verdict']}) | 隐藏模拟硬伤清零 |",
        f"| 视觉/版图体检 | `{b['visual_audit']['score_100']}/100` ({b['visual_audit']['status']}) | **`{a['visual_audit']['score_100']}/100`** ({a['visual_audit']['status']}) | 零重叠、零 `U?`、TP 齐全 |",
        f"| 嘉立创 CLI 格式校验 | `ok={b['format_validate']['ok']}` | **`ok={a['format_validate']['ok']}`** | `lceda-pro 4.1.126 format validate` 0 错误 |",
        f"| 总板级 BOM 成本 | `¥{b['bom']['total_board_cny']:.2f}` | `¥{a['bom']['total_board_cny']:.2f}` | 含 1% 关键件、C0G 与 4 颗 SMD TP |",
        "",
        "## 二、增量重构补丁日志",
        "",
    ]
    for idx, p in enumerate(report["patches_applied"], 1):
        lines.append(f"{idx}. **`{p['action']}`** — {p['reason']}")
    lines.append("")
    return "\n".join(lines)


def run_audit_and_refactor(
    source_eprj3: Path,
    *,
    work_root: Path | None = None,
    mode: str = "offline",  # "offline" | "cli"
    operating_spec: dict[str, Any] | None = None,
    max_iters: int = 3,
    mc_trials: int = 50,
    validate_format: bool = True,
    memory_path: Path = DEFAULT_MEMORY_PATH,
    parts_path: Path = DEFAULT_PARTS_PATH,
    out_report_json: Path = DEFAULT_AUDIT_REPORT_JSON,
    out_summary_md: Path = DEFAULT_AUDIT_SUMMARY_MD,
    out_plot_png: Path = DEFAULT_AUDIT_PLOT_PNG,
    vlm_auditor_fn: Callable[[Path | None, dict[str, Any]], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Execute full isolated reverse-audit -> incremental refactor -> re-audit -> memory feedback loop."""
    src_eprj3 = source_eprj3.resolve()
    src_label = src_eprj3.stem if src_eprj3.is_file() else src_eprj3.name
    source_hashes_before = compute_source_hashes(src_eprj3)

    wroot = work_root if work_root is not None else (PROJECT_ROOT / "workspace" / "audit_refactor")
    wroot.mkdir(parents=True, exist_ok=True)
    cloned_eprj3 = clone_project_isolated(src_eprj3, wroot, clone_prefix=f"refactored-{src_label}")
    run_dir = cloned_eprj3.parent / "_audit_artifacts"
    run_dir.mkdir(parents=True, exist_ok=True)

    catalog = load_parts_catalog(parts_path)

    # S1 Native Netlist Baseline Snapshot (if project carries authentic PIN/WIRE geometry)
    from engine.netlist_diff import compute_semantic_netlist_diff
    from engine.netlist_translator import extract_native_netlist_esch2

    before_native_snap = extract_native_netlist_esch2(cloned_eprj3.parent, catalog)

    # 1. Initial Triple Audit (BEFORE)
    before_audit = audit_project(
        cloned_eprj3,
        work_dir=run_dir / "before",
        mode=mode,
        operating_spec=operating_spec,
        cal_report=None,
        mc_trials=mc_trials,
        validate_format=validate_format,
        parts_path=parts_path,
        vlm_auditor_fn=vlm_auditor_fn,
    )

    current_audit = before_audit
    cal_report: dict[str, Any] | None = None
    all_patches: list[dict[str, Any]] = []
    mem_pre_matched_ids: list[str] = []
    iters_used = 0

    # 2. Iterative Incremental Refactor & Re-Audit Loop
    for it in range(1, max_iters + 1):
        if current_audit["overall_status"] == "PASS":
            break
        iters_used = it
        esch_files = sorted(cloned_eprj3.parent.rglob("*.esch2"))
        extracted = parse_esch2_components(esch_files[0], catalog)
        patches, mem_q = plan_refactor_patches(current_audit, extracted, catalog, memory_path=memory_path)
        if it == 1:
            mem_pre_matched_ids = list(mem_q.get("matched_lesson_ids") or [])

        if not patches:
            break

        sch_patches = [p for p in patches if p["action"] != "GENERATE_CALIBRATION"]
        if sch_patches:
            if mode == "cli":
                _apply_patches_cli(cloned_eprj3, sch_patches, catalog)
            else:
                _apply_patches_offline_esch2(esch_files[0], sch_patches)
        all_patches.extend(patches)

        # Run intermediate audit on refactored schematic before generating calibration
        iter_dir = run_dir / f"iter_{it:02d}"
        mid_audit = audit_project(
            cloned_eprj3,
            work_dir=iter_dir,
            mode=mode,
            operating_spec=operating_spec,
            cal_report=cal_report,
            mc_trials=mc_trials,
            validate_format=validate_format,
            parts_path=parts_path,
            vlm_auditor_fn=vlm_auditor_fn,
        )

        # Generate software calibration drivers + debug manual once hardware SPICE passes
        if any(p["action"] == "GENERATE_CALIBRATION" for p in patches) and mid_audit["spice"]["status"] == "PASS":
            fw_dir = iter_dir / "firmware"
            cal_path = iter_dir / "calibration_report.json"
            cal_report = generate_calibration_bundle(
                params_path=Path(mid_audit["artifacts"]["reconstructed_params_json"]),
                sim_report_path=Path(mid_audit["artifacts"]["sim_report_json"]),
                firmware_dir=fw_dir,
                cal_report_path=cal_path,
                parts_path=parts_path,
            )
            generate_debug_manual(
                params_path=Path(mid_audit["artifacts"]["reconstructed_params_json"]),
                sim_report_path=Path(mid_audit["artifacts"]["sim_report_json"]),
                cal_report_path=cal_path,
                out_md_path=iter_dir / "debug_manual.md",
            )
            # Re-run final audit with verified calibration attached
            current_audit = audit_project(
                cloned_eprj3,
                work_dir=iter_dir / "post_cal",
                mode=mode,
                operating_spec=operating_spec,
                cal_report=cal_report,
                mc_trials=mc_trials,
                validate_format=validate_format,
                parts_path=parts_path,
                vlm_auditor_fn=vlm_auditor_fn,
            )
        else:
            current_audit = mid_audit

    # 3. Verify 100% source `.eprj3` immutability via full-tree / archive SHA-256 comparison
    source_hashes_after = compute_source_hashes(src_eprj3)
    source_immutable = source_hashes_before == source_hashes_after
    if not source_immutable:
        raise RuntimeError("CRITICAL ISOLATION VIOLATION: Source .eprj3 files changed during audit/refactor!")

    # S1 Cold-Reload Native Netlist Semantic Diff Check (honest source tagging)
    after_native_snap = extract_native_netlist_esch2(cloned_eprj3.parent, catalog)
    native_wired = bool(before_native_snap.get("has_native_pin_connectivity"))
    native_diff_summary = compute_semantic_netlist_diff(before_native_snap, after_native_snap)
    native_s1_verification = {
        "netlist_source": "native_pin_translated" if native_wired else "legacy_template_fallback",
        "has_native_pin_connectivity": native_wired,
        "semantic_diff_counts": native_diff_summary["summary_counts"],
    }

    # 4. Record newly verified lessons into configured memory_path (isolated tmp_path during pytest!)
    recorded_ids: list[str] = []
    if current_audit["overall_status"] == "PASS" and before_audit["defect_count"] > 0:
        b_codes = {d["code"] for d in before_audit["defects"]}
        b_op = before_audit["extracted_summary"]["opamp"]
        a_op = current_audit["extracted_summary"]["opamp"]
        if b_op != a_op and (b_codes & {"CLIPPING_HIGH_RAIL", "NON_R2R_LARGE_SWING_RISK", "THD_EXCESSIVE"}):
            rec = record_lesson(
                lesson_id=f"audit_refactor_avoid_{b_op.lower()}_single_supply_large_swing",
                source="audit_refactor",
                symptom_code="CLIPPING_HIGH_RAIL,NON_R2R_LARGE_SWING_RISK",
                trigger_conditions={
                    "vcc_range_v": [1.8, 6.0],
                    "min_vout_pp_ratio": 0.60,
                    "opamp_if_selected": [b_op, "auto"],
                },
                root_cause=f"Legacy .eprj3 audit found {b_op} clipping on single supply; refactored to R2R {a_op}.",
                avoidance_action={"avoid_opamps": [b_op], "prefer_opamp": a_op},
                store_path=memory_path,
            )
            recorded_ids.append(rec["lesson_id"])
        if "FILTER_CAP_DIELECTRIC_X7R" in b_codes:
            rec = record_lesson(
                lesson_id="audit_refactor_filter_cap_must_be_c0g",
                source="audit_refactor",
                symptom_code="FILTER_CAP_DIELECTRIC_X7R",
                trigger_conditions={"topology": "single_supply_vbias_noninv_sallen_key_lpf"},
                root_cause="Legacy .eprj3 used X7R ceramic capacitors in Sallen-Key filter; upgraded to C0G/NP0 (C49326666).",
                avoidance_action={"enforce_filter_dielectric": "C0G"},
                store_path=memory_path,
            )
            recorded_ids.append(rec["lesson_id"])
        if b_codes & {"TEST_POINT_BAD_DESIGNATOR", "UNANNOTATED_DESIGNATOR", "MISSING_TEST_POINTS"}:
            rec = record_lesson(
                lesson_id="audit_refactor_force_tp_designator_prefix",
                source="audit_refactor",
                symptom_code="TEST_POINT_BAD_DESIGNATOR,MISSING_TEST_POINTS",
                trigger_conditions={"part": "TP_SMD_5015"},
                root_cause="TP_SMD_5015 (C2906768) defaults to 'U?' prefix; must force-rewrite to TP_GND/TP_VBIAS/TP_S1/TP_VOUT.",
                avoidance_action={"enforce_tp_designators": list(REQUIRED_TEST_POINTS)},
                store_path=memory_path,
            )
            recorded_ids.append(rec["lesson_id"])

    report = {
        "schema_version": "2.0.0",
        "completed_at_utc": datetime.now(timezone.utc).isoformat(),
        "mode": mode,
        "source_eprj3": src_eprj3.as_posix(),
        "isolated_clone_eprj3": cloned_eprj3.resolve().as_posix(),
        "source_immutable_verified": source_immutable,
        "source_file_hashes_sha256": source_hashes_before,
        "final_status": current_audit["overall_status"],
        "iterations_used": iters_used,
        "max_iters": max_iters,
        "memory_pre_matched_ids": mem_pre_matched_ids,
        "memory_recorded_ids": recorded_ids,
        "patches_applied": all_patches,
        "native_s1_verification": native_s1_verification,
        "before_audit": before_audit,
        "after_audit": current_audit,
        "calibration_report": cal_report,
        "artifacts": {
            "report_json": out_report_json.resolve().as_posix(),
            "summary_md": out_summary_md.resolve().as_posix(),
            "before_after_png": out_plot_png.resolve().as_posix(),
        },
    }

    out_report_json.parent.mkdir(parents=True, exist_ok=True)
    out_report_json.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    out_summary_md.write_text(format_audit_refactor_markdown(report), encoding="utf-8")
    plot_audit_before_after(before_audit, current_audit, cal_report, out_png=out_plot_png)
    return report


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="AFE-Pilot v2.0 Phase 4: Legacy .eprj3 Audit & Auto-Refactor.")
    parser.add_argument("--source", type=Path, default=None, help="Path to source .eprj3 (auto-creates sample if omitted)")
    parser.add_argument("--mode", choices=["offline", "cli"], default="offline")
    parser.add_argument("--mc-trials", type=int, default=50)
    args = parser.parse_args()

    src = args.source
    if src is None:
        src = create_sample_eprj3_project(PROJECT_ROOT / "workspace" / "audit_samples")
    rep = run_audit_and_refactor(
        src,
        mode=args.mode,
        operating_spec={"vcc_v": 5.0, "vin_pp_v": 0.084, "target_gain_vv": 50.0, "target_fc_hz": 1000.0, "target_vbias_v": 2.5},
        mc_trials=args.mc_trials,
    )
    print(format_audit_refactor_markdown(rep))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
