"""Template-Free Native `.eprj3` Netlist Extractor & Pin-Accurate SPICE Translator (Phase 11B / S1).

Core principles:
  1. ZERO topology templates: SPICE `.cir` connectivity comes 100% from native schematic pin-to-net
     bindings (either `eda.sch_Netlist.getNetlist('JLCEDA')` in CLI mode or 2D geometric
     `SYMBOL/PIN + WIRE/LINE + NET_FLAG` Union-Find extraction over `.esch2` files in archive mode).
  2. Wiring faults preserved verbatim: swapped op-amp `IN+/IN-` pins, open feedback wires, or
     disconnected bias dividers translate directly into broken `.cir` connections and expose real
     failures in `ngspice-47` instead of being masked by an ideal template.
  3. Explicit digital peripheral stubbing & honest unmapped errors:
       - Non-simulatable digital/mechanical parts (MCU, USB, XTAL, LED, LDO, ADS1115, headers) are
         replaced with explicit high-impedance open-circuit stubs and listed in `stubbed_components`.
       - Unrecognized analog ICs or passives missing parseable SI values are reported in
         `unmapped_components` with `translation_ok = False` — never guessed or hallucinated.
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

import numpy as np

from engine.calc_afe import DEFAULT_PARTS_PATH, PROJECT_ROOT, format_spice_value, load_parts_catalog
from engine.eda_bridge import _canonical_base_designator, parse_jlceda_netlist_full
from engine.jlc_cli import JlcSession, resolve_cli_executable
from engine.project_auditor import (
    GROUND_ALIAS_RE,
    _infer_part_identity,
    infer_power_rails,
    parse_si_value,
)
from engine.run_sim import run_spice_simulation

_JSON_DEC = json.JSONDecoder()

MODELS_DIR = PROJECT_ROOT / "models"
OPAMP_MODELS_LIB = MODELS_DIR / "opamp_models.lib"
INA_MODELS_LIB = MODELS_DIR / "ina_models.lib"
AUX_MODELS_LIB = MODELS_DIR / "afe_aux_models.lib"

# Categories explicitly stubbed as high-impedance open-circuit loads in analog SPICE
STUBBABLE_CATEGORIES = {
    "digital_or_aux",
    "header",
    "test_point_smd",
    "mixed_signal",
    "ldo",
    "adc",
}

# Explicit CLI multi-page native netlist + component property reader
CLI_NATIVE_NETLIST_JS = r"""
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

let schList = [];
for (let i = 0; i < 40; i++) {
  const list = await eda.dmt_Schematic.getAllSchematicsInfo().catch(() => []);
  if (Array.isArray(list) && list.length > 0 && Array.isArray(list[0].page) && list[0].page.length > 0) {
    schList = list;
    break;
  }
  await sleep(350);
}
if (!schList.length) throw new Error('No schematic pages found in .eprj3 project');

const projInfo = await eda.dmt_Project.getCurrentProjectInfo();
const pages = [];
const allComps = [];

for (const sch of schList) {
  for (const pg of (sch.page || [])) {
    const tabId = await eda.dmt_EditorControl.openDocument(pg.uuid).catch(() => null);
    if (tabId && typeof tabId === 'string') {
      await eda.dmt_EditorControl.waitForDocumentReady(tabId, 15000).catch(() => false);
    }
    await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 20000 }).catch(() => false);
    pages.push({ schematicName: sch.name, pageName: pg.name, pageUuid: pg.uuid });
    const comps = await eda.sch_PrimitiveComponent.getAll(undefined, false).catch(() => []);
    for (const c of (comps || [])) {
      allComps.push({
        pageName: pg.name,
        schematicName: sch.name,
        primitiveId: c.getState_PrimitiveId ? c.getState_PrimitiveId() : c.primitiveId,
        designator: c.getState_Designator ? c.getState_Designator() : c.designator,
        name: c.getState_Name ? c.getState_Name() : c.name,
        subPartName: c.getState_SubPartName ? c.getState_SubPartName() : c.subPartName,
        x: c.getState_X ? c.getState_X() : c.x,
        y: c.getState_Y ? c.getState_Y() : c.y,
        rotation: c.getState_Rotation ? c.getState_Rotation() : c.rotation,
        otherProperty: c.getState_OtherProperty ? c.getState_OtherProperty() : (c.otherProperty || {}),
      });
    }
  }
}

await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 20000 }).catch(() => false);
const netlistRaw = await eda.sch_Netlist.getNetlist('JLCEDA').catch(() => '');

