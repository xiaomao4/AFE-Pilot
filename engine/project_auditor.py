"""Isolated `.eprj3` reverse-engineering parser & Triple Engineering Auditor (v2.0 Phase 4).

Core capabilities:
  1. Strict isolation: clones any target `.eprj3` folder project into an isolated workspace
     and tracks full-tree SHA-256 hashes to prove ZERO mutation of the original project.
  2. Dual-mode extraction:
       - `mode="offline"` (default for deterministic CI/pytest): losslessly parses `.eprj3` +
         `sch/**/*.esch2` JSON record streams via `raw_decode` and validates format via
         `lceda-pro format validate --lenient true`.
       - `mode="cli"` (live JLCEDA Pro 4.1.126 HALF_OFFLINE): opens the isolated clone via
         `JlcSession`, reads components via `sch_PrimitiveComponent.getAll`, netlist via
         `sch_Netlist.getNetlist`, ERC via `sch_Drc.check`, and exports PNG preview via
         `sch_ManufactureData.getPngFile`.
  3. Triple Audit Closed Loop:
       - Pillar 1: Real `ngspice-47` physical simulation (.op/.ac/.tran/.noise) + Monte Carlo
       - Pillar 2: Red-Team Engineering Critic (`engine/red_team_critic.py`)
       - Pillar 3: Deterministic schematic/visual geometry audit + pluggable VLM hook
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
import shutil
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import numpy as np

from engine.calc_afe import (
    DEFAULT_PARTS_PATH,
    PROJECT_ROOT,
    AFESpec,
    evaluate_opamp_prechecks,
    load_parts_catalog,
)
from engine.eda_bridge import parse_jlceda_netlist
from engine.jlc_cli import JlcSession, resolve_cli_executable, run_cli
from engine.monte_carlo import build_tolerance_map, estimate_bom_cost_cny, extract_nominal_passives, run_monte_carlo
from engine.netlist_gen import DEFAULT_MODELS_PATH, generate_netlist_text
from engine.red_team_critic import REQUIRED_TEST_POINTS, run_red_team_audit
from engine.run_sim import run_spice_simulation
from engine.verify_sim import VerificationThresholds, verify_simulation

_JSON_DEC = json.JSONDecoder()

CLI_REVERSE_READ_JS = r"""
const sleep = (ms) => new Promise((r) => eda.sys_Timer.setTimeoutTimer('ar-' + Math.random().toString(36).slice(2), ms, r));

let schInfo = null;
for (let i = 0; i < 30; i++) {
  const list = await eda.dmt_Schematic.getAllSchematicsInfo().catch(() => []);
  if (Array.isArray(list) && list.length > 0 && Array.isArray(list[0].page) && list[0].page.length > 0) {
    schInfo = list[0];
    break;
  }
  await sleep(400);
}
if (!schInfo) throw new Error('No schematic page found in isolated .eprj3 clone');
const pageInfo = schInfo.page[0];
const tabId = await eda.dmt_EditorControl.openDocument(pageInfo.uuid);
if (tabId) await eda.dmt_EditorControl.waitForDocumentReady(tabId, 25000).catch(() => false);
await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 30000 }).catch(() => false);

const projInfo = await eda.dmt_Project.getCurrentProjectInfo();
const comps = await eda.sch_PrimitiveComponent.getAll(undefined, false).catch(() => []);
const compList = [];
for (const c of (comps || [])) {
  compList.push({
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

const drcViolations = await eda.sch_Drc.check(true, false, true).catch(() => []);
const netlistRaw = await eda.sch_Netlist.getNetlist('JLCEDA').catch(() => '');

let previewBase64 = null;
try {
  const file = await eda.sch_ManufactureData.getPngFile('audit_preview', { width: 2000 });
  if (file) {
    const dataUrl = await new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result || ''));
      reader.onerror = () => reject(new Error('FileReader failed'));
      reader.readAsDataURL(file);
    });
    previewBase64 = dataUrl.includes(',') ? dataUrl.split(',')[1] : dataUrl;
  }
} catch (_) {
  previewBase64 = null;
}