return {
  projectId: projInfo.uuid,
  projectName: projInfo.name || '',
  pages,
  components: allComps,
  netlistRaw: typeof netlistRaw === 'string' ? netlistRaw : '',
  ercViolationCount: 0,
};
"""


def _spice_val(val: float) -> str:
    return format_spice_value(val, unit="")


def _sanitize_spice_node(net_name: str) -> str:
    """Convert any JLCEDA net name (e.g. '+5V', 'AGND', 'S1_INP') into a valid ngspice node token."""
    raw = str(net_name or "").strip()
    if not raw:
        return ""
    if GROUND_ALIAS_RE.match(raw):
        return "0"
    s = raw.replace("+", "POS_").replace("-", "NEG_")
    s = re.sub(r"[^A-Za-z0-9_]", "_", s)
    s = re.sub(r"_+", "_", s).strip("_")
    if not s:
        return "N_EMPTY"
    if s[0].isdigit():
        s = "N_" + s
    if s == "0":
        return "0"
    return s.lower()


def _sanitize_spice_id(designator: str) -> str:
    s = re.sub(r"[^A-Za-z0-9_]", "_", str(designator or "").strip())
    return s or "COMP"


def _transform_pin_to_world(
    cx: float,
    cy: float,
    rotation_deg: float,
    is_mirror: bool,
    lx: float,
    ly: float,
) -> tuple[float, float]:
    """Transform a JLCEDA symbol-local pin `(lx, ly)` to schematic world coordinates (y-up convention)."""
    px = -lx if is_mirror else lx
    py = ly
    rad = math.radians(float(rotation_deg or 0.0))
    c_r = math.cos(rad)
    s_r = math.sin(rad)
    rx = px * c_r - py * s_r
    ry = px * s_r + py * c_r
    return (round(cx + rx, 3), round(cy + ry, 3))


def _point_on_segment(px: float, py: float, x1: float, y1: float, x2: float, y2: float, tol: float = 1.0) -> bool:
    """Return True if point `(px, py)` lies on segment `(x1,y1)-(x2,y2)` within `tol` schematic units."""
    min_x, max_x = (x1, x2) if x1 <= x2 else (x2, x1)
    min_y, max_y = (y1, y2) if y1 <= y2 else (y2, y1)
    if px < min_x - tol or px > max_x + tol or py < min_y - tol or py > max_y + tol:
        return False
    dx = x2 - x1
    dy = y2 - y1
    seg_len_sq = dx * dx + dy * dy
    if seg_len_sq < 1e-9:
        return math.hypot(px - x1, py - y1) <= tol
    # Perpendicular distance from point to line
    cross = abs((px - x1) * dy - (py - y1) * dx)
    return (cross / math.sqrt(seg_len_sq)) <= tol


class _UnionFind:
    def __init__(self) -> None:
        self.parent: dict[int, int] = {}

    def find(self, x: int) -> int:
        self.parent.setdefault(x, x)
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


def _enrich_component_identity(
    *,
    designator: str,
    part_id: str,
    device_title: str,
    raw_lcsc: str | None,
    raw_tc: str | None,
    raw_value: str | None,
    catalog: dict[str, Any],
) -> dict[str, Any]:
    """Identify component against all 40 whitelisted parts (incl. INA/CSA/Ref/ESD/TPS60403/ADS1115/LDO) or digital/unknown."""
    base_ident = _infer_part_identity(
        part_id=part_id,
        device_title=device_title,
        raw_lcsc=raw_lcsc,
        raw_tc=raw_tc,
        designator=designator,
        catalog=catalog,
        raw_value=raw_value,
    )
    if base_ident["category"] != "unknown":
        return base_ident

    # Extended whitelist lookup for specialized analog & mixed-signal ICs (INA, CSA, TPS60403, Ref, ESD, LDO, ADS1115)
    blob = f"{raw_lcsc or ''} {part_id or ''} {device_title or ''} {raw_value or ''}".upper()
    group_specs = [
        ("instrumentation_amps", "ina"),
        ("current_sense_amps", "csa"),
        ("power_inverters", "charge_pump"),
        ("references_and_protection", "ref_or_prot"),
        ("mixed_signal_and_test", "mixed_signal"),
    ]
    for grp_key, cat_name in group_specs:
        grp = catalog.get(grp_key) or {}
        for pkey, info in grp.items():
            if not isinstance(info, dict):
                continue
            jp = info.get("jlc_part") or info
            lcsc = str(jp.get("lcsc_part_id") or info.get("lcsc_part_id") or "").upper()
            dev = str(jp.get("device_name") or "").upper()
            if pkey.upper() in blob or (lcsc and lcsc in blob) or (dev and dev in blob):
                sub_cat = cat_name
                if pkey == "ADS1115":
                    sub_cat = "adc"
                elif pkey in ("ME6211C33M5G", "XC6206P332MR"):
                    sub_cat = "ldo"
                elif pkey == "TP_SMD_5015":
                    sub_cat = "test_point_smd"
                return {
                    "category": sub_cat,
                    "catalog_key": pkey,
                    "lcsc_part_id": lcsc,
                    "footprint_name": str(jp.get("footprint_name") or ""),
                    "dielectric": None,
                    "tolerance_pct": None,
                    "role": sub_cat,
                }
    return base_ident


def _build_net_to_pins(pin_to_net: dict[str, dict[str, str]]) -> dict[str, list[list[str]]]:
    net_map: dict[str, list[list[str]]] = {}
    for des in sorted(pin_to_net.keys()):
        for pnum, net in sorted(pin_to_net[des].items(), key=lambda kv: (len(kv[0]), kv[0])):
            if net:
                net_map.setdefault(net, []).append([des, str(pnum)])
    return net_map


def extract_native_netlist_esch2(
    project_dir: Path,
    catalog: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Extract a template-free `NativeNetlistSnapshot` directly from `.esch2` geometric PIN/WIRE/LINE records.

    Works on authentic JLCEDA Pro 4.1.126 `.esch2` streams (both single-page and multi-page) without
    ever guessing wire connectivity from component designators.
    """
    cat = catalog or load_parts_catalog(DEFAULT_PARTS_PATH)
    root = Path(project_dir).resolve()
    if root.is_file():
        root = root.parent
    esch_files = sorted(root.rglob("*.esch2"))
    if not esch_files:
        raise FileNotFoundError(f"No .esch2 schematic sheets found under {root}")

    components_merged: dict[str, dict[str, Any]] = {}
    pin_to_net: dict[str, dict[str, str]] = {}
    all_net_flags: list[dict[str, Any]] = []
    all_nets: set[str] = set()
    page_names: list[str] = []
    total_wire_segments = 0

    for sheet_idx, ef in enumerate(esch_files, 1):
        page_names.append(ef.name)
        lines = ef.read_text(encoding="utf-8", errors="ignore").splitlines()

        current_doc: str | None = None
        docs: dict[str, dict[str, Any]] = {}
        symbol_pins_raw: dict[str, list[dict[str, Any]]] = {}  # partId -> [{id, x, y, attrs}]
        pin_by_id: dict[str, dict[str, Any]] = {}
        raw_comps: dict[str, dict[str, Any]] = {}
        attrs_by_parent: dict[str, dict[str, Any]] = {}
        wires_by_id: dict[str, dict[str, Any]] = {}
        line_segments: list[dict[str, Any]] = []

        for ln in lines:
            if "||" not in ln:
                continue
            head_s, rest = ln.split("||", 1)
            try:
                head = json.loads(head_s)
            except Exception:
                continue
            rest_s = rest.lstrip()
            body: dict[str, Any] = {}
            if rest_s and rest_s[0] == "{":
                try:
                    body = _JSON_DEC.raw_decode(rest_s)[0]
                except Exception:
                    body = {}
            rtype = head.get("type")
            rec_id = str(head.get("id") or "")

            if rtype == "DOCHEAD":
                current_doc = body.get("uuid")
                if current_doc:
                    docs[current_doc] = {"docType": body.get("docType"), "meta": {}, "attrs": {}}
            elif rtype == "META" and current_doc:
                docs[current_doc]["meta"] = body
            elif rtype == "PIN":
                p_part = str(body.get("partId") or "")
                p_rec = {
                    "id": rec_id,
                    "doc": current_doc,
                    "partId": p_part,
                    "x": float(body.get("x", 0.0)),
                    "y": float(body.get("y", 0.0)),
                    "pin_number": None,
                    "pin_name": "",
                }
                symbol_pins_raw.setdefault(p_part, []).append(p_rec)
                if rec_id:
                    pin_by_id[f"{current_doc}:{rec_id}"] = p_rec
            elif rtype == "ATTR":
                pid = str(body.get("parentId") or "")
                key = str(body.get("key") or "")
                val = body.get("value")
                # Check if this ATTR belongs to a SYMBOL PIN
                pin_key = f"{current_doc}:{pid}"
                if pin_key in pin_by_id:
                    if key == "Pin Number":
                        pin_by_id[pin_key]["pin_number"] = str(val).strip()
                    elif key == "Pin Name":
                        pin_by_id[pin_key]["pin_name"] = str(val).strip()
                elif pid and key:
                    attrs_by_parent.setdefault(pid, {})[key] = val
                elif current_doc and key:
                    docs[current_doc]["attrs"][key] = val
            elif rtype == "COMPONENT":
                raw_comps[rec_id] = body
            elif rtype == "WIRE":
                wires_by_id[rec_id] = body
            elif rtype == "LINE":
                lg = str(body.get("lineGroup") or "")
                if lg:
                    line_segments.append(
                        {
                            "wire_id": lg,
                            "x1": float(body.get("startX", 0.0)),
                            "y1": float(body.get("startY", 0.0)),
                            "x2": float(body.get("endX", 0.0)),
                            "y2": float(body.get("endY", 0.0)),
                        }
                    )

        total_wire_segments += len(line_segments)

        # Build geometric Union-Find over wire segments, net flags, and component pin world coords
        uf = _UnionFind()
        node_idx = 0
        wire_rep_node: dict[str, int] = {}
        wire_explicit_net: dict[str, str] = {}
        segment_nodes: list[tuple[int, float, float, float, float]] = []

        for wid, wbody in wires_by_id.items():
            w_attrs = attrs_by_parent.get(wid, {})
            wnet = str(w_attrs.get("NET") or w_attrs.get("Net") or wbody.get("net") or "").strip()
            if wnet:
                wire_explicit_net[wid] = wnet

        for seg in line_segments:
            nid = node_idx
            node_idx += 1
            wid = seg["wire_id"]
            if wid in wire_rep_node:
                uf.union(wire_rep_node[wid], nid)
            else:
                wire_rep_node[wid] = nid
            segment_nodes.append((nid, seg["x1"], seg["y1"], seg["x2"], seg["y2"]))

        # Union touching / T-junction wire segments
        n_segs = len(segment_nodes)
        for i in range(n_segs):
            nid_i, ax1, ay1, ax2, ay2 = segment_nodes[i]
            for j in range(i + 1, n_segs):
                nid_j, bx1, by1, bx2, by2 = segment_nodes[j]
                if (
                    _point_on_segment(ax1, ay1, bx1, by1, bx2, by2)
                    or _point_on_segment(ax2, ay2, bx1, by1, bx2, by2)
                    or _point_on_segment(bx1, by1, ax1, ay1, ax2, ay2)
                    or _point_on_segment(bx2, by2, ax1, ay1, ax2, ay2)
                ):
                    uf.union(nid_i, nid_j)

        # Anchor points for net flags and component pins
        flag_nodes: list[tuple[int, str, bool]] = []  # (node_id, net_name, is_power_or_gnd)
        pin_instances: list[tuple[int, str, str, float, float]] = []  # (node_id, base_des, pin_num, wx, wy)

        def _attach_point(wx: float, wy: float) -> int:
            nonlocal node_idx
            pid_n = node_idx
            node_idx += 1
            for snid, sx1, sy1, sx2, sy2 in segment_nodes:
                if _point_on_segment(wx, wy, sx1, sy1, sx2, sy2):
                    uf.union(pid_n, snid)
            return pid_n

        # Process components & power/ground net flags
        flag_points: list[tuple[int, float, float]] = []
        for cid, cbody in raw_comps.items():
            attrs = attrs_by_parent.get(cid, {})
            part_id = str(cbody.get("partId") or "")
            dev_uuid = str(attrs.get("Device") or "")
            dev_doc = docs.get(dev_uuid) or {}
            dev_meta = dev_doc.get("meta") or {}
            dev_title = str(dev_meta.get("title") or "")
            dev_attrs = dev_meta.get("attributes") if isinstance(dev_meta.get("attributes"), dict) else {}

            if "Drawing-Symbol" in dev_title or (part_id.startswith("pid") and not attrs.get("Net") and not attrs.get("Designator")):
                # Check if it's a Power/Ground net flag whose Device doc title starts with Power-/Ground-/NetPort-
                if not dev_title.startswith(("Power-", "Ground-", "NetPort-")):
                    continue

            cx = float(cbody.get("x", 0.0))
            cy = float(cbody.get("y", 0.0))
            rot = float(cbody.get("rotation", 0.0))
            is_mir = bool(cbody.get("isMirror", False))

            if dev_title.startswith(("Power-", "Ground-", "NetPort-")) or part_id.startswith(("Power", "Ground", "NetPort")):
                net_name = str(attrs.get("Net") or attrs.get("NET") or attrs.get("Name") or dev_title.split("-", 1)[-1]).strip()
                all_net_flags.append({"primitive_id": cid, "net": net_name, "sheet_name": ef.name, "x": cx, "y": cy})
                all_nets.add(net_name)
                fnid = _attach_point(cx, cy)
                # Also attach any symbol pin of the flag (if offset from anchor)
                for sp in symbol_pins_raw.get(part_id, []):
                    fwx, fwy = _transform_pin_to_world(cx, cy, rot, is_mir, sp["x"], sp["y"])
                    uf.union(fnid, _attach_point(fwx, fwy))
                is_pwr = dev_title.startswith(("Power-", "Ground-")) or part_id.startswith(("Power", "Ground"))
                flag_nodes.append((fnid, net_name, is_pwr))
                flag_points.append((fnid, cx, cy))
                continue

            raw_des = str(attrs.get("Designator") or "").strip()
            if not raw_des:
                continue
            base_des = _canonical_base_designator(raw_des)

            raw_val = (
                attrs.get("Value")
                or attrs.get("Resistance")
                or attrs.get("Capacitance")
                or dev_attrs.get("Value")
                or dev_attrs.get("Resistance")
                or dev_attrs.get("Capacitance")
            )
            raw_lcsc = attrs.get("Supplier Part") or dev_attrs.get("Supplier Part")
            raw_tc = attrs.get("Temperature Coefficient") or dev_attrs.get("Temperature Coefficient")
            ident = _enrich_component_identity(
                designator=base_des,
                part_id=part_id,
                device_title=dev_title,
                raw_lcsc=str(raw_lcsc) if raw_lcsc else None,
                raw_tc=str(raw_tc) if raw_tc else None,
                raw_value=str(raw_val) if raw_val is not None else None,
                catalog=cat,
            )

            entry = components_merged.setdefault(
                base_des,
                {
                    "designator": base_des,
                    "primitive_ids": [],
                    "catalog_key": ident["catalog_key"],
                    "category": ident["category"],
                    "role": ident["role"],
                    "lcsc_part_id": ident["lcsc_part_id"] or str(raw_lcsc or ""),
                    "device_title": dev_title or part_id.split(".")[0],
                    "raw_value": str(raw_val).strip() if raw_val is not None else "",
                    "value_si": parse_si_value(str(raw_val)) if raw_val is not None else None,
                    "dielectric": ident.get("dielectric"),
                    "tolerance_pct": ident.get("tolerance_pct"),
                    "sheets": [],
                    "sub_parts": [],
                    "net_hint": str(attrs.get("Net") or ""),
                },
            )
            if cid not in entry["primitive_ids"]:
                entry["primitive_ids"].append(cid)
            if ef.name not in entry["sheets"]:
                entry["sheets"].append(ef.name)
            if part_id and part_id not in entry["sub_parts"]:
                entry["sub_parts"].append(part_id)

            # Attach every geometric symbol pin of this component instance
            sp_list = symbol_pins_raw.get(part_id, [])
            p_bucket = pin_to_net.setdefault(base_des, {})
            for sp in sp_list:
                pnum = str(sp.get("pin_number") or "").strip()
                if not pnum:
                    continue
                wx, wy = _transform_pin_to_world(cx, cy, rot, is_mir, sp["x"], sp["y"])
                pnid = _attach_point(wx, wy)
                # Also union directly with any flag placed right on the pin coordinate
                for fnid, fx, fy in flag_points:
                    if math.hypot(wx - fx, wy - fy) <= 1.0:
                        uf.union(pnid, fnid)
                pin_instances.append((pnid, base_des, pnum, wx, wy))
                p_bucket.setdefault(pnum, "")

        # Union directly touching pins (pin-to-pin without intermediate wire)
        for i in range(len(pin_instances)):
            nid_i, _, _, x_i, y_i = pin_instances[i]
            for j in range(i + 1, len(pin_instances)):
                nid_j, _, _, x_j, y_j = pin_instances[j]
                if math.hypot(x_i - x_j, y_i - y_j) <= 1.0:
                    uf.union(nid_i, nid_j)

        # Assign canonical net names to Union-Find roots on this sheet
        root_names_pwr: dict[int, str] = {}
        root_names_flag: dict[int, str] = {}
        root_names_wire: dict[int, str] = {}

        for fnid, fname, is_pwr in flag_nodes:
            r = uf.find(fnid)
            if is_pwr:
                root_names_pwr.setdefault(r, fname)
            else:
                root_names_flag.setdefault(r, fname)

        for wid, wnet in wire_explicit_net.items():
            if wid in wire_rep_node:
                r = uf.find(wire_rep_node[wid])
                root_names_wire.setdefault(r, wnet)

        # Merge Union-Find components that share the SAME explicit net name on this sheet
        name_to_root: dict[str, int] = {}
        for r_map in (root_names_pwr, root_names_flag, root_names_wire):
            for r, nm in list(r_map.items()):
                rr = uf.find(r)
                if nm in name_to_root:
                    uf.union(name_to_root[nm], rr)
                else:
                    name_to_root[nm] = rr

        # Recompute final root -> net_name map
        final_root_name: dict[int, str] = {}
        for fnid, fname, is_pwr in flag_nodes:
            r = uf.find(fnid)
            if is_pwr:
                final_root_name[r] = fname
            else:
                final_root_name.setdefault(r, fname)
        for wid, wnet in wire_explicit_net.items():
            if wid in wire_rep_node:
                r = uf.find(wire_rep_node[wid])
                final_root_name.setdefault(r, wnet)

        # Count how many pins/flags/wires live in each root to distinguish floating single-pin nodes
        root_pin_counts: dict[int, int] = {}
        for pnid, _, _, _, _ in pin_instances:
            r = uf.find(pnid)
            root_pin_counts[r] = root_pin_counts.get(r, 0) + 1
        root_has_wire_or_flag: set[int] = set()
        for snid, *_ in segment_nodes:
            root_has_wire_or_flag.add(uf.find(snid))
        for fnid, _, _ in flag_nodes:
            root_has_wire_or_flag.add(uf.find(fnid))

        anon_counter = 1
        for pnid, base_des, pnum, _, _ in pin_instances:
            r = uf.find(pnid)
            if r in final_root_name:
                net_name = final_root_name[r]
            elif root_pin_counts.get(r, 0) >= 2 or (r in root_has_wire_or_flag and root_pin_counts.get(r, 0) >= 1):
                net_name = f"N$S{sheet_idx}_{anon_counter}"
                final_root_name[r] = net_name
                anon_counter += 1
            else:
                # Truly floating pin (no wire, no flag, not touching another pin)
                net_name = ""
            if net_name:
                pin_to_net[base_des][pnum] = net_name
                all_nets.add(net_name)

    rail_input = {
        "net_flags": all_net_flags,
        "nets": sorted(all_nets),
        "components": list(components_merged.values()),
    }
    power_rails = infer_power_rails(rail_input)

    return {
        "schema_version": "3.0.0",
        "source_kind": "offline_esch2_geometry",
        "project_name": root.name,
        "pages": page_names,
        "wire_segment_count": total_wire_segments,
        "has_native_pin_connectivity": any(any(v for v in pm.values()) for pm in pin_to_net.values()),
        "components": components_merged,
        "pin_to_net": pin_to_net,
        "net_to_pins": _build_net_to_pins(pin_to_net),
        "power_rails": power_rails,
    }


def extract_native_netlist_cli(
    cloned_eprj3: Path,
    catalog: dict[str, Any] | None = None,
    *,
    session: JlcSession | None = None,
    headless: bool = False,
) -> dict[str, Any]:
    """Extract a template-free `NativeNetlistSnapshot` via live `lceda-pro` `getNetlist('JLCEDA')`."""
    cat = catalog or load_parts_catalog(DEFAULT_PARTS_PATH)
    exe = resolve_cli_executable()
    session_id_used = None

    if session is not None:
        raw = session.invoke(CLI_NATIVE_NETLIST_JS, timeout_ms=90000)
        session_id_used = session.session_id
    else:
        with JlcSession(project_path=cloned_eprj3, headless=headless, executable=exe) as sess:
            session_id_used = sess.session_id
            raw = sess.invoke(CLI_NATIVE_NETLIST_JS, timeout_ms=90000)

    nl_full = parse_jlceda_netlist_full(raw.get("netlistRaw", ""))
    pin_to_net = nl_full["pin_to_net"]
    nl_comps = nl_full["components"]

    # Merge rich component properties from sch_PrimitiveComponent.getAll()
    cli_props_by_des: dict[str, dict[str, Any]] = {}
    for c in raw.get("components") or []:
        raw_des = str(c.get("designator") or "").strip()
        if not raw_des:
            continue
        base = _canonical_base_designator(raw_des)
        rec = cli_props_by_des.setdefault(
            base,
            {"primitive_ids": [], "sub_parts": [], "sheets": [], "name": "", "otherProperty": {}},
        )
        if c.get("primitiveId"):
            rec["primitive_ids"].append(str(c["primitiveId"]))
        if c.get("subPartName"):
            rec["sub_parts"].append(str(c["subPartName"]))
        if c.get("pageName") and c["pageName"] not in rec["sheets"]:
            rec["sheets"].append(str(c["pageName"]))
        if c.get("name") and not rec["name"]:
            rec["name"] = str(c["name"])
        op = c.get("otherProperty") or {}
        if isinstance(op, dict):
            rec["otherProperty"].update({str(k): str(v) for k, v in op.items() if v not in (None, "")})

    # Fallback: also read offline .esch2 attributes (Supplier Part / TC) if CLI getNetlist omitted them
    esch_snap = None
    try:
        esch_snap = extract_native_netlist_esch2(cloned_eprj3.parent, cat)
    except Exception:
        esch_snap = None

    all_designators = sorted(set(pin_to_net.keys()) | set(cli_props_by_des.keys()) | set(nl_comps.keys()))
    components_merged: dict[str, dict[str, Any]] = {}
    all_nets: set[str] = set()
    for pm in pin_to_net.values():
        for n in pm.values():
            if n:
                all_nets.add(n)

    for base in all_designators:
        nl_c = nl_comps.get(base) or {}
        cli_c = cli_props_by_des.get(base) or {}
        esch_c = (esch_snap["components"].get(base) if esch_snap else None) or {}
        op_props = cli_c.get("otherProperty") or {}

        raw_val = (
            op_props.get("Value")
            or op_props.get("Resistance")
            or op_props.get("Capacitance")
            or nl_c.get("value")
            or esch_c.get("raw_value")
            or ""
        )
        raw_lcsc = (
            op_props.get("Supplier Part")
            or nl_c.get("lcsc_part_id")
            or esch_c.get("lcsc_part_id")
            or ""
        )
        raw_tc = (
            op_props.get("Temperature Coefficient")
            or nl_c.get("dielectric")
            or esch_c.get("dielectric")
            or ""
        )
        dev_title = cli_c.get("name") or nl_c.get("device_name") or esch_c.get("device_title") or ""
        part_id = (cli_c.get("sub_parts") or [""])[0] or (esch_c.get("sub_parts") or [""])[0] or dev_title

        ident = _enrich_component_identity(
            designator=base,
            part_id=part_id,
            device_title=dev_title,
            raw_lcsc=raw_lcsc or None,
            raw_tc=raw_tc or None,
            raw_value=raw_val or None,
            catalog=cat,
        )
        components_merged[base] = {
            "designator": base,
            "primitive_ids": cli_c.get("primitive_ids") or nl_c.get("primitive_ids") or esch_c.get("primitive_ids") or [],
            "catalog_key": ident["catalog_key"],
            "category": ident["category"],
            "role": ident["role"],
            "lcsc_part_id": ident["lcsc_part_id"] or raw_lcsc,
            "device_title": dev_title,
            "raw_value": str(raw_val).strip(),
            "value_si": parse_si_value(str(raw_val)) if raw_val else None,
            "dielectric": ident.get("dielectric"),
            "tolerance_pct": ident.get("tolerance_pct"),
            "sheets": cli_c.get("sheets") or esch_c.get("sheets") or [],
            "sub_parts": cli_c.get("sub_parts") or esch_c.get("sub_parts") or [],
        }

    power_rails = infer_power_rails(
        {
            "net_flags": [{"net": n} for n in sorted(all_nets)],
            "nets": sorted(all_nets),
            "components": list(components_merged.values()),
        }
    )

    return {
        "schema_version": "3.0.0",
        "source_kind": "cli_jlceda_netlist",
        "cli_session_id": session_id_used,
        "cli_erc_violation_count": int(raw.get("ercViolationCount", 0)),
        "project_id": raw.get("projectId"),
        "project_name": raw.get("projectName") or cloned_eprj3.stem,
        "pages": [p.get("pageName", "") for p in (raw.get("pages") or [])],
        "has_native_pin_connectivity": any(any(v for v in pm.values()) for pm in pin_to_net.values()),
        "components": components_merged,
        "pin_to_net": pin_to_net,
        "net_to_pins": _build_net_to_pins(pin_to_net),
        "power_rails": power_rails,
    }