return {
  identity: {
    projectId: projInfo.uuid,
    schematicName: schInfo.name,
    pageName: pageInfo.name,
  },
  components: compList,
  ercViolationCount: Array.isArray(drcViolations) ? drcViolations.length : 0,
  netlistRaw: typeof netlistRaw === 'string' ? netlistRaw : '',
  previewBase64,
};
"""


def compute_project_tree_hashes(project_dir: Path) -> dict[str, str]:
    """Compute deterministic SHA-256 hashes of every file inside an `.eprj3` project folder."""
    root = project_dir.resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Project directory not found: {root}")
    hashes: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            rel = p.relative_to(root).as_posix()
            hashes[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return hashes


def compute_source_hashes(source_eprj3: Path) -> dict[str, str]:
    """Compute SHA-256 hashes of either a ZIP-archived `.eprj3`/`.epro` file or a folder-based `.eprj3` project."""
    src = source_eprj3.resolve()
    if not src.exists():
        raise FileNotFoundError(f"Source .eprj3 path not found: {src}")
    if src.is_file() and zipfile.is_zipfile(src):
        return {src.name: hashlib.sha256(src.read_bytes()).hexdigest()}
    if src.is_dir():
        return compute_project_tree_hashes(src)
    return compute_project_tree_hashes(src.parent)


def _safe_extract_zip(zip_path: Path, dst_dir: Path) -> None:
    """Safely extract a `.eprj3`/`.epro` ZIP archive with Zip-Slip path traversal protection."""
    dst_root = dst_dir.resolve()
    dst_root.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            member_path = Path(member.filename)
            if member_path.is_absolute() or ".." in member_path.parts:
                raise ValueError(f"Unsafe ZIP entry path rejected: {member.filename!r}")
            target = (dst_root / member_path).resolve()
            if dst_root != target and dst_root not in target.parents:
                raise ValueError(f"Zip-Slip path traversal rejected: {member.filename!r}")
            if member.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(member, "r") as fin, target.open("wb") as fout:
                    shutil.copyfileobj(fin, fout)


def clone_project_isolated(
    source_eprj3: Path,
    target_root: Path,
    *,
    clone_prefix: str = "audit-clone",
) -> Path:
    """Clone an entire `.eprj3` project (folder OR ZIP archive) into an isolated directory without touching source."""
    src_file = source_eprj3.resolve()
    if not src_file.exists():
        raise FileNotFoundError(f"Source .eprj3 not found: {src_file}")

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    dst_name = f"{clone_prefix}-{stamp}"
    dst_dir = target_root.resolve() / dst_name
    dst_dir.parent.mkdir(parents=True, exist_ok=True)

    if src_file.is_file() and zipfile.is_zipfile(src_file):
        extract_tmp = target_root.resolve() / f"_unpack-{stamp}"
        try:
            _safe_extract_zip(src_file, extract_tmp)
            manifests = sorted(extract_tmp.rglob("*.eprj3"))
            if not manifests:
                raise FileNotFoundError(f"No .eprj3 manifest found inside ZIP archive: {src_file.name}")
            src_manifest = manifests[0]
            shutil.copytree(src_manifest.parent, dst_dir)
            old_manifest = dst_dir / src_manifest.name
        finally:
            if extract_tmp.exists():
                shutil.rmtree(extract_tmp, ignore_errors=True)
    else:
        if src_file.is_dir():
            manifests = sorted(src_file.glob("*.eprj3"))
            if not manifests:
                raise FileNotFoundError(f"No .eprj3 manifest found in folder: {src_file}")
            src_file = manifests[0]
        src_dir = src_file.parent
        shutil.copytree(src_dir, dst_dir)
        old_manifest = dst_dir / src_file.name

    new_manifest = dst_dir / f"{dst_name}.eprj3"
    if old_manifest.exists() and old_manifest != new_manifest:
        old_manifest.rename(new_manifest)

    if new_manifest.exists():
        try:
            data = json.loads(new_manifest.read_text(encoding="utf-8"))
            if isinstance(data, dict) and "name" in data:
                data["name"] = dst_name
                new_manifest.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
    return new_manifest


def validate_esch2_files(project_dir: Path) -> dict[str, Any]:
    """Run offline `lceda-pro format validate --lenient true` on all `.esch2` files in project_dir."""
    esch_files = sorted(project_dir.rglob("*.esch2"))
    if not esch_files:
        return {"ok": False, "error": "No .esch2 files found", "files": []}
    try:
        exe = resolve_cli_executable()
    except Exception as exc:
        return {"ok": True, "skipped": True, "reason": str(exc), "files": [f.as_posix() for f in esch_files]}

    results: list[dict[str, Any]] = []
    all_ok = True
    for ef in esch_files:
        env = run_cli(
            ["format", "validate", "--file", ef.resolve().as_posix(), "--lenient", "true"],
            executable=exe,
            timeout_s=30,
        )
        val = env.get("value") or {}
        f_ok = bool(env.get("ok")) and bool(val.get("ok"))
        if not f_ok:
            all_ok = False
        results.append(
            {
                "file": ef.resolve().as_posix(),
                "ok": f_ok,
                "summary": val.get("summary") or {},
                "problem_count": len(val.get("problems") or []),
            }
        )
    return {"ok": all_ok, "skipped": False, "files": results}


def parse_si_value(raw: str | None) -> float | None:
    """Parse human-readable passive values including European shorthand & trailing specs.

    Supported examples:
      - Standard: '330kΩ', '6.8k', '10nF', '4.7n', '10uF', '0.1u', '100n'
      - European shorthand: '4k7' (4700), '10k5' (10500), '1M2' (1.2e6), '47R' (47),
        '0R1' (0.1), 'R10' (0.1), '4u7' (4.7e-6), '2n2' (2.2e-9), '4p7' (4.7e-12)
      - Trailing ratings/dielectrics: '100n 50V X7R', '10nF C0G ±1%', '4k7 1% 0805'
    """
    if not raw:
        return None
    text = str(raw).strip()
    if not text:
        return None
    # Take the first whitespace-separated token that starts with a digit or R (e.g. '4k7 1% 0805' -> '4k7')
    token = text.split()[0]
    s = token.replace("Ω", "").replace("ohm", "").replace("OHM", "").replace("F", "").replace("f", "")
    s = s.replace("µ", "u").replace("μ", "u").strip()
    scale_map = {
        "": 1.0,
        "R": 1.0,
        "r": 1.0,
        "Meg": 1e6,
        "MEG": 1e6,
        "M": 1e6,
        "k": 1e3,
        "K": 1e3,
        "m": 1e-3,
        "u": 1e-6,
        "n": 1e-9,
        "p": 1e-12,
    }
    # 1. Leading-R shorthand: 'R10' -> 0.1, 'R47' -> 0.47
    m_lead_r = re.match(r"^[Rr](\d+)$", s)
    if m_lead_r:
        return float(f"0.{m_lead_r.group(1)}")

    # 2. European infix shorthand: '4k7', '10k5', '4n7', '2u2', '47R5', '0R1'
    m_eu = re.match(r"^([+-]?\d+)(Meg|MEG|M|k|K|m|u|n|p|R|r)(\d+)$", s)
    if m_eu:
        whole, pref, frac = m_eu.group(1), m_eu.group(2), m_eu.group(3)
        return float(f"{whole}.{frac}") * scale_map[pref]

    # 3. Standard numeric + optional SI prefix (including '47R' / '100R')
    m = re.match(r"^([+-]?\d+(?:\.\d+)?)\s*(Meg|MEG|M|k|K|m|u|n|p|R|r)?$", s)
    if not m:
        return None
    num = float(m.group(1))
    pref = m.group(2) or ""
    return num * scale_map.get(pref, 1.0)


DIGITAL_OR_AUX_KEYWORDS = (
    "STM32",
    "ESP32",
    "ATMEGA",
    "RP2040",
    "GD32",
    "NRF52",
    "MCU",
    "CH340",
    "CP2102",
    "FT232",
    "USB",
    "TYPE-C",
    "TYPE_C",
    "AMS1117",
    "XC6206",
    "ME6211",
    "LM1117",
    "LDO",
    "CRYSTAL",
    "XTAL",
    "OSCILLATOR",
    "LED",
    "TACT",
    "SWITCH",
    "BUTTON",
    "KEY_",
    "BOOT",
    "RESET",
)

POSITIVE_RAIL_ALIASES: list[tuple[re.Pattern[str], float | None]] = [
    # Explicit voltage in rail name: +5V, 5V0, VCC_5V, VDD_5V, +3V3, 3V3, 3.3V, +12V, +15V
    (re.compile(r"^(?:\+)?(\d+)[Vv](\d+)$"), None),
    (re.compile(r"^(?:\+)?(?:VCC|VDD|AVCC|AVDD|VCCA|VDDA|VBUS|VIN|PWR)[_\-]?(\d+(?:\.\d+)?)[Vv]$", re.I), None),
    (re.compile(r"^(?:\+)?(?:VCC|VDD|AVCC|AVDD|VCCA|VDDA|VBUS|VIN|PWR)[_\-]?(\d+)[Vv](\d+)$", re.I), None),
    (re.compile(r"^(?:\+)?(\d+(?:\.\d+)?)[Vv]$"), None),
    # Generic analog positive rail aliases defaulting to 5.0V when no numeric suffix is given
    (re.compile(r"^(?:VCC|AVCC|AVDD|VCCA|VDDA|V_ANA|VCC_ANA)$", re.I), 5.0),
]

NEGATIVE_RAIL_ALIASES: list[tuple[re.Pattern[str], float | None]] = [
    (re.compile(r"^-(\d+)[Vv](\d+)$"), None),
    (re.compile(r"^-(\d+(?:\.\d+)?)[Vv]$"), None),
    (re.compile(r"^(?:VEE|AVEE|VSS_NEG|V_NEG|VNEG)[_\-]?(\d+(?:\.\d+)?)[Vv]$", re.I), None),
    (re.compile(r"^(?:VEE|AVEE|VSS_NEG|V_NEG|VNEG)$", re.I), -5.0),
]

GROUND_ALIAS_RE = re.compile(r"^(?:GND|AGND|DGND|PGND|GND_ANA|GND_DIG|VSS|AVSS|COM|0V)$", re.I)


def infer_power_rails(extracted: dict[str, Any]) -> dict[str, Any]:
    """Normalize wild power/ground net aliases (e.g. +5V, 5V0, AVCC, +3V3, -5V, VEE, AGND)."""
    raw_nets: list[str] = []
    for nf in extracted.get("net_flags") or []:
        n = str(nf.get("net") or "").strip()
        if n:
            raw_nets.append(n)
    for n in extracted.get("nets") or []:
        ns = str(n or "").strip()
        if ns:
            raw_nets.append(ns)
    # Deduplicate preserving order
    seen: set[str] = set()
    unique_nets: list[str] = []
    for n in raw_nets:
        if n not in seen:
            seen.add(n)
            unique_nets.append(n)

    pos_rails: list[dict[str, Any]] = []
    neg_rails: list[dict[str, Any]] = []
    gnd_aliases: list[str] = []

    for net in unique_nets:
        if GROUND_ALIAS_RE.match(net):
            gnd_aliases.append(net)
            continue

        matched_neg = False
        for pat, default_v in NEGATIVE_RAIL_ALIASES:
            m = pat.match(net)
            if m:
                if default_v is not None:
                    v_val = float(default_v)
                elif len(m.groups()) == 2:
                    v_val = -float(f"{m.group(1)}.{m.group(2)}")
                else:
                    v_val = -float(m.group(1))
                neg_rails.append({"net": net, "voltage_v": round(v_val, 3)})
                matched_neg = True
                break
        if matched_neg:
            continue

        for pat, default_v in POSITIVE_RAIL_ALIASES:
            m = pat.match(net)
            if m:
                if default_v is not None:
                    v_val = float(default_v)
                elif len(m.groups()) == 2:
                    v_val = float(f"{m.group(1)}.{m.group(2)}")
                else:
                    v_val = float(m.group(1))
                pos_rails.append({"net": net, "voltage_v": round(v_val, 3)})
                break

    # Prefer explicit numeric analog/positive rails (e.g. +5V, 5V0, +3V3) over generic VCC default
    explicit_pos = [r for r in pos_rails if re.search(r"\d", r["net"])]
    analog_pos = [r for r in explicit_pos if r["voltage_v"] >= 4.5] or explicit_pos or pos_rails
    vcc_pos_v = float(analog_pos[0]["voltage_v"]) if analog_pos else None
    vcc_neg_v = float(neg_rails[0]["voltage_v"]) if neg_rails else 0.0

    # If TPS60403 inverter is present without explicit numeric negative net, infer -vcc_pos_v
    has_tps60403 = any(
        c.get("catalog_key") == "TPS60403" for c in (extracted.get("components") or [])
    )
    if has_tps60403 and vcc_neg_v == 0.0 and vcc_pos_v is not None:
        vcc_neg_v = -abs(vcc_pos_v)
        neg_rails.append({"net": "VEE_INFERRED_TPS60403", "voltage_v": round(vcc_neg_v, 3)})

    is_dual = vcc_neg_v < -0.1
    span_v = (vcc_pos_v - vcc_neg_v) if (vcc_pos_v is not None) else None
    return {
        "positive_rails": pos_rails,
        "negative_rails": neg_rails,
        "ground_aliases": sorted(set(gnd_aliases)),
        "vcc_pos_v": vcc_pos_v,
        "vcc_neg_v": round(vcc_neg_v, 3),
        "total_supply_span_v": round(span_v, 3) if span_v is not None else None,
        "is_dual_supply": is_dual,
        "has_charge_pump_tps60403": has_tps60403,
    }


def _infer_part_identity(
    part_id: str,
    device_title: str,
    raw_lcsc: str | None,
    raw_tc: str | None,
    designator: str,
    catalog: dict[str, Any],
    raw_value: str | None = None,
) -> dict[str, Any]:
    """Match an extracted schematic component to the v4.0.0 tiered whitelist or isolate digital peripherals.

    Priority: explicit instance `Supplier Part` (LCSC) & `part_id` take precedence over
    embedded `device_title` so incremental component replacements resolve unambiguously.
    """
    wl = catalog["jlc_whitelist"]
    lcsc_up = (raw_lcsc or "").strip().upper()
    pid_up = (part_id or "").strip().upper()
    val_up = (raw_value or "").strip().upper()
    des_up = (designator or "").strip().upper()
    primary_blob = f"{lcsc_up} {pid_up}".strip()
    full_blob = f"{primary_blob} {device_title} {val_up}".upper()

    # 0. SMD Test Point TP_SMD_5015 (check early so TP_* never gets misclassified)
    tp_wl = (wl.get("mixed_signal_and_test") or {}).get("TP_SMD_5015") or {}
    if (
        "5015" in full_blob
        or (tp_wl.get("lcsc_part_id") and tp_wl["lcsc_part_id"].upper() in full_blob)
        or "TEST-SMD" in full_blob
        or des_up.startswith("TP_")
    ):
        return {
            "category": "test_point_smd",
            "catalog_key": "TP_SMD_5015",
            "lcsc_part_id": tp_wl.get("lcsc_part_id", "C2906768"),
            "footprint_name": tp_wl.get("footprint_name", "TEST-SMD_L2.7-W1.0"),
            "dielectric": None,
            "role": "test_point_smd",
        }

    # 1. Dual op-amps (check exact instance LCSC / partId first, longest key first to avoid LM358_BASIC vs LM358 collision)
    op_items = sorted(wl["opamps"].items(), key=lambda kv: len(kv[0]), reverse=True)
    for blob_check in (primary_blob, full_blob):
        for op_key, op_wl in op_items:
            lcsc_id = str(op_wl["lcsc_part_id"]).upper()
            dev_name = str(op_wl["device_name"]).upper()
            base_token = op_key.upper().replace("_BASIC", "")
            if (
                (lcsc_up and lcsc_up == lcsc_id)
                or op_key.upper() in blob_check
                or lcsc_id in blob_check
                or dev_name in blob_check
                or (base_token == op_key.upper() and base_token in blob_check)
            ):
                # Map LM358_BASIC to canonical LM358 if top-level catalog['opamps'] uses LM358_BASIC or LM358
                resolved_key = op_key if op_key in catalog.get("opamps", {}) else base_token
                return {
                    "category": "opamp",
                    "catalog_key": resolved_key,
                    "lcsc_part_id": op_wl["lcsc_part_id"],
                    "footprint_name": op_wl["footprint_name"],
                    "dielectric": None,
                    "role": "opamp",
                }

    # 2. Instrumentation amplifiers (INA333, AD620, INA128)
    for ina_key, ina_wl in sorted((wl.get("instrumentation_amps") or {}).items(), key=lambda kv: len(kv[0]), reverse=True):
        if (
            ina_key.upper() in full_blob
            or str(ina_wl.get("lcsc_part_id", "")).upper() in full_blob
            or str(ina_wl.get("device_name", "")).upper() in full_blob
        ):
            return {
                "category": "instrumentation_amp",
                "catalog_key": ina_key,
                "lcsc_part_id": ina_wl["lcsc_part_id"],
                "footprint_name": ina_wl["footprint_name"],
                "dielectric": None,
                "role": "instrumentation_amp",
            }

    # 2b. Current-sense amplifiers (INA199B1)
    for csa_key, csa_wl in sorted((wl.get("current_sense_amps") or {}).items(), key=lambda kv: len(kv[0]), reverse=True):
        if (
            csa_key.upper() in full_blob
            or "INA199" in full_blob
            or str(csa_wl.get("lcsc_part_id", "")).upper() in full_blob
            or str(csa_wl.get("device_name", "")).upper() in full_blob
        ):
            return {
                "category": "current_sense_amp",
                "catalog_key": csa_key,
                "lcsc_part_id": csa_wl["lcsc_part_id"],
                "footprint_name": csa_wl["footprint_name"],
                "dielectric": None,
                "role": "current_sense_amp",
            }

    # 2c. Negative charge-pump power inverters (TPS60403)
    for inv_key, inv_wl in sorted((wl.get("power_inverters") or {}).items(), key=lambda kv: len(kv[0]), reverse=True):
        if (
            inv_key.upper() in full_blob
            or str(inv_wl.get("lcsc_part_id", "")).upper() in full_blob
            or str(inv_wl.get("device_name", "")).upper() in full_blob
        ):
            return {
                "category": "power_inverter",
                "catalog_key": inv_key,
                "lcsc_part_id": inv_wl["lcsc_part_id"],
                "footprint_name": inv_wl["footprint_name"],
                "dielectric": None,
                "role": "charge_pump_inverter",
            }

    # 2d. Voltage references & ESD/clamp protection (REF3025, TL431, BAT54S, USBLC6_2SC6, SRV05_4)
    for ref_key, ref_wl in sorted((wl.get("references_and_protection") or {}).items(), key=lambda kv: len(kv[0]), reverse=True):
        alias_dash = ref_key.upper().replace("_", "-")
        if (
            ref_key.upper() in full_blob
            or alias_dash in full_blob
            or str(ref_wl.get("lcsc_part_id", "")).upper() in full_blob
            or str(ref_wl.get("device_name", "")).upper() in full_blob
        ):
            role = "esd_protection" if ("USBLC6" in ref_key.upper() or "SRV05" in ref_key.upper() or "BAT54" in ref_key.upper()) else "voltage_reference"
            return {
                "category": "reference_or_protection",
                "catalog_key": ref_key,
                "lcsc_part_id": ref_wl["lcsc_part_id"],
                "footprint_name": ref_wl["footprint_name"],
                "dielectric": None,
                "role": role,
            }

    # 3. Digital / non-analog peripheral safe isolation (MCU, USB, LDO, Crystal, LED, Switch)
    if (
        des_up.startswith(("Y", "X", "LED", "SW", "KEY", "FB"))
        or any(kw in full_blob for kw in DIGITAL_OR_AUX_KEYWORDS)
    ):
        return {
            "category": "digital_or_aux",
            "catalog_key": None,
            "lcsc_part_id": raw_lcsc or "",
            "footprint_name": "",
            "dielectric": None,
            "role": "ignored_digital_peripheral",
        }

    # 4. Capacitors (C0G/NP0 vs X7R — check primary_blob, TC attribute, and raw_value)
    if des_up.startswith("C") or "0805C0G" in full_blob or "CC0805" in full_blob or "C0805" in full_blob:
        tc_upper = (raw_tc or "").upper()
        is_c0g = (
            lcsc_up == "C49326666"
            or "C0G" in primary_blob
            or "NP0" in primary_blob
            or "C0G" in tc_upper
            or "NP0" in tc_upper
            or "C0G" in val_up
            or "NP0" in val_up
        )
        if is_c0g:
            c_wl = wl["passives"]["capacitor_0805_c0g_template"]
            return {
                "category": "capacitor",
                "catalog_key": "capacitor_0805_c0g_filter_template",
                "lcsc_part_id": c_wl["lcsc_part_id"],
                "footprint_name": c_wl["footprint_name"],
                "dielectric": "C0G",
                "role": "capacitor",
            }
        c_wl = wl["passives"]["capacitor_0805_100nf_decoupling"]
        return {
            "category": "capacitor",
            "catalog_key": "capacitor_0805_x7r_decoupling_template",
            "lcsc_part_id": c_wl["lcsc_part_id"],
            "footprint_name": c_wl["footprint_name"],
            "dielectric": "X7R",
            "role": "capacitor",
        }

    # 5. Resistors (0.1% / 1% vs 5% — check explicit 1% LCSC C17414 / 0805W8F / value tags first)
    if des_up.startswith("R") or "0805W8" in full_blob or "R0805" in full_blob:
        if lcsc_up == "C17414" or "0805W8F" in primary_blob or "0.1%" in val_up or "1%" in val_up:
            r_wl = wl["passives"]["resistor_0805_template"]
            return {
                "category": "resistor",
                "catalog_key": "resistor_0805_1pct_template",
                "lcsc_part_id": r_wl["lcsc_part_id"],
                "footprint_name": r_wl["footprint_name"],
                "dielectric": None,
                "tolerance_pct": 0.1 if "0.1%" in val_up else 1.0,
                "role": "resistor",
            }
        if lcsc_up == "C25612" or "0805W8J" in primary_blob or "5%" in primary_blob or "5%" in val_up or "0805W8J" in full_blob:
            r_wl = wl["passives"]["resistor_0805_5pct_template"]
            return {
                "category": "resistor",
                "catalog_key": "resistor_0805_5pct_template",
                "lcsc_part_id": r_wl["lcsc_part_id"],
                "footprint_name": r_wl["footprint_name"],
                "dielectric": None,
                "tolerance_pct": 5.0,
                "role": "resistor",
            }
        r_wl = wl["passives"]["resistor_0805_template"]
        return {
            "category": "resistor",
            "catalog_key": "resistor_0805_1pct_template",
            "lcsc_part_id": r_wl["lcsc_part_id"],
            "footprint_name": r_wl["footprint_name"],
            "dielectric": None,
            "tolerance_pct": 1.0,
            "role": "resistor",
        }

    # 6. 2.54mm Headers
    if des_up.startswith("J") or "A2541" in full_blob or "HDR-TH" in full_blob:
        h_wl = wl["headers_2p54mm"]["1x2P"]
        return {
            "category": "header",
            "catalog_key": "1x2P",
            "lcsc_part_id": h_wl["lcsc_part_id"],
            "footprint_name": h_wl["footprint_name"],
            "dielectric": None,
            "role": "header_1x2",
        }

    return {
        "category": "unknown",
        "catalog_key": None,
        "lcsc_part_id": raw_lcsc or "",
        "footprint_name": "",
        "dielectric": raw_tc,
        "role": "unknown",
    }


def parse_esch2_components(
    esch2_path: Path,
    catalog: dict[str, Any],
) -> dict[str, Any]:
    """Losslessly parse a JLCEDA Pro `.esch2` record stream into components, wires, and annotations."""
    lines = esch2_path.read_text(encoding="utf-8", errors="ignore").splitlines()

    current_doc: str | None = None
    docs: dict[str, dict[str, Any]] = {}
    raw_comps: dict[str, dict[str, Any]] = {}
    attrs_by_parent: dict[str, dict[str, Any]] = {}
    wires: list[dict[str, Any]] = []
    texts: list[dict[str, Any]] = []

    for line in lines:
        if "||" not in line:
            continue
        head_s, rest = line.split("||", 1)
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
        if rtype == "DOCHEAD":
            current_doc = body.get("uuid")
            if current_doc:
                docs[current_doc] = {"docType": body.get("docType"), "meta": {}, "attrs": {}}
        elif rtype == "META" and current_doc:
            docs[current_doc]["meta"] = body
        elif rtype == "ATTR":
            pid = body.get("parentId")
            key = body.get("key")
            val = body.get("value")
            if pid and key is not None:
                attrs_by_parent.setdefault(pid, {})[key] = val
            elif current_doc and key is not None:
                docs[current_doc]["attrs"][key] = val
        elif rtype == "COMPONENT":
            raw_comps[str(head.get("id"))] = body
        elif rtype == "WIRE":
            wires.append(body)
        elif rtype == "TEXT":
            texts.append(body)

    components: list[dict[str, Any]] = []
    net_flags: list[dict[str, Any]] = []
    nets: set[str] = set()
    for w in wires:
        net = w.get("net")
        if net:
            nets.add(str(net))

    for cid, c in raw_comps.items():
        attrs = attrs_by_parent.get(cid, {})
        part_id = str(c.get("partId") or "")
        dev_uuid = str(attrs.get("Device") or "")
        dev_doc = docs.get(dev_uuid) or {}
        dev_meta = dev_doc.get("meta") or {}
        dev_title = str(dev_meta.get("title") or "")
        dev_attrs = dev_meta.get("attributes") if isinstance(dev_meta.get("attributes"), dict) else {}

        # Skip A4 drawing sheet frame
        if "Drawing-Symbol" in dev_title or part_id.startswith("pid"):
            continue
        # Separate Power/Ground net flags & net ports
        if (
            dev_title.startswith(("Power-", "Ground-", "NetPort-"))
            or part_id.startswith(("Power", "Ground", "NetPort"))
        ):
            net_name = str(attrs.get("Net") or attrs.get("Name") or dev_title.split("-", 1)[-1])
            net_flags.append(
                {
                    "primitive_id": cid,
                    "net": net_name,
                    "sheet_name": esch2_path.name,
                    "x": c.get("x"),
                    "y": c.get("y"),
                }
            )
            nets.add(net_name)
            continue

        designator = str(attrs.get("Designator") or "").strip()
        if not designator:
            continue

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
        ident = _infer_part_identity(
            part_id,
            dev_title,
            raw_lcsc,
            raw_tc,
            designator,
            catalog,
            raw_value=str(raw_val) if raw_val is not None else None,
        )

        components.append(
            {
                "primitive_id": cid,
                "sheet_name": esch2_path.name,
                "designator": designator,
                "part_id": part_id,
                "device_uuid": dev_uuid,
                "device_title": dev_title or part_id.split(".")[0],
                "lcsc_part_id": ident["lcsc_part_id"],
                "catalog_key": ident["catalog_key"],
                "category": ident["category"],
                "role": ident["role"],
                "footprint_name": ident["footprint_name"],
                "dielectric": ident.get("dielectric"),
                "tolerance_pct": ident.get("tolerance_pct"),
                "raw_value": str(raw_val) if raw_val is not None else "",
                "value_si": parse_si_value(str(raw_val)) if raw_val is not None else None,
                "x": float(c.get("x", 0.0)),
                "y": float(c.get("y", 0.0)),
                "rotation": int(c.get("rotation", 0)),
                "net_hint": str(attrs.get("Net") or ""),
            }
        )

    parsed_sheet = {
        "esch2_path": esch2_path.resolve().as_posix(),
        "sheet_name": esch2_path.name,
        "components": components,
        "net_flags": net_flags,
        "wire_count": len(wires),
        "nets": sorted(nets),
        "texts": texts,
    }
    parsed_sheet["power_rails"] = infer_power_rails(parsed_sheet)
    return parsed_sheet


def parse_project_schematics(
    project_dir: Path,
    catalog: dict[str, Any],
) -> dict[str, Any]:
    """Aggregate all schematic pages (`sch/**/*.esch2`) inside an `.eprj3` project folder."""
    esch_files = sorted(project_dir.rglob("*.esch2"))
    if not esch_files:
        raise FileNotFoundError(f"No .esch2 schematic found under {project_dir}")

    all_components: list[dict[str, Any]] = []
    all_net_flags: list[dict[str, Any]] = []
    all_nets: set[str] = set()
    all_texts: list[dict[str, Any]] = []
    total_wires = 0
    pages: list[dict[str, Any]] = []

    for ef in esch_files:
        sheet = parse_esch2_components(ef, catalog)
        comps = sheet["components"]
        all_components.extend(comps)
        all_net_flags.extend(sheet["net_flags"])
        all_nets.update(sheet["nets"])
        all_texts.extend(sheet["texts"])
        total_wires += int(sheet["wire_count"])
        pages.append(
            {
                "sheet_name": ef.name,
                "rel_path": ef.relative_to(project_dir).as_posix() if project_dir in ef.parents else ef.name,
                "component_count": len(comps),
                "analog_count": sum(1 for c in comps if c["category"] not in ("digital_or_aux", "unknown")),
                "digital_ignored_count": sum(1 for c in comps if c["category"] == "digital_or_aux"),
            }
        )

    merged: dict[str, Any] = {
        "esch2_path": esch_files[0].resolve().as_posix(),
        "esch2_paths": [ef.resolve().as_posix() for ef in esch_files],
        "page_count": len(esch_files),
        "pages": pages,
        "components": all_components,
        "net_flags": all_net_flags,
        "wire_count": total_wires,
        "nets": sorted(all_nets),
        "texts": all_texts,
    }
    merged["power_rails"] = infer_power_rails(merged)
    return merged


def extract_schematic_via_cli(
    cloned_eprj3: Path,
    catalog: dict[str, Any],
    preview_out_path: Path | None = None,
) -> dict[str, Any]:
    """Live JLCEDA Pro 4.1.126 CLI extraction on an isolated cloned `.eprj3` project."""
    exe = resolve_cli_executable()
    with JlcSession(project_path=cloned_eprj3, headless=False, executable=exe) as sess:
        raw = sess.invoke(CLI_REVERSE_READ_JS, timeout_ms=60000)

    preview_path_str = None
    if preview_out_path is not None and raw.get("previewBase64"):
        preview_out_path.parent.mkdir(parents=True, exist_ok=True)
        preview_out_path.write_bytes(base64.b64decode(raw["previewBase64"]))
        preview_path_str = preview_out_path.resolve().as_posix()

    # Merge live CLI metadata with lossless multi-page .esch2 record details
    esch_files = sorted(cloned_eprj3.parent.rglob("*.esch2"))
    parsed = (
        parse_project_schematics(cloned_eprj3.parent, catalog)
        if esch_files
        else {"components": [], "nets": [], "texts": [], "page_count": 0, "pages": [], "power_rails": {}}
    )
    parsed["cli_identity"] = raw.get("identity")
    parsed["cli_erc_violation_count"] = int(raw.get("ercViolationCount", 0))
    parsed["cli_netlist_parsed"] = parse_jlceda_netlist(raw.get("netlistRaw", "")) if raw.get("netlistRaw") else {}
    parsed["preview_png_path"] = preview_path_str
    return parsed


def reconstruct_circuit_params(
    extracted: dict[str, Any],
    catalog: dict[str, Any],
    *,
    operating_spec: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Reconstruct complete SPICE-ready `circuit_params` from reverse-parsed schematic components."""
    op_override = operating_spec or {}
    comps = extracted["components"]
    by_des: dict[str, list[dict[str, Any]]] = {}
    for c in comps:
        by_des.setdefault(c["designator"], []).append(c)

    def _one(des: str) -> dict[str, Any] | None:
        arr = by_des.get(des)
        return arr[0] if arr else None

    # 1. Identify primary op-amp (ignore digital_or_aux peripherals safely)
    analog_comps = [c for c in comps if c.get("category") != "digital_or_aux"]
    u1_parts = [c for c in (by_des.get("U1") or []) if c.get("category") == "opamp"] or [
        c for c in analog_comps if c["category"] == "opamp"
    ]
    if not u1_parts:
        raise ValueError("Reverse audit could not identify an op-amp (U1) in schematic")
    opamp_key = u1_parts[0]["catalog_key"]
    if not opamp_key or opamp_key not in catalog["opamps"]:
        raise ValueError(f"Unrecognized op-amp in schematic: {u1_parts[0]}")
    op_cfg = catalog["opamps"][opamp_key]

    # 2. Extract supply voltage Vcc (override -> J_PWR -> wild power_rails aliases -> 5.0V fallback)
    power_rails = extracted.get("power_rails") or infer_power_rails(extracted)
    vcc_v = float(op_override.get("vcc_v") or 0.0)
    if vcc_v <= 0:
        jpwr = _one("J_PWR")
        if jpwr and jpwr.get("raw_value"):
            m = re.search(r"(\d+(?:\.\d+)?)\s*V", jpwr["raw_value"], re.I)
            if m:
                vcc_v = float(m.group(1))
    if vcc_v <= 0 and power_rails.get("vcc_pos_v"):
        pos_v = float(power_rails["vcc_pos_v"])
        span_v = float(power_rails.get("total_supply_span_v") or pos_v)
        # Dual-supply HV op-amp (e.g. NE5532/TL072) uses full rail span when negative rail exists
        if (
            power_rails.get("is_dual_supply")
            and float(op_cfg.get("vcc_min_v", 0.0)) > pos_v
            and float(op_cfg.get("vcc_max_v", 99.0)) >= span_v
        ):
            vcc_v = span_v
        else:
            vcc_v = pos_v
    if vcc_v <= 0:
        vcc_v = 5.0

    # 3. Extract passive values with safe fallbacks
    def _res_val(des: str, default: float) -> float:
        c = _one(des)
        return float(c["value_si"]) if (c and c.get("value_si")) else default

    def _cap_info(des: str, default_f: float, default_lbl: str, default_diel: str) -> tuple[float, str, str]:
        c = _one(des)
        if not c:
            return default_f, default_lbl, default_diel
        val = float(c["value_si"]) if c.get("value_si") else default_f
        lbl = c.get("raw_value") or default_lbl
        diel = str(c.get("dielectric") or default_diel)
        return val, lbl, diel

    r_bias1 = _res_val("R_BIAS1", 10_000.0)
    r_bias2 = _res_val("R_BIAS2", 10_000.0)
    c_bias_f, c_bias_lbl, c_bias_diel = _cap_info("C_BIAS", 10e-6, "10uF", "X7R")
    vbias_actual = vcc_v * r_bias2 / (r_bias1 + r_bias2)

    c_in_f, c_in_lbl, c_in_diel = _cap_info("C_IN", 470e-9, "470nF", "X7R")
    r_in_bias = _res_val("R_IN_BIAS", 100_000.0)
    r_f = _res_val("R_F", 330_000.0)
    r_g_comp = _one("R_G")
    r_g = float(r_g_comp["value_si"]) if (r_g_comp and r_g_comp.get("value_si")) else None
    c_g_f, c_g_lbl, c_g_diel = _cap_info("C_G", 10e-6, "10uF", "X7R") if r_g is not None else (None, None, None)

    gain_actual = (1.0 + r_f / r_g) if (r_g and r_g > 0) else 1.0
    f_hp_in = 1.0 / (2.0 * math.pi * r_in_bias * c_in_f)
    f_hp_fb = (1.0 / (2.0 * math.pi * r_g * c_g_f)) if (r_g and c_g_f) else 0.0

    r_sk1 = _res_val("R_SK1", 30_000.0)
    r_sk2 = _res_val("R_SK2", 18_000.0)
    c_sk1_f, c_sk1_lbl, c_sk1_diel = _cap_info("C_SK1", 10e-9, "10nF", "C0G")
    c_sk2_f, c_sk2_lbl, c_sk2_diel = _cap_info("C_SK2", 4.7e-9, "4.7nF", "C0G")
    fc_actual = 1.0 / (2.0 * math.pi * math.sqrt(r_sk1 * r_sk2 * c_sk1_f * c_sk2_f))
    q_actual = math.sqrt(r_sk1 * r_sk2 * c_sk1_f * c_sk2_f) / ((r_sk1 + r_sk2) * c_sk2_f)

    r_load = _res_val("R_LOAD", 100_000.0)

    # 4. Target spec (caller operating_spec overrides inferred nominal targets)
    target_gain = float(op_override.get("target_gain_vv") or round(gain_actual))
    target_fc = float(op_override.get("target_fc_hz") or round(fc_actual, -1))
    target_vbias = float(op_override.get("target_vbias_v") or round(vbias_actual, 2))
    vin_pp_v = float(op_override.get("vin_pp_v") or round(min(0.084, (vcc_v * 0.80) / max(target_gain, 1.0)), 4))
    f_sig_min = float(op_override.get("f_sig_min_hz") or 10.0)
    f_sig_max = float(op_override.get("f_sig_max_hz") or target_fc * 0.5)
    f_test = float(op_override.get("f_test_hz") or 100.0)

    spec_obj = AFESpec(
        vin_pp_v=vin_pp_v,
        f_sig_min_hz=f_sig_min,
        f_sig_max_hz=f_sig_max,
        target_gain_vv=target_gain,
        target_fc_hz=target_fc,
        vcc_v=vcc_v,
        target_vbias_v=target_vbias,
        f_test_hz=f_test,
        opamp=opamp_key,
        r_load_ohm=r_load,
    )
    prechecks = evaluate_opamp_prechecks(spec_obj, op_cfg, gain_actual, vbias_actual)

    # Track per-component precision/dielectric tolerances inferred from real schematic parts
    tol_map_inferred: dict[str, float] = {}
    des_to_mc = {
        "R_BIAS1": "R_bias1",
        "R_BIAS2": "R_bias2",
        "C_BIAS": "C_bias",
        "C_IN": "C_in",
        "R_IN_BIAS": "R_in_bias",
        "R_F": "R_f",
        "R_G": "R_g",
        "C_G": "C_g",
        "R_SK1": "R_sk1",
        "R_SK2": "R_sk2",
        "C_SK1": "C_sk1",
        "C_SK2": "C_sk2",
        "R_LOAD": "R_load",
    }
    for sch_des, mc_ref in des_to_mc.items():
        c = _one(sch_des)
        if not c:
            continue
        if c["category"] == "resistor":
            tol_map_inferred[mc_ref] = float(c.get("tolerance_pct") or 1.0)
        elif c["category"] == "capacitor":
            tol_map_inferred[mc_ref] = 1.0 if c.get("dielectric") == "C0G" else 10.0

    # Optional auxiliary power (TPS60403 negative charge pump) & detected v4.0.0 analog parts
    aux_power: dict[str, Any] | None = None
    tps_comp = next((c for c in analog_comps if c.get("catalog_key") == "TPS60403"), None)
    if tps_comp is not None:
        def _cap_uf(des_candidates: tuple[str, ...]) -> float | None:
            for d in des_candidates:
                c = _one(d)
                if c and c.get("value_si"):
                    return round(float(c["value_si"]) * 1e6, 4)
            return None

        aux_power = {
            "part_name": "TPS60403",
            "designator": tps_comp["designator"],
            "vin_v": float(power_rails.get("vcc_pos_v") or vcc_v),
            "vout_neg_v": float(power_rails.get("vcc_neg_v") or -abs(vcc_v)),
            "c_fly_uf": _cap_uf(("C_FLY", "C_CP_FLY", "CFLY")),
            "c_in_uf": _cap_uf(("C_IN_CP", "C_CP_IN", "C_TPS_IN")),
            "c_out_uf": _cap_uf(("C_OUT_CP", "C_CP_OUT", "C_TPS_OUT")),
        }

    detected_aux_analog = sorted(
        {
            f"{c['designator']}:{c['catalog_key']}"
            for c in analog_comps
            if c.get("category") in ("current_sense_amp", "instrumentation_amp", "power_inverter", "reference_or_protection")
            and c.get("catalog_key")
        }
    )

    result_params: dict[str, Any] = {
        "topology": "single_supply_vbias_noninv_sallen_key_lpf",
        "source": "reverse_audited_eprj3",
        "power_rails": power_rails,
        "detected_aux_analog_parts": detected_aux_analog,
        "spec": {
            "vin_pp_v": vin_pp_v,
            "f_sig_min_hz": f_sig_min,
            "f_sig_max_hz": f_sig_max,
            "target_gain_vv": target_gain,
            "target_fc_hz": target_fc,
            "vcc_v": vcc_v,
            "target_vbias_v": target_vbias,
            "f_test_hz": f_test,
            "opamp": opamp_key,
            "r_load_ohm": r_load,
        },
        "opamp": {
            "part_name": op_cfg["part_name"],
            "spice_subckt": op_cfg["spice_subckt"],
            "package": op_cfg["package"],
            "vcc_min_v": op_cfg["vcc_min_v"],
            "vcc_max_v": op_cfg["vcc_max_v"],
            "voh_drop_v": op_cfg["voh_drop_v"],
            "vol_offset_v": op_cfg["vol_offset_v"],
            "gbw_hz": op_cfg["gbw_hz"],
            "slew_rate_v_per_us": op_cfg["slew_rate_v_per_us"],
            "rail_to_rail_out": op_cfg["rail_to_rail_out"],
            "jlc_part": op_cfg["jlc_part"],
        },
        "stages": {
            "bias_network": {
                "r_bias1_ohm": r_bias1,
                "r_bias2_ohm": r_bias2,
                "c_bias_f": c_bias_f,
                "c_bias_label": c_bias_lbl,
                "c_bias_dielectric": c_bias_diel,
                "vbias_actual_v": round(vbias_actual, 6),
                "r_thevenin_ohm": round((r_bias1 * r_bias2) / (r_bias1 + r_bias2), 3),
            },
            "stage1_noninv_amp": {
                "c_in_f": c_in_f,
                "c_in_label": c_in_lbl,
                "c_in_dielectric": c_in_diel,
                "r_in_bias_ohm": r_in_bias,
                "rf_ohm": r_f,
                "rg_ohm": r_g,
                "c_g_f": c_g_f,
                "c_g_label": c_g_lbl,
                "c_g_dielectric": c_g_diel,
                "gain_actual_vv": round(gain_actual, 6),
                "gain_actual_db": round(20.0 * math.log10(max(gain_actual, 1e-12)), 4),
                "f_hp_in_hz": round(f_hp_in, 4),
                "f_hp_fb_hz": round(f_hp_fb, 4),
            },
            "stage2_sallen_key_lpf": {
                "r_sk1_ohm": r_sk1,
                "r_sk2_ohm": r_sk2,
                "c_sk1_f": c_sk1_f,
                "c_sk1_label": c_sk1_lbl,
                "c_sk1_dielectric": c_sk1_diel,
                "c_sk2_f": c_sk2_f,
                "c_sk2_label": c_sk2_lbl,
                "c_sk2_dielectric": c_sk2_diel,
                "fc_actual_hz": round(fc_actual, 4),
                "q_actual": round(q_actual, 4),
            },
            "output_load": {"r_load_ohm": r_load},
        },
        "prechecks": prechecks,
        "inferred_tolerances_pct": tol_map_inferred,
    }
    if aux_power is not None:
        result_params["auxiliary_power"] = aux_power
    return result_params