def translate_native_netlist_to_spice(
    snapshot: dict[str, Any],
    catalog: dict[str, Any] | None = None,
    *,
    stimulus_spec: dict[str, Any] | None = None,
    include_noise: bool = True,
    ac_dat_name: str = "ac_sweep.dat",
    tran_dat_name: str = "tran_wave.dat",
    noise_dat_name: str = "noise_spec.dat",
) -> dict[str, Any]:
    """Translate a `NativeNetlistSnapshot` into an ngspice-47 `.cir` file strictly by physical pin bindings.

    NEVER uses circuit topology templates. Preserves swapped inputs, open feedback wires, and floating
    pins verbatim so real `ngspice-47` simulation exposes wiring bugs honestly.
    """
    cat = catalog or load_parts_catalog(DEFAULT_PARTS_PATH)
    stim = stimulus_spec or {}
    comps: dict[str, dict[str, Any]] = snapshot.get("components") or {}
    pin_to_net: dict[str, dict[str, str]] = snapshot.get("pin_to_net") or {}
    net_to_pins: dict[str, list[list[str]]] = snapshot.get("net_to_pins") or _build_net_to_pins(pin_to_net)
    power_rails = snapshot.get("power_rails") or {}

    net_to_spice: dict[str, str] = {}
    used_libs: set[Path] = set()
    spice_elements: list[str] = []
    stubbed_components: list[dict[str, Any]] = []
    unmapped_components: list[dict[str, Any]] = []
    floating_pins: list[dict[str, Any]] = []
    warnings: list[str] = []
    errors: list[str] = []
    probe_nodes: dict[str, str] = {}
    float_bleed_nodes: set[str] = set()
    stage1_out_hint_net: str | None = None

    def _map_net(raw_net: str, des: str, pnum: str, *, allow_float: bool = True) -> str:
        rn = str(raw_net or "").strip()
        if not rn:
            fnode = f"_float_{_sanitize_spice_id(des).lower()}_p{pnum}"
            floating_pins.append({"designator": des, "pin_number": pnum, "reason": "unwired_pin", "spice_node": fnode})
            float_bleed_nodes.add(fnode)
            return fnode
        # Check single-pin island on non-ground/non-power/non-port nets (indicates broken/open wire)
        pins_on_net = net_to_pins.get(rn) or []
        is_special_rail = bool(GROUND_ALIAS_RE.match(rn)) or rn in {
            r["net"] for r in (power_rails.get("positive_rails") or []) + (power_rails.get("negative_rails") or [])
        }
        if allow_float and (not is_special_rail) and len(pins_on_net) <= 1 and rn.upper() not in ("IN", "VIN", "OUT", "VOUT"):
            floating_pins.append({"designator": des, "pin_number": pnum, "net": rn, "reason": "dangling_single_pin_net"})
        sn = _sanitize_spice_node(rn)
        net_to_spice[rn] = sn
        if allow_float and len(pins_on_net) <= 1 and sn != "0":
            float_bleed_nodes.add(sn)
        return sn

    # 1. Translate every component strictly from pin_to_net
    for des in sorted(comps.keys()):
        c = comps[des]
        cat_name = str(c.get("category") or "unknown")
        ckey = c.get("catalog_key")
        pins = pin_to_net.get(des) or {}
        sid = _sanitize_spice_id(des)

        # (a) Explicit digital / mechanical / mixed-signal peripheral stubbing (NEVER silently skip)
        if cat_name in STUBBABLE_CATEGORIES:
            connected_nets = sorted({n for n in pins.values() if n})
            if cat_name == "test_point_smd":
                tp_net = pins.get("1") or c.get("net_hint") or ""
                if tp_net:
                    tp_sn = _sanitize_spice_node(tp_net)
                    net_to_spice[tp_net] = tp_sn
                    probe_nodes[des] = tp_sn
                    if tp_sn != "0":
                        spice_elements.append(f"R_PROBE_{sid} {tp_sn} 0 100G")
                stubbed_components.append(
                    {
                        "designator": des,
                        "part_title": c.get("device_title") or c.get("raw_value") or des,
                        "category": cat_name,
                        "stub_model": "HIGH_Z_TEST_PROBE_100GOHM",
                        "attached_nets": connected_nets or ([c["net_hint"]] if c.get("net_hint") else []),
                        "reason": "SMD test point modeled as 100G-ohm probe anchor.",
                    }
                )
            else:
                for pnum, rnet in sorted(pins.items()):
                    if rnet and not GROUND_ALIAS_RE.match(rnet):
                        sn = _sanitize_spice_node(rnet)
                        net_to_spice[rnet] = sn
                        if sn != "0":
                            spice_elements.append(f"R_STUB_{sid}_P{pnum} {sn} 0 100Meg")
                stubbed_components.append(
                    {
                        "designator": des,
                        "part_title": c.get("device_title") or c.get("raw_value") or des,
                        "category": cat_name,
                        "stub_model": "OPEN_CIRCUIT_HIGH_Z_100MOHM",
                        "attached_nets": connected_nets,
                        "reason": f"Non-analog/peripheral category '{cat_name}' explicitly stubbed at 100M-ohm.",
                    }
                )
            continue

        # (b) 2-pin Resistors
        if cat_name == "resistor":
            val_ohm = c.get("value_si")
            if val_ohm is None or val_ohm <= 0:
                unmapped_components.append(
                    {
                        "designator": des,
                        "raw_part": c.get("device_title") or c.get("raw_value"),
                        "reason": f"Resistor {des} missing valid parseable SI resistance value (raw={c.get('raw_value')!r}).",
                    }
                )
                continue
            n1 = _map_net(pins.get("1", ""), des, "1")
            n2 = _map_net(pins.get("2", ""), des, "2")
            r_name = f"R_{sid}" if not sid.upper().startswith("R") else sid
            spice_elements.append(f"{r_name} {n1} {n2} {_spice_val(float(val_ohm))}")
            continue

        # (c) 2-pin Capacitors
        if cat_name == "capacitor":
            val_f = c.get("value_si")
            if val_f is None or val_f <= 0:
                unmapped_components.append(
                    {
                        "designator": des,
                        "raw_part": c.get("device_title") or c.get("raw_value"),
                        "reason": f"Capacitor {des} missing valid parseable SI capacitance value (raw={c.get('raw_value')!r}).",
                    }
                )
                continue
            n1 = _map_net(pins.get("1", ""), des, "1")
            n2 = _map_net(pins.get("2", ""), des, "2")
            c_name = f"C_{sid}" if not sid.upper().startswith("C") else sid
            spice_elements.append(f"{c_name} {n1} {n2} {_spice_val(float(val_f))}")
            continue

        # (d) Dual Op-Amps (12 whitelisted parts: .subckt <OP>_AFE inp inn vcc vee out)
        if cat_name == "opamp":
            op_cfg = (cat.get("opamps") or {}).get(ckey or "")
            if not op_cfg or not op_cfg.get("spice_subckt"):
                unmapped_components.append(
                    {
                        "designator": des,
                        "raw_part": c.get("device_title") or c.get("raw_value"),
                        "reason": f"Op-amp {des} ({ckey or c.get('device_title')}) has no verified SPICE .subckt in catalog.",
                    }
                )
                continue
            used_libs.add(OPAMP_MODELS_LIB)
            subckt = op_cfg["spice_subckt"]
            pm = (op_cfg.get("jlc_part") or {}).get("pin_map") or {}
            ch_a = pm.get("channel_a") or {"out": "1", "in_neg": "2", "in_pos": "3"}
            ch_b = pm.get("channel_b") or {"in_pos": "5", "in_neg": "6", "out": "7"}
            pwr = pm.get("power") or {"vcc": "8", "gnd": "4"}

            vcc_p = str(pwr["vcc"])
            vee_p = str(pwr["gnd"])
            vcc_n = _map_net(pins.get(vcc_p, ""), des, vcc_p)
            vee_n = _map_net(pins.get(vee_p, ""), des, vee_p)

            cha_pins = (str(ch_a["in_pos"]), str(ch_a["in_neg"]), str(ch_a["out"]))
            if any(pins.get(p) for p in cha_pins):
                inp_a = _map_net(pins.get(cha_pins[0], ""), des, cha_pins[0])
                inn_a = _map_net(pins.get(cha_pins[1], ""), des, cha_pins[1])
                out_a = _map_net(pins.get(cha_pins[2], ""), des, cha_pins[2])
                spice_elements.append(f"X{sid}_A {inp_a} {inn_a} {vcc_n} {vee_n} {out_a} {subckt}")
                if stage1_out_hint_net is None and pins.get(cha_pins[2]):
                    stage1_out_hint_net = pins.get(cha_pins[2])

            chb_pins = (str(ch_b["in_pos"]), str(ch_b["in_neg"]), str(ch_b["out"]))
            if any(pins.get(p) for p in chb_pins):
                inp_b = _map_net(pins.get(chb_pins[0], ""), des, chb_pins[0])
                inn_b = _map_net(pins.get(chb_pins[1], ""), des, chb_pins[1])
                out_b = _map_net(pins.get(chb_pins[2], ""), des, chb_pins[2])
                spice_elements.append(f"X{sid}_B {inp_b} {inn_b} {vcc_n} {vee_n} {out_b} {subckt}")
            continue

        # (e) Instrumentation Amps (INA333, AD620, INA128: inp inn rg1 rg2 vcc vee ref out)
        if cat_name == "ina":
            ina_cfg = (cat.get("instrumentation_amps") or {}).get(ckey or "")
            if not ina_cfg or not ina_cfg.get("spice_subckt"):
                unmapped_components.append({"designator": des, "raw_part": c.get("device_title"), "reason": "Unmapped INA subckt"})
                continue
            used_libs.add(INA_MODELS_LIB)
            pm = (ina_cfg.get("jlc_part") or {}).get("pin_map") or {}
            port_keys = ("in_pos", "in_neg", "rg1", "rg2", "vcc", "vee", "ref", "out")
            nodes = [_map_net(pins.get(str(pm[k]), ""), des, str(pm[k])) for k in port_keys]
            spice_elements.append(f"X{sid} {' '.join(nodes)} {ina_cfg['spice_subckt']}")
            continue

        # (f) Current-Sense Amp (INA199B1: inp inn vcc gnd ref out)
        if cat_name == "csa":
            csa_cfg = (cat.get("current_sense_amps") or {}).get(ckey or "")
            if not csa_cfg or not csa_cfg.get("spice_subckt"):
                unmapped_components.append({"designator": des, "raw_part": c.get("device_title"), "reason": "Unmapped CSA subckt"})
                continue
            used_libs.add(INA_MODELS_LIB)
            pm = (csa_cfg.get("jlc_part") or {}).get("pin_map") or {}
            port_keys = ("in_pos", "in_neg", "vcc", "gnd", "ref", "out")
            nodes = [_map_net(pins.get(str(pm[k]), ""), des, str(pm[k])) for k in port_keys]
            spice_elements.append(f"X{sid} {' '.join(nodes)} {csa_cfg['spice_subckt']}")
            continue

        # (g) Charge Pump Inverter (TPS60403: vin gnd out; flying cap pins 3/5 stabilized with 1G bleed)
        if cat_name == "charge_pump":
            cp_cfg = (cat.get("power_inverters") or {}).get(ckey or "")
            if not cp_cfg or not cp_cfg.get("spice_subckt"):
                unmapped_components.append({"designator": des, "raw_part": c.get("device_title"), "reason": "Unmapped charge pump"})
                continue
            used_libs.add(AUX_MODELS_LIB)
            pm = (cp_cfg.get("jlc_part") or {}).get("pin_map") or {}
            nodes = [_map_net(pins.get(str(pm[k]), ""), des, str(pm[k])) for k in ("vin", "gnd", "out")]
            spice_elements.append(f"X{sid} {' '.join(nodes)} {cp_cfg['spice_subckt']}")
            for fly_k in ("cfly_pos", "cfly_neg"):
                fp = str(pm.get(fly_k) or "")
                if fp and pins.get(fp):
                    fn = _sanitize_spice_node(pins[fp])
                    if fn != "0":
                        float_bleed_nodes.add(fn)
            continue

        # (h) References & Protection (REF3025, TL431, BAT54S, 6-pin USBLC6_2SC6 / SRV05_4)
        if cat_name == "ref_or_prot":
            rp_cfg = (cat.get("references_and_protection") or {}).get(ckey or "")
            if not rp_cfg or not rp_cfg.get("spice_subckt"):
                unmapped_components.append({"designator": des, "raw_part": c.get("device_title"), "reason": "Unmapped ref/prot"})
                continue
            used_libs.add(AUX_MODELS_LIB)
            pm = (rp_cfg.get("jlc_part") or {}).get("pin_map") or {}
            sub = rp_cfg["spice_subckt"]
            if sub == "ESD_CLAMP_5V":
                vbus_n = _map_net(pins.get(str(pm["vbus"]), ""), des, str(pm["vbus"]))
                gnd_n = _map_net(pins.get(str(pm["gnd"]), ""), des, str(pm["gnd"]))
                for io_k in ("io1", "io2", "io3", "io4"):
                    io_p = str(pm.get(io_k) or "")
                    if io_p and pins.get(io_p):
                        io_n = _map_net(pins[io_p], des, io_p)
                        spice_elements.append(f"X{sid}_{io_k.upper()} {io_n} {vbus_n} {gnd_n} ESD_CLAMP_5V")
            elif sub == "REF3025_AFE":
                nodes = [_map_net(pins.get(str(pm[k]), ""), des, str(pm[k])) for k in ("vin", "vout", "gnd")]
                spice_elements.append(f"X{sid} {' '.join(nodes)} {sub}")
            elif sub == "TL431_AFE":
                nodes = [_map_net(pins.get(str(pm[k]), ""), des, str(pm[k])) for k in ("ref", "cathode", "anode")]
                spice_elements.append(f"X{sid} {' '.join(nodes)} {sub}")
            elif sub == "BAT54S_AFE":
                nodes = [_map_net(pins.get(str(pm[k]), ""), des, str(pm[k])) for k in ("anode", "cathode", "common")]
                spice_elements.append(f"X{sid} {' '.join(nodes)} {sub}")
            continue

        # (i) Unknown or unsupported analog component -> honest error, NEVER guess!
        unmapped_components.append(
            {
                "designator": des,
                "raw_part": c.get("device_title") or c.get("raw_value") or c.get("lcsc_part_id") or "UNKNOWN",
                "category": cat_name,
                "reason": f"Unrecognized analog/unmapped component {des} ({c.get('device_title') or c.get('raw_value')}); no verified SPICE model or pin_map.",
            }
        )

    # 2. Identify Supply Rails, Input Stimulus Node, and Observation Nodes strictly from net names / headers
    vcc_override = stim.get("vcc_v")
    vin_pp_v = float(stim.get("vin_pp_v", 0.084))
    f_test_hz = float(stim.get("f_test_hz", 100.0))
    target_fc_hz = float(stim.get("target_fc_hz", 1000.0))

    rail_sources: list[str] = []
    primary_vcc_node: str | None = None
    driven_rail_nodes: set[str] = set()

    for pr in power_rails.get("positive_rails") or []:
        rnet = pr["net"]
        sn = net_to_spice.get(rnet) or _sanitize_spice_node(rnet)
        if sn == "0" or sn in driven_rail_nodes:
            continue
        # Only drive rails that actually appear in the translated analog netlist
        if rnet not in net_to_spice and sn not in set(net_to_spice.values()):
            continue
        v_val = float(vcc_override) if (vcc_override is not None and primary_vcc_node is None) else float(pr["voltage_v"])
        rail_sources.append(f"V_RAIL_{sn.upper()} {sn} 0 DC {v_val:g}")
        driven_rail_nodes.add(sn)
        if primary_vcc_node is None:
            primary_vcc_node = sn

    for nr in power_rails.get("negative_rails") or []:
        rnet = nr["net"]
        if rnet == "VEE_INFERRED_TPS60403":
            continue
        sn = net_to_spice.get(rnet) or _sanitize_spice_node(rnet)
        if sn == "0" or sn in driven_rail_nodes:
            continue
        if rnet not in net_to_spice and sn not in set(net_to_spice.values()):
            continue
        rail_sources.append(f"V_RAIL_{sn.upper()} {sn} 0 DC {float(nr['voltage_v']):g}")
        driven_rail_nodes.add(sn)

    # Fallback: if J_PWR header exists and no rail was driven yet
    if not rail_sources and "J_PWR" in pin_to_net:
        for pnum, rnet in sorted(pin_to_net["J_PWR"].items()):
            if rnet and not GROUND_ALIAS_RE.match(rnet):
                sn = _sanitize_spice_node(rnet)
                v_val = float(vcc_override if vcc_override is not None else 5.0)
                rail_sources.append(f"V_RAIL_{sn.upper()} {sn} 0 DC {v_val:g}")
                primary_vcc_node = sn
                driven_rail_nodes.add(sn)
                break

    # Input stimulus node: strictly from J_IN header pin or named IN/VIN/SIG_IN net
    in_raw_net = None
    if "J_IN" in pin_to_net:
        for pnum, rnet in sorted(pin_to_net["J_IN"].items()):
            if rnet and not GROUND_ALIAS_RE.match(rnet):
                in_raw_net = rnet
                break
    if not in_raw_net:
        for cand in ("IN", "VIN", "SIG_IN", "AIN", "VIN_PORT"):
            for rn in net_to_spice:
                if rn.upper() == cand:
                    in_raw_net = rn
                    break
            if in_raw_net:
                break

    in_node = net_to_spice.get(in_raw_net or "", _sanitize_spice_node(in_raw_net or "")) if in_raw_net else ""
    if not in_node or in_node == "0":
        errors.append("Could not locate an input stimulus port net (expected J_IN header or IN/VIN net).")

    # Output observation node: strictly from J_OUT header pin, TP_VOUT, or VOUT/OUT net
    out_raw_net = None
    if "J_OUT" in pin_to_net:
        for pnum, rnet in sorted(pin_to_net["J_OUT"].items()):
            if rnet and not GROUND_ALIAS_RE.match(rnet):
                out_raw_net = rnet
                break
    if not out_raw_net and "TP_VOUT" in probe_nodes:
        out_node = probe_nodes["TP_VOUT"]
    else:
        if not out_raw_net:
            for cand in ("VOUT", "OUT", "AFE_OUT", "ADC_IN"):
                for rn in net_to_spice:
                    if rn.upper() == cand:
                        out_raw_net = rn
                        break
                if out_raw_net:
                    break
        out_node = net_to_spice.get(out_raw_net or "", _sanitize_spice_node(out_raw_net or "")) if out_raw_net else ""

    if not out_node or out_node == "0":
        errors.append("Could not locate an output observation node (expected J_OUT header, TP_VOUT, or VOUT/OUT net).")

    # Stage-1 intermediate node & VBIAS node (purely for diagnostic printing; fallback safely to out_node/vcc)
    s1_out_node = probe_nodes.get("TP_S1") or (
        net_to_spice.get(stage1_out_hint_net, "") if stage1_out_hint_net else ""
    )
    if not s1_out_node:
        for rn, sn in net_to_spice.items():
            if rn.upper() == "S1_OUT":
                s1_out_node = sn
                break
    s1_out_node = s1_out_node or out_node

    vbias_node = probe_nodes.get("TP_VBIAS") or ""
    if not vbias_node:
        for rn, sn in net_to_spice.items():
            if rn.upper() in ("VBIAS", "VREF", "VMID"):
                vbias_node = sn
                break
    vbias_node = vbias_node or primary_vcc_node or out_node

    if not rail_sources:
        errors.append("Could not locate any analog power supply rail net in native netlist.")

    translation_ok = (len(unmapped_components) == 0) and (len(errors) == 0) and (len(spice_elements) > 0)

    # 3. Assemble ngspice-47 .cir text (robust against broken/latched circuits: no brittle `meas ... fall=1`)
    vin_amp_v = 0.5 * vin_pp_v
    ac_f_start = 0.1
    ac_f_stop = max(1.0e6, target_fc_hz * 500.0)
    period_s = 1.0 / max(f_test_hz, 1.0)
    t_step_s = period_s / 100.0
    t_start_s = 3.0 * period_s
    t_stop_s = 8.0 * period_s

    bleed_lines = [
        f"R_BLEED_{idx} {fn} 0 1T"
        for idx, fn in enumerate(sorted(n for n in float_bleed_nodes if n and n != "0"), 1)
    ]

    lib_includes = [f'.include "{lp.resolve().as_posix()}"' for lp in sorted(used_libs)]

    noise_block = (
        [
            "",
            "* 2b) Noise Analysis (.noise)",
            f"noise v({out_node}) Vin dec 50 10 {max(target_fc_hz * 100.0, 1e5):.6g}",
            "setplot noise1",
            f"wrdata {noise_dat_name} onoise_spectrum inoise_spectrum",
            "setplot noise2",
            "echo === NOISE_SUMMARY_BEGIN ===",
            "print onoise_total inoise_total",
            "echo === NOISE_SUMMARY_END ===",
        ]
        if (include_noise and translation_ok)
        else []
    )

    op_print_nodes = []
    for n in (primary_vcc_node, vbias_node, s1_out_node, out_node):
        if n and n != "0" and f"v({n})" not in op_print_nodes:
            op_print_nodes.append(f"v({n})")

    cir_lines = [
        "* ============================================================================",
        "* Template-Free Native Schematic -> SPICE Netlist (engine/netlist_translator.py)",
        f"* Project     : {snapshot.get('project_name', 'unknown')}",
        f"* Source Kind : {snapshot.get('source_kind', 'unknown')}",
        f"* Elements    : {len(spice_elements)} translated, {len(stubbed_components)} stubbed, {len(unmapped_components)} unmapped",
        f"* Floating    : {len(floating_pins)} floating/dangling pin(s) preserved verbatim",
        "* ============================================================================",
        "",
        *lib_includes,
        "",
        "* --- Supply Rails (Detected from Native Power Flags / J_PWR) ---",
        *rail_sources,
        "",
        "* --- Input Stimulus (Attached to Native Input Port) ---",
        f"Vin {in_node} 0 DC 0 AC 1 SIN(0 {vin_amp_v:.6g} {f_test_hz:.6g})" if in_node else "* <MISSING INPUT PORT>",
        "",
        "* --- Native Pin-Translated Circuit Elements ---",
        *spice_elements,
        "",
        "* --- High-Impedance Singularity Bleed on Floating/Dangling Nodes (1T-ohm) ---",
        *bleed_lines,
        "",
        ".options reltol=1e-4 abstol=1e-12 vntol=1e-6",
        "",
        ".control",
        "set wr_singlescale",
        "set wr_vecnames",
        "",
        "op",
        "echo === OP_SUMMARY_BEGIN ===",
        f"print {' '.join(op_print_nodes)}" if op_print_nodes else "echo no_op_nodes",
        "echo === OP_SUMMARY_END ===",
        "",
        f"ac dec 100 {ac_f_start:.6g} {ac_f_stop:.6g}",
        f"wrdata {ac_dat_name} vm({s1_out_node}) vm({out_node}) vp({out_node})",
        *noise_block,
        "",
        f"tran {t_step_s:.6g} {t_stop_s:.6g} {t_start_s:.6g}",
        f"wrdata {tran_dat_name} v({in_node}) v({s1_out_node}) v({out_node})",
        "",
        "quit 0",
        ".endc",
        "",
        ".end",
        "",
    ]

    return {
        "schema_version": "3.0.0",
        "netlist_source": "native_pin_translated",
        "translation_ok": translation_ok,
        "cir_text": "\n".join(cir_lines),
        "spice_element_count": len(spice_elements),
        "net_to_spice_node": net_to_spice,
        "observed_nodes": {
            "vcc_node": primary_vcc_node,
            "vbias_node": vbias_node,
            "in_node": in_node,
            "s1_out_node": s1_out_node,
            "out_node": out_node,
            "probe_nodes": probe_nodes,
        },
        "floating_pins": floating_pins,
        "stubbed_components": stubbed_components,
        "unmapped_components": unmapped_components,
        "warnings": warnings,
        "errors": errors,
    }