def run_deterministic_visual_audit(
    extracted: dict[str, Any],
    *,
    check_decoupling: bool = False,
    vlm_auditor_fn: Callable[[Path | None, dict[str, Any]], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Deterministic schematic/layout visual geometry audit (+ optional pluggable VLM hook)."""
    comps = extracted["components"]
    findings: list[dict[str, Any]] = []

    # 1. Illegal/unannotated designators (e.g. U?, R?, C?) & bad TP designators
    for c in comps:
        des = c["designator"]
        if "?" in des:
            findings.append(
                {
                    "code": "UNANNOTATED_DESIGNATOR",
                    "severity": "CRITICAL",
                    "message": f"Component {c['part_id']} at ({c['x']},{c['y']}) has unannotated designator '{des}'.",
                    "component": des,
                }
            )
        if c["role"] == "test_point_smd" and not des.startswith("TP_"):
            findings.append(
                {
                    "code": "TEST_POINT_BAD_SILKSCREEN_REF",
                    "severity": "CRITICAL",
                    "message": f"SMD test point {c['lcsc_part_id']} carries non-TP designator '{des}' (must be TP_*).",
                    "component": des,
                }
            )

    # 2. Missing mandatory test points
    present_des = {c["designator"] for c in comps}
    missing_tps = [tp for tp in REQUIRED_TEST_POINTS if tp not in present_des]
    if missing_tps:
        findings.append(
            {
                "code": "VISUAL_MISSING_TEST_POINTS",
                "severity": "HIGH",
                "message": f"Missing visible bench test points on schematic: {missing_tps}.",
                "missing": missing_tps,
            }
        )

    # 2b. Optional decoupling capacitor check for wild analog schematics
    if check_decoupling:
        has_analog_ic = any(
            c.get("category") in ("opamp", "instrumentation_amp", "current_sense_amp")
            for c in comps
        )
        has_decap = any(
            c.get("category") == "capacitor"
            and (
                str(c.get("designator", "")).upper().startswith(("C_DEC", "C_DECOUP", "C_BYP", "C_VCC"))
                or (
                    str(c.get("designator", "")).upper() not in ("C_SK1", "C_SK2", "C_IN", "C_G", "C_BIAS", "C_FLY")
                    and c.get("value_si") is not None
                    and 47e-9 <= float(c["value_si"]) <= 1.1e-6
                )
            )
            for c in comps
        )
        if has_analog_ic and not has_decap:
            findings.append(
                {
                    "code": "MISSING_DECOUPLING_CAP",
                    "severity": "HIGH",
                    "message": "Analog IC power rail lacks a 100nF (0.1uF) local decoupling capacitor (C_DEC).",
                    "component": "C_DEC",
                }
            )

    # 3. Component coordinate overlap check (dist < 25 sheet units between distinct components ON THE SAME PAGE)
    for i in range(len(comps)):
        for j in range(i + 1, len(comps)):
            a, b = comps[i], comps[j]
            if a.get("sheet_name", "Page1") != b.get("sheet_name", "Page1"):
                continue
            if a.get("primitive_id", f"idx_{i}") == b.get("primitive_id", f"idx_{j}"):
                continue
            d = math.hypot(a["x"] - b["x"], a["y"] - b["y"])
            if d < 25.0:
                findings.append(
                    {
                        "code": "SCHEMATIC_COMPONENT_OVERLAP",
                        "severity": "HIGH",
                        "message": f"Components {a['designator']} and {b['designator']} overlap on {a.get('sheet_name', 'Page1')} (distance={d:.1f} < 25).",
                        "components": [a["designator"], b["designator"]],
                    }
                )

    # 4. Out-of-sheet bounds check (A4 sheet active area [40, 1180] x [40, 820])
    for c in comps:
        if not (40.0 <= c["x"] <= 1180.0 and 40.0 <= c["y"] <= 820.0):
            findings.append(
                {
                    "code": "COMPONENT_OUT_OF_SHEET",
                    "severity": "MEDIUM",
                    "message": f"Component {c['designator']} at ({c['x']},{c['y']}) lies outside A4 sheet bounds.",
                    "component": c["designator"],
                }
            )

    # 5. Optional multimodal VLM hook (not invoked during offline deterministic pytest)
    vlm_used = False
    if vlm_auditor_fn is not None:
        vlm_used = True
        preview_p = Path(extracted["preview_png_path"]) if extracted.get("preview_png_path") else None
        extra = vlm_auditor_fn(preview_p, extracted) or []
        findings.extend(extra)

    crit_cnt = sum(1 for f in findings if f["severity"] == "CRITICAL")
    high_cnt = sum(1 for f in findings if f["severity"] == "HIGH")
    score = max(0, 100 - crit_cnt * 35 - high_cnt * 20 - (len(findings) - crit_cnt - high_cnt) * 10)
    return {
        "status": "PASS" if (crit_cnt == 0 and high_cnt == 0) else "FAIL",
        "score_100": score,
        "critical_count": crit_cnt,
        "high_count": high_cnt,
        "finding_count": len(findings),
        "vlm_hook_invoked": vlm_used,
        "findings": findings,
    }


def audit_project(
    eprj3_path: Path,
    *,
    work_dir: Path,
    mode: str = "offline",  # "offline" | "cli"
    operating_spec: dict[str, Any] | None = None,
    cal_report: dict[str, Any] | None = None,
    mc_trials: int = 50,
    validate_format: bool = True,
    check_decoupling: bool = False,
    require_high_precision: bool = True,
    parts_path: Path = DEFAULT_PARTS_PATH,
    thresholds: VerificationThresholds = VerificationThresholds(),
    vlm_auditor_fn: Callable[[Path | None, dict[str, Any]], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Run full Triple Audit (SPICE + Red-Team + Visual Geometry) on an isolated `.eprj3` project."""
    catalog = load_parts_catalog(parts_path)
    work_dir.mkdir(parents=True, exist_ok=True)

    # 1. Reverse-extract schematic components & nets across ALL schematic pages
    if mode == "cli":
        extracted = extract_schematic_via_cli(
            eprj3_path,
            catalog,
            preview_out_path=work_dir / "schematic_preview.png",
        )
    else:
        extracted = parse_project_schematics(eprj3_path.parent, catalog)

    fmt_check = validate_esch2_files(eprj3_path.parent) if validate_format else {"ok": True, "skipped": True}

    # 2. Reconstruct SPICE parameters & BOM cost
    params = reconstruct_circuit_params(extracted, catalog, operating_spec=operating_spec)
    params_path = work_dir / "reconstructed_circuit_params.json"
    params_path.write_text(json.dumps(params, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # 3. Pillar 1: Real ngspice-47 SPICE Physics Audit + Monte Carlo
    cir_path = work_dir / "audit_afe.cir"
    cir_text = generate_netlist_text(params, models_lib_path=DEFAULT_MODELS_PATH, include_noise=True)
    cir_path.write_text(cir_text, encoding="utf-8")

    f_test = float(params["spec"]["f_test_hz"])
    sim_out = run_spice_simulation(
        cir_path,
        f_ref_hz=f_test,
        f_test_hz=f_test,
        f_noise_pass_low_hz=float(params["spec"]["f_sig_min_hz"]),
        f_noise_pass_high_hz=float(params["spec"]["target_fc_hz"]),
    )
    sim_report = verify_simulation(params, sim_out, thresholds=thresholds)
    sim_report_path = work_dir / "audit_sim_report.json"
    sim_report_path.write_text(json.dumps(sim_report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # Read actual transient waveform for before/after plotting
    tran_dat = work_dir / "tran_wave.dat"
    waveform_preview: dict[str, list[float]] = {"t_ms": [], "vout_v": [], "vin_mv": []}
    if tran_dat.exists():
        arr = np.loadtxt(tran_dat, skiprows=1)
        if arr.ndim == 2 and arr.shape[1] >= 4:
            # Downsample evenly to <= 400 pts for crisp JSON/plotting
            step = max(1, len(arr) // 400)
            t0 = float(arr[0, 0])
            waveform_preview = {
                "t_ms": [round(float(x - t0) * 1e3, 4) for x in arr[::step, 0]],
                "vout_v": [round(float(y), 5) for y in arr[::step, 3]],
                "vin_mv": [round(float(y) * 1e3, 4) for y in arr[::step, 1]],
            }

    passives = extract_nominal_passives(params)
    tol_map = build_tolerance_map(passives, overrides=params.get("inferred_tolerances_pct") or {})
    mc_res = run_monte_carlo(
        params,
        n_runs=mc_trials,
        tol_map=tol_map,
        thresholds=thresholds,
        seed=42,
        parts_cfg=catalog,
    )
    bom = estimate_bom_cost_cny(params, passives, tol_map, catalog)
    # Include SMD test points in BOM cost
    tp_count = sum(1 for c in extracted["components"] if c["role"] == "test_point_smd")
    tp_unit = float((catalog.get("pricing_cny") or {}).get("mixed_signal_and_test", {}).get("TP_SMD_5015", 0.45))
    bom["test_points_count"] = tp_count
    bom["test_points_cny"] = round(tp_count * tp_unit, 4)
    bom["total_board_cny"] = round(float(bom["total_board_cny"]) + tp_count * tp_unit, 4)

    # 4. Pillar 2: Red-Team Engineering Critic
    sch_layout_view = {"placements": extracted["components"]}
    red_team = run_red_team_audit(
        params,
        sim_report=sim_report,
        cal_report=cal_report,
        sch_layout=sch_layout_view,
        passive_tolerances_pct=tol_map,
        require_high_precision=require_high_precision,
        require_test_points=True,
        parts_path=parts_path,
    )

    # 5. Pillar 3: Deterministic Visual / Layout Geometry Audit (+ optional VLM hook)
    visual = run_deterministic_visual_audit(
        extracted,
        check_decoupling=check_decoupling,
        vlm_auditor_fn=vlm_auditor_fn,
    )

    spice_pass = sim_report["status"] == "PASS" and float(mc_res["yield"]["joint_yield_pct"]) >= 90.0
    overall_pass = (
        spice_pass
        and red_team["verdict"] == "PASS"
        and visual["status"] == "PASS"
        and bool(fmt_check.get("ok", True))
    )

    # Consolidate unified defect list
    defects: list[dict[str, Any]] = []
    for code, msg in zip(sim_report.get("failure_codes") or [], sim_report.get("failure_reasons") or []):
        defects.append({"pillar": "spice", "severity": "CRITICAL", "code": code, "message": msg})
    if float(mc_res["yield"]["joint_yield_pct"]) < 90.0:
        defects.append(
            {
                "pillar": "spice_mc",
                "severity": "HIGH",
                "code": "MC_YIELD_LOW",
                "message": f"Monte Carlo joint yield {mc_res['yield']['joint_yield_pct']:.1f}% < 90%.",
            }
        )
    for f in red_team["findings"]:
        defects.append({"pillar": "red_team", **f})
    for f in visual["findings"]:
        defects.append({"pillar": "visual", **f})

    return {
        "audited_at_utc": datetime.now(timezone.utc).isoformat(),
        "eprj3_path": eprj3_path.resolve().as_posix(),
        "mode": mode,
        "overall_status": "PASS" if overall_pass else "FAIL",
        "format_validate": fmt_check,
        "bom": bom,
        "spice": {
            "status": sim_report["status"],
            "opamp": sim_report["opamp"],
            "metrics": sim_report["metrics"],
            "checks": sim_report["checks"],
            "failure_codes": sim_report["failure_codes"],
            "failure_reasons": sim_report["failure_reasons"],
            "monte_carlo_yield_pct": float(mc_res["yield"]["joint_yield_pct"]),
            "waveform_preview": waveform_preview,
        },
        "red_team": red_team,
        "visual_audit": visual,
        "calibration_status": cal_report.get("status") if cal_report else "MISSING",
        "defect_count": len(defects),
        "defects": defects,
        "extracted_summary": {
            "page_count": int(extracted.get("page_count", 1)),
            "pages": extracted.get("pages") or [],
            "power_rails": extracted.get("power_rails") or {},
            "component_count": len(extracted["components"]),
            "analog_component_count": sum(1 for c in extracted["components"] if c["category"] != "digital_or_aux"),
            "ignored_digital_components": sorted(
                f"{c['designator']}:{c['device_title']}"
                for c in extracted["components"]
                if c["category"] == "digital_or_aux"
            ),
            "detected_aux_analog_parts": params.get("detected_aux_analog_parts") or [],
            "designators": sorted(c["designator"] for c in extracted["components"]),
            "opamp": params["opamp"]["part_name"],
            "filter_cap_dielectrics": {
                "C_SK1": params["stages"]["stage2_sallen_key_lpf"]["c_sk1_dielectric"],
                "C_SK2": params["stages"]["stage2_sallen_key_lpf"]["c_sk2_dielectric"],
            },
            "test_point_designators": sorted(
                c["designator"] for c in extracted["components"] if c["role"] == "test_point_smd"
            ),
        },
        "artifacts": {
            "reconstructed_params_json": params_path.resolve().as_posix(),
            "sim_report_json": sim_report_path.resolve().as_posix(),
            "cir_path": cir_path.resolve().as_posix(),
        },
    }