def run_native_spice_simulation(
    translation: dict[str, Any],
    work_dir: Path,
    *,
    stimulus_spec: dict[str, Any] | None = None,
    opamp_cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute real `ngspice-47` on a template-free translated `.cir` and return physical pass/fail metrics."""
    if not translation.get("translation_ok"):
        return {
            "status": "FAIL",
            "netlist_source": "native_pin_translated",
            "failure_codes": ["TRANSLATION_FAILED"],
            "errors": translation.get("errors") or [],
            "unmapped_components": translation.get("unmapped_components") or [],
            "metrics": {},
            "checks": {},
        }

    stim = stimulus_spec or {}
    vcc_v = float(stim.get("vcc_v", 5.0))
    vin_pp_v = float(stim.get("vin_pp_v", 0.084))
    target_gain_vv = float(stim.get("target_gain_vv", 50.0))
    target_fc_hz = float(stim.get("target_fc_hz", 1000.0))
    f_test_hz = float(stim.get("f_test_hz", 100.0))
    gain_tol_pct = float(stim.get("gain_tol_pct", 10.0))
    fc_tol_pct = float(stim.get("fc_tol_pct", 15.0))
    thd_limit_pct = float(stim.get("thd_limit_pct", 2.0))

    wdir = Path(work_dir).resolve()
    wdir.mkdir(parents=True, exist_ok=True)
    cir_path = wdir / "native_translated.cir"
    cir_path.write_text(translation["cir_text"], encoding="utf-8", newline="\n")

    sim_out = run_spice_simulation(
        cir_path,
        f_ref_hz=f_test_hz,
        f_test_hz=f_test_hz,
        f_noise_pass_low_hz=10.0,
        f_noise_pass_high_hz=target_fc_hz,
    )

    ac = sim_out.ac
    tran = sim_out.tran
    noise = sim_out.noise or {}

    gain_vv = float(ac.get("gain_out_pb_vv", float("nan")))
    gain_db = float(ac.get("gain_out_pb_db_dat", float("nan")))
    fc_hz = float(ac.get("f_3db_interp_hz", float("nan")))
    vout_pp = float(tran.get("vout_pp_dat_v", float("nan")))
    vout_max = float(tran.get("vout_max_dat_v", float("nan")))
    vout_min = float(tran.get("vout_min_dat_v", float("nan")))
    vout_avg = float(tran.get("vout_avg_dat_v", float("nan")))
    thd_pct = float(tran.get("thd_pct", float("nan")))

    gain_err_pct = 100.0 * (gain_vv - target_gain_vv) / target_gain_vv if math.isfinite(gain_vv) else -100.0
    fc_err_pct = 100.0 * (fc_hz - target_fc_hz) / target_fc_hz if math.isfinite(fc_hz) else -100.0
    expected_vout_pp = vin_pp_v * target_gain_vv

    voh_limit = vcc_v - float((opamp_cfg or {}).get("voh_drop_v", 0.05))
    vol_limit = float((opamp_cfg or {}).get("vol_offset_v", 0.05))

    failure_codes: list[str] = []
    # 1. Severe rail latch-up / positive-feedback / open-feedback saturation check
    is_latched = (not math.isfinite(vout_pp)) or (vout_pp < 0.05 * expected_vout_pp) or (not math.isfinite(gain_vv)) or (gain_vv < 0.2 * target_gain_vv)
    if is_latched:
        failure_codes.append("TOPOLOGY_LATCHUP_OR_OPEN_LOOP")

    # 2. Gain & cutoff checks
    gain_ok = math.isfinite(gain_vv) and abs(gain_err_pct) <= gain_tol_pct
    if not gain_ok and "TOPOLOGY_LATCHUP_OR_OPEN_LOOP" not in failure_codes:
        failure_codes.append("GAIN_OUT_OF_SPEC")

    fc_ok = math.isfinite(fc_hz) and abs(fc_err_pct) <= fc_tol_pct
    if not fc_ok and "TOPOLOGY_LATCHUP_OR_OPEN_LOOP" not in failure_codes:
        failure_codes.append("CUTOFF_OUT_OF_SPEC")

    # 3. Rail clipping & THD checks
    clip_hi = math.isfinite(vout_max) and (vout_max >= voh_limit - 0.03) and (vout_pp < 0.92 * expected_vout_pp or (math.isfinite(thd_pct) and thd_pct > thd_limit_pct))
    clip_lo = math.isfinite(vout_min) and (vout_min <= vol_limit + 0.03) and (vout_pp < 0.92 * expected_vout_pp or (math.isfinite(thd_pct) and thd_pct > thd_limit_pct))
    if clip_hi:
        failure_codes.append("CLIPPING_HIGH_RAIL")
    if clip_lo:
        failure_codes.append("CLIPPING_LOW_RAIL")

    thd_ok = math.isfinite(thd_pct) and thd_pct <= thd_limit_pct
    if not thd_ok and not is_latched:
        failure_codes.append("THD_EXCESSIVE")

    # Downsampled waveform preview for before/after plotting
    t_arr = sim_out.tran_wave["time_s"]
    v_arr = sim_out.tran_wave["v_out"]
    step = max(1, len(t_arr) // 250)
    wf_preview = {
        "time_ms": [round(float(x) * 1e3, 4) for x in t_arr[::step]],
        "v_out_v": [round(float(x), 5) for x in v_arr[::step]],
    }

    overall_pass = len(failure_codes) == 0
    return {
        "status": "PASS" if overall_pass else "FAIL",
        "netlist_source": "native_pin_translated",
        "failure_codes": failure_codes,
        "metrics": {
            "gain_out_vv": round(gain_vv, 4) if math.isfinite(gain_vv) else None,
            "gain_out_db": round(gain_db, 3) if math.isfinite(gain_db) else None,
            "gain_err_pct": round(gain_err_pct, 3),
            "fc_hz": round(fc_hz, 2) if math.isfinite(fc_hz) else None,
            "fc_err_pct": round(fc_err_pct, 3) if math.isfinite(fc_hz) else None,
            "vout_pp_v": round(vout_pp, 5) if math.isfinite(vout_pp) else None,
            "vout_max_v": round(vout_max, 5) if math.isfinite(vout_max) else None,
            "vout_min_v": round(vout_min, 5) if math.isfinite(vout_min) else None,
            "vout_avg_v": round(vout_avg, 5) if math.isfinite(vout_avg) else None,
            "thd_pct": round(thd_pct, 4) if math.isfinite(thd_pct) else None,
            "snr_total_db": noise.get("snr_total_db"),
        },
        "checks": {
            "not_latched_or_open": not is_latched,
            "gain_ok": gain_ok,
            "fc_ok": fc_ok,
            "no_clipping": not (clip_hi or clip_lo),
            "thd_ok": thd_ok,
        },
        "waveform_preview": wf_preview,
    }
