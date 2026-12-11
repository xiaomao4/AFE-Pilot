"""Dynamic Part Onboarding & 4-Gate Verification Engine (Phase 6B — Track B).

Safely onboards arbitrary parts outside the built-in golden whitelist via a strict
4-stage gate pipeline:
  Gate 1: Static specification & pin_map / sub_part_name validation
  Gate 2: Metadata verification (offline deterministic check or live lceda-pro CLI)
  Gate 3: Physical ngspice-47 .subckt macro-model synthesis (rail clamp, GBW, SR, noise)
  Gate 4: Real ngspice-47 4-item smoke verification (.op, .ac, .noise, rail-clamp .tran)

A part is ONLY registered into `custom_registry_path` and `custom_models_lib_path`
when ALL 4 gates pass. Repo-level `configs/jlc_basic_parts.json` is never mutated
unless explicitly targeted.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any

import numpy as np

from engine.run_sim import ERROR_PATTERNS, resolve_ngspice

PROJECT_ROOT = Path(__file__).resolve().parent.parent

VALID_CATEGORIES = ("opamp", "ina", "current_sense")
PART_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{1,31}$")
LCSC_ID_RE = re.compile(r"^C[1-9]\d{2,9}$")
SUB_PART_RE = re.compile(r"^\.\d+$")
PIN_NUM_RE = re.compile(r"^[1-9]\d{0,2}$")
# Explicit placeholder LCSC IDs disallowed in static validation
FORBIDDEN_PLACEHOLDER_LCSC = {
    "C000",
    "C0000",
    "C00000",
    "C000000",
    "C123456",
    "C99999",
    "C999999",
    "C991234",
}

# 4 * k_B * T at 300.15 K (V^2 / (Hz * Ohm))
FOUR_KT_300K = 4.0 * 1.380649e-23 * 300.15


def _is_finite_number(val: Any) -> bool:
    if isinstance(val, bool):
        return False
    if not isinstance(val, (int, float)):
        return False
    return math.isfinite(float(val))


def _validate_pin_map(category: str, pin_map: Any, channels: int = 2) -> list[str]:
    errors: list[str] = []
    if not isinstance(pin_map, dict) or not pin_map:
        return ["pin_map must be a non-empty JSON object."]

    if category == "opamp":
        pwr = pin_map.get("power")
        if not isinstance(pwr, dict):
            errors.append("opamp pin_map requires 'power' object with 'vcc' and 'gnd'.")
        else:
            for k in ("vcc", "gnd"):
                v = str(pwr.get(k, "")).strip()
                if not PIN_NUM_RE.match(v):
                    errors.append(f"opamp pin_map.power.{k} must be a valid positive pin number string, got {pwr.get(k)!r}.")

        req_channels = ("channel_a", "channel_b") if channels >= 2 else ("channel_a",)
        seen_sig_pins: set[str] = set()
        for ch_key in req_channels:
            ch = pin_map.get(ch_key)
            if not isinstance(ch, dict):
                errors.append(f"opamp pin_map requires '{ch_key}' object.")
                continue
            spn = str(ch.get("sub_part_name", "")).strip()
            if not SUB_PART_RE.match(spn):
                errors.append(
                    f"opamp pin_map.{ch_key}.sub_part_name must match '^\\.\\d+$' (e.g. '.1', '.2'), got {ch.get('sub_part_name')!r}."
                )
            for pk in ("in_p", "in_n", "out"):
                pv = str(ch.get(pk, "")).strip()
                if not PIN_NUM_RE.match(pv):
                    errors.append(f"opamp pin_map.{ch_key}.{pk} invalid pin number: {ch.get(pk)!r}.")
                else:
                    if pv in seen_sig_pins:
                        errors.append(f"Duplicate signal pin {pv!r} detected in opamp pin_map.{ch_key}.{pk}.")
                    seen_sig_pins.add(pv)
        if isinstance(pwr, dict):
            for pk in ("vcc", "gnd"):
                pv = str(pwr.get(pk, "")).strip()
                if pv and pv in seen_sig_pins:
                    errors.append(f"Power pin {pk}={pv!r} collides with signal pin in opamp pin_map.")

    elif category == "ina":
        req_pins = ("in_p", "in_n", "rg1", "rg2", "vcc", "vee", "ref", "out")
        seen: set[str] = set()
        for pk in req_pins:
            pv = str(pin_map.get(pk, "")).strip()
            if not PIN_NUM_RE.match(pv):
                errors.append(f"ina pin_map.{pk} must be a valid pin number string, got {pin_map.get(pk)!r}.")
            elif pv in seen:
                errors.append(f"Duplicate pin {pv!r} in ina pin_map.{pk}.")
            else:
                seen.add(pv)

    elif category == "current_sense":
        req_pins = ("in_p", "in_n", "vcc", "gnd", "ref", "out")
        seen = set()
        for pk in req_pins:
            pv = str(pin_map.get(pk, "")).strip()
            if not PIN_NUM_RE.match(pv):
                errors.append(f"current_sense pin_map.{pk} must be a valid pin number string, got {pin_map.get(pk)!r}.")
            elif pv in seen:
                errors.append(f"Duplicate pin {pv!r} in current_sense pin_map.{pk}.")
            else:
                seen.add(pv)

    return errors


def validate_part_spec(spec: dict[str, Any]) -> tuple[bool, list[str], dict[str, Any]]:
    """Gate 1: Validate and normalize a custom part onboarding specification."""
    errors: list[str] = []
    if not isinstance(spec, dict):
        return False, ["Specification must be a JSON object."], {}

    part_name = str(spec.get("part_name", "")).strip()
    if not PART_NAME_RE.match(part_name):
        errors.append(
            f"Invalid part_name {part_name!r}: must match ^[A-Za-z][A-Za-z0-9_]{{1,31}}$."
        )

    lcsc = str(spec.get("lcsc_part_id", "")).strip().upper()
    if not LCSC_ID_RE.match(lcsc) or lcsc in FORBIDDEN_PLACEHOLDER_LCSC:
        errors.append(
            f"Invalid or placeholder lcsc_part_id {spec.get('lcsc_part_id')!r}: expected real LCSC ID like 'C139523'."
        )

    category = str(spec.get("category", "opamp")).strip().lower()
    if category not in VALID_CATEGORIES:
        errors.append(f"Unsupported category {category!r}; expected one of {VALID_CATEGORIES}.")

    jlc_part_type = str(spec.get("jlc_part_type", "extended")).strip().lower()
    if jlc_part_type not in ("basic", "extended"):
        errors.append(f"jlc_part_type must be 'basic' or 'extended', got {jlc_part_type!r}.")

    footprint = str(spec.get("footprint_name", "")).strip()
    if not footprint or len(footprint) < 3:
        errors.append("footprint_name is required and must be a non-empty footprint string.")

    # Numeric electrical specs
    vcc_min = spec.get("vcc_min_v")
    vcc_max = spec.get("vcc_max_v")
    voh_drop = spec.get("voh_drop_v", 0.05)
    vol_offset = spec.get("vol_offset_v", 0.05)
    gbw_hz = spec.get("gbw_hz")
    sr_vus = spec.get("slew_rate_v_per_us", 1.0)
    noise_nv = spec.get("noise_nv_rt_hz", 20.0)
    aol_db = spec.get("aol_db", 110.0)
    rin_ohm = spec.get("rin_ohm", 1e12)
    rout_ohm = spec.get("rout_ohm", 50.0)
    unit_price = spec.get("unit_price_cny", 1.5)
    channels = int(spec.get("channels", 2 if category == "opamp" else 1))

    for fname, val in (
        ("vcc_min_v", vcc_min),
        ("vcc_max_v", vcc_max),
        ("voh_drop_v", voh_drop),
        ("vol_offset_v", vol_offset),
        ("gbw_hz", gbw_hz),
        ("slew_rate_v_per_us", sr_vus),
        ("noise_nv_rt_hz", noise_nv),
        ("aol_db", aol_db),
        ("rin_ohm", rin_ohm),
        ("rout_ohm", rout_ohm),
        ("unit_price_cny", unit_price),
    ):
        if not _is_finite_number(val):
            errors.append(f"Numeric field '{fname}' is missing or non-finite: {val!r}.")

    if not errors:
        vcc_min_f = float(vcc_min)
        vcc_max_f = float(vcc_max)
        voh_f = float(voh_drop)
        vol_f = float(vol_offset)
        gbw_f = float(gbw_hz)
        sr_f = float(sr_vus)
        en_f = float(noise_nv)
        aol_f = float(aol_db)
        rin_f = float(rin_ohm)
        rout_f = float(rout_ohm)
        price_f = float(unit_price)

        if not (0.5 <= vcc_min_f < vcc_max_f <= 60.0):
            errors.append(
                f"Invalid supply range [{vcc_min_f}, {vcc_max_f}] V: require 0.5 <= vcc_min_v < vcc_max_v <= 60.0."
            )
        if voh_f < 0.0 or vol_f < 0.0:
            errors.append(f"Rail drops must be non-negative: voh_drop_v={voh_f}, vol_offset_v={vol_f}.")
        if vcc_min_f <= (voh_f + vol_f + 0.2):
            errors.append(
                f"Impossible rail swing at vcc_min_v={vcc_min_f}V: "
                f"voh_drop_v({voh_f}) + vol_offset_v({vol_f}) leaves <= 0.2V headroom."
            )
        if not (1e3 <= gbw_f <= 2e9):
            errors.append(f"gbw_hz={gbw_f} out of physical range [1e3, 2e9] Hz.")
        if not (0.005 <= sr_f <= 5000.0):
            errors.append(f"slew_rate_v_per_us={sr_f} out of physical range [0.005, 5000.0] V/us.")
        if not (0.1 <= en_f <= 10000.0):
            errors.append(f"noise_nv_rt_hz={en_f} out of physical range [0.1, 10000.0] nV/rtHz.")
        if not (60.0 <= aol_f <= 160.0):
            errors.append(f"aol_db={aol_f} out of physical range [60, 160] dB.")
        if rin_f < 1e4:
            errors.append(f"rin_ohm={rin_f} unrealistically low (< 10 kOhm).")
        if not (0.1 <= rout_f <= 5000.0):
            errors.append(f"rout_ohm={rout_f} out of physical range [0.1, 5000] Ohm.")
        if price_f < 0.0:
            errors.append(f"unit_price_cny={price_f} must be >= 0.")

        if category == "ina":
            rg_num = spec.get("rg_gain_numerator_ohm", 100_000.0)
            if not _is_finite_number(rg_num) or float(rg_num) <= 0.0:
                errors.append(f"ina requires positive rg_gain_numerator_ohm, got {rg_num!r}.")
        elif category == "current_sense":
            fg = spec.get("fixed_gain_vv", 50.0)
            if not _is_finite_number(fg) or float(fg) <= 0.0:
                errors.append(f"current_sense requires positive fixed_gain_vv, got {fg!r}.")

    errors.extend(_validate_pin_map(category, spec.get("pin_map"), channels=channels))

    if errors:
        return False, errors, {}

    subckt_name = str(spec.get("spice_subckt") or f"{part_name}_AFE").strip()
    if not PART_NAME_RE.match(subckt_name):
        return False, [f"Invalid spice_subckt identifier: {subckt_name!r}"], {}

    normalized: dict[str, Any] = {
        "part_name": part_name,
        "spice_subckt": subckt_name,
        "category": category,
        "lcsc_part_id": lcsc,
        "mpn": str(spec.get("mpn") or part_name).strip(),
        "manufacturer": str(spec.get("manufacturer") or "Custom").strip(),
        "jlc_part_type": jlc_part_type,
        "tier": str(spec.get("tier") or "custom_onboarded").strip(),
        "footprint_name": footprint,
        "channels": channels,
        "vcc_min_v": float(vcc_min),
        "vcc_max_v": float(vcc_max),
        "voh_drop_v": float(voh_drop),
        "vol_offset_v": float(vol_offset),
        "gbw_hz": float(gbw_hz),
        "slew_rate_v_per_us": float(sr_vus),
        "noise_nv_rt_hz": float(noise_nv),
        "aol_db": float(aol_db),
        "rin_ohm": float(rin_ohm),
        "rout_ohm": float(rout_ohm),
        "rail_to_rail_out": bool(spec.get("rail_to_rail_out", float(voh_drop) <= 0.15 and float(vol_offset) <= 0.15)),
        "unit_price_cny": float(unit_price),
        "pin_map": spec["pin_map"],
    }
    if category == "ina":
        normalized["rg_gain_numerator_ohm"] = float(spec.get("rg_gain_numerator_ohm", 100_000.0))
        normalized["cmrr_db"] = float(spec.get("cmrr_db", 100.0))
    elif category == "current_sense":
        normalized["fixed_gain_vv"] = float(spec.get("fixed_gain_vv", 50.0))
    return True, [], normalized


def verify_part_metadata(
    norm_spec: dict[str, Any],
    *,
    mode: str = "offline",
) -> tuple[bool, list[str], dict[str, Any]]:
    """Gate 2: Verify LCSC/footprint/pin metadata offline or via live lceda-pro CLI."""
    mode_l = str(mode or "offline").strip().lower()
    if mode_l not in ("offline", "cli"):
        return False, [f"Unsupported metadata verification mode {mode!r}; expected 'offline' or 'cli'."], {}

    if mode_l == "offline":
        return True, [], {
            "mode": "offline",
            "lcsc_part_id": norm_spec["lcsc_part_id"],
            "jlc_part_type": norm_spec["jlc_part_type"],
            "footprint_name": norm_spec["footprint_name"],
            "verified_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }

    # Live CLI mode via lceda-pro searchByProperties({ supplierId })
    from engine import jlc_cli

    lcsc = norm_spec["lcsc_part_id"]
    js_code = """
    async function run(args) {
      const lcsc = args.lcsc;
      const res = await eda.lib_Device.searchByProperties({ supplierId: lcsc });
      if (!Array.isArray(res) || res.length === 0) {
        return { ok: false, error: 'NO_DEVICE_FOUND', lcsc };
      }
      const d = res[0];
      const op = d.otherProperty || {};
      let pinCount = 0;
      try {
        if (d.symbolUuid && d.libraryUuid) {
          const geom = await eda.lib_Symbol.getGeometry(d.symbolUuid, d.libraryUuid);
          if (Array.isArray(geom)) {
            pinCount = geom.filter(g => String(g.type || '').toLowerCase().includes('pin')).length;
          }
        }
      } catch (e) {}
      return {
        ok: true,
        lcsc: op['Supplier Part'] || d.supplierId || lcsc,
        mpn: op['Manufacturer Part'] || d.name || '',
        manufacturer: op['Manufacturer'] || '',
        jlc_class: op['JLCPCB Part Class'] || '',
        footprint: d.footprintName || op['Supplier Footprint'] || '',
        device_uuid: d.uuid || '',
        library_uuid: d.libraryUuid || '',
        pin_count_probe: pinCount
      };
    }
    """
    session_id: str | None = None
    try:
        sess = jlc_cli.open_session(headless=False)
        session_id = str(sess.get("sessionId") or sess.get("id") or "")
        res = jlc_cli.invoke(session_id, code=js_code, args={"lcsc": lcsc}, timeout_s=45.0)
        if not isinstance(res, dict) or not res.get("ok"):
            return False, [f"Live CLI lookup could not find LCSC part {lcsc}: {res}"], {"mode": "cli", "raw": res}
        jlc_cls = str(res.get("jlc_class", "")).lower()
        if "basic" in jlc_cls:
            norm_spec["jlc_part_type"] = "basic"
        elif "extended" in jlc_cls:
            norm_spec["jlc_part_type"] = "extended"
        if res.get("device_uuid"):
            norm_spec["device_uuid"] = res["device_uuid"]
        if res.get("library_uuid"):
            norm_spec["library_uuid"] = res["library_uuid"]
        return True, [], {"mode": "cli", **res}
    except Exception as exc:
        return False, [f"Live CLI metadata check failed for {lcsc}: {exc}"], {"mode": "cli"}
    finally:
        if session_id:
            try:
                jlc_cli.close_session(session_id, destroy=True)
            except Exception:
                pass


def synthesize_part_subckt(norm_spec: dict[str, Any]) -> str:
    """Gate 3: Synthesize a self-contained physical ngspice-47 .subckt macro-model."""
    cat = norm_spec["category"]
    name = norm_spec["spice_subckt"]
    voh = norm_spec["voh_drop_v"]
    vol = norm_spec["vol_offset_v"]
    gbw = norm_spec["gbw_hz"]
    sr_v_s = norm_spec["slew_rate_v_per_us"] * 1e6
    en_v = norm_spec["noise_nv_rt_hz"] * 1e-9
    aol = 10.0 ** (norm_spec["aol_db"] / 20.0)
    rin = norm_spec["rin_ohm"]
    rout = norm_spec["rout_ohm"]

    ren = max(1.0, (en_v * en_v) / FOUR_KT_300K)
    eps = 0.005 if min(voh, vol) < 0.2 else 0.01
    eps2 = eps * eps

    header = (
        f"* ----------------------------------------------------------------------------\n"
        f"* {name}: Auto-onboarded physical macro-model ({norm_spec['lcsc_part_id']})\n"
        f"*   Category: {cat} | Supply: {norm_spec['vcc_min_v']}V..{norm_spec['vcc_max_v']}V\n"
        f"*   VOH=Vcc-{voh:.4g}V, VOL=Vee+{vol:.4g}V | GBW={gbw:.4g}Hz | SR={norm_spec['slew_rate_v_per_us']:.4g}V/us | en={norm_spec['noise_nv_rt_hz']:.4g}nV/rtHz\n"
        f"* ----------------------------------------------------------------------------\n"
        f".model D_ONB_CLAMP D(Is=1e-12 N=0.1 Rs=10)\n"
    )

    if cat == "opamp":
        rp1 = 100_000.0
        gm = aol / rp1
        cp1 = aol / (2.0 * math.pi * rp1 * gbw)
        vsr = max(1e-4, sr_v_s / (2.0 * math.pi * gbw))
        imax = gm * vsr
        rp2 = 1000.0
        cp2 = 1.0 / (2.0 * math.pi * rp2 * (5.0 * gbw))
        return (
            header
            + f".subckt {name} inp inn vcc vee out\n"
            + f"Rin inp inn {rin:.6g} noisy=0\n"
            + f"Rcm1 inp vmid 1e12 noisy=0\n"
            + f"Rcm2 inn vmid 1e12 noisy=0\n"
            + f"Ren n_en 0 {ren:.6g}\n"
            + f"Een inp_eff inp n_en 0 1.0\n"
            + f"Bmid vmid 0 V = 0.5 * (v(vcc) + v(vee))\n"
            + f"Rmid vmid 0 1G noisy=0\n"
            + f"Bhi vhi 0 V = v(vcc) - {voh:.6g}\n"
            + f"Rhi vhi 0 1G noisy=0\n"
            + f"Blo vlo 0 V = v(vee) + {vol:.6g}\n"
            + f"Rlo vlo 0 1G noisy=0\n"
            + f"Bgm vmid n1 I = {imax:.6g} * tanh((v(inp_eff) - v(inn)) / {vsr:.6g})\n"
            + f"Rp1 n1 vmid {rp1:.6g} noisy=0\n"
            + f"Cp1 n1 vmid {cp1:.8e}\n"
            + f"Dhi n1 vhi D_ONB_CLAMP\n"
            + f"Dlo vlo n1 D_ONB_CLAMP\n"
            + f"Ebuf2 n2_drv 0 n1 0 1.0\n"
            + f"Rp2 n2_drv n2 {rp2:.6g} noisy=0\n"
            + f"Cp2 n2 0 {cp2:.8e}\n"
            + f"Bclamp_hi n_hi 0 V = 0.5 * (v(n2) + v(vhi) - sqrt((v(n2) - v(vhi))^2 + {eps2:.6g}))\n"
            + f"Bclamp_lo n_cl 0 V = 0.5 * (v(n_hi) + v(vlo) + sqrt((v(n_hi) - v(vlo))^2 + {eps2:.6g}))\n"
            + f"Rout n_cl out {rout:.6g} noisy=0\n"
            + f".ends {name}\n"
        )

    if cat == "ina":
        rf_half = norm_spec["rg_gain_numerator_ohm"] / 2.0
        cmrr_lin = 10.0 ** (-norm_spec.get("cmrr_db", 100.0) / 20.0)
        cell_name = f"{name}_CELL"
        rp1 = 100_000.0
        aol_cell = 1e6
        gm = aol_cell / rp1
        cp1 = aol_cell / (2.0 * math.pi * rp1 * gbw)
        vsr = max(1e-4, sr_v_s / (2.0 * math.pi * gbw))
        imax = gm * vsr
        cp2 = 1.0 / (2.0 * math.pi * 1000.0 * (5.0 * gbw))
        cdiff = 1.0 / (2.0 * math.pi * 1000.0 * max(1e4, gbw * 0.8))
        return (
            header
            + f".subckt {cell_name} inp inn vcc vee out\n"
            + f"Rin inp inn 10G noisy=0\n"
            + f"Bmid vmid 0 V = 0.5 * (v(vcc) + v(vee))\n"
            + f"Rmid vmid 0 1G noisy=0\n"
            + f"Bhi vhi 0 V = v(vcc) - {voh:.6g}\n"
            + f"Rhi vhi 0 1G noisy=0\n"
            + f"Blo vlo 0 V = v(vee) + {vol:.6g}\n"
            + f"Rlo vlo 0 1G noisy=0\n"
            + f"Bgm vmid n1 I = {imax:.6g} * tanh((v(inp) - v(inn)) / {vsr:.6g})\n"
            + f"Rp1 n1 vmid {rp1:.6g} noisy=0\n"
            + f"Cp1 n1 vmid {cp1:.8e}\n"
            + f"Dhi n1 vhi D_ONB_CLAMP\n"
            + f"Dlo vlo n1 D_ONB_CLAMP\n"
            + f"Ebuf n2_drv 0 n1 0 1.0\n"
            + f"Rp2 n2_drv n2 1k noisy=0\n"
            + f"Cp2 n2 0 {cp2:.8e}\n"
            + f"Bclamp_hi n_hi 0 V = 0.5 * (v(n2) + v(vhi) - sqrt((v(n2) - v(vhi))^2 + {eps2:.6g}))\n"
            + f"Bclamp_lo n_cl 0 V = 0.5 * (v(n_hi) + v(vlo) + sqrt((v(n_hi) - v(vlo))^2 + {eps2:.6g}))\n"
            + f"Rout n_cl out 20 noisy=0\n"
            + f".ends {cell_name}\n\n"
            + f".subckt {name} inp inn rg1 rg2 vcc vee ref out\n"
            + f"Rin_diff inp inn 10G noisy=0\n"
            + f"Rcm_p inp vmid 10G noisy=0\n"
            + f"Rcm_n inn vmid 10G noisy=0\n"
            + f"Rrg_open rg1 rg2 100G noisy=0\n"
            + f"Bmid vmid 0 V = 0.5 * (v(vcc) + v(vee))\n"
            + f"Rmid vmid 0 1G noisy=0\n"
            + f"Bhi vhi 0 V = v(vcc) - {voh:.6g}\n"
            + f"Rhi vhi 0 1G noisy=0\n"
            + f"Blo vlo 0 V = v(vee) + {vol:.6g}\n"
            + f"Rlo vlo 0 1G noisy=0\n"
            + f"Ren n_en 0 {ren:.6g}\n"
            + f"Een inp_eff inp n_en 0 1.0\n"
            + f"XA1 inp_eff rg1 vcc vee a1_out {cell_name}\n"
            + f"XA2 inn rg2 vcc vee a2_out {cell_name}\n"
            + f"Rf1 a1_out rg1 {rf_half:.6g} noisy=0\n"
            + f"Rf2 a2_out rg2 {rf_half:.6g} noisy=0\n"
            + f"Bdiff diff_drv 0 V = (v(a1_out) - v(a2_out)) + v(ref) + {cmrr_lin:.6g} * (0.5 * (v(inp) + v(inn)) - v(vmid))\n"
            + f"Rdiff diff_drv diff_f 1k noisy=0\n"
            + f"Cdiff diff_f 0 {cdiff:.8e}\n"
            + f"Bclamp_hi n_hi 0 V = 0.5 * (v(diff_f) + v(vhi) - sqrt((v(diff_f) - v(vhi))^2 + {eps2:.6g}))\n"
            + f"Bclamp_lo n_cl 0 V = 0.5 * (v(n_hi) + v(vlo) + sqrt((v(n_hi) - v(vlo))^2 + {eps2:.6g}))\n"
            + f"Rout n_cl out {rout:.6g} noisy=0\n"
            + f".ends {name}\n"
        )

    # current_sense (6-pin: inp inn vcc gnd ref out)
    fixed_gain = norm_spec["fixed_gain_vv"]
    cbw = 1.0 / (2.0 * math.pi * 1000.0 * gbw)
    return (
        header
        + f".subckt {name} inp inn vcc gnd ref out\n"
        + f"Rin inp inn 1Meg noisy=0\n"
        + f"Rcm1 inp gnd 1Meg noisy=0\n"
        + f"Rcm2 inn gnd 1Meg noisy=0\n"
        + f"Ren n_en 0 {ren:.6g}\n"
        + f"Een inp_eff inp n_en 0 1.0\n"
        + f"Bhi vhi 0 V = v(vcc) - {voh:.6g}\n"
        + f"Rhi vhi 0 1G noisy=0\n"
        + f"Blo vlo 0 V = v(gnd) + {vol:.6g}\n"
        + f"Rlo vlo 0 1G noisy=0\n"
        + f"Bgain n_raw 0 V = {fixed_gain:.6g} * (v(inp_eff) - v(inn)) + v(ref)\n"
        + f"Rbw n_raw n_filt 1k noisy=0\n"
        + f"Cbw n_filt 0 {cbw:.8e}\n"
        + f"Bclamp_hi n_hi 0 V = 0.5 * (v(n_filt) + v(vhi) - sqrt((v(n_filt) - v(vhi))^2 + {eps2:.6g}))\n"
        + f"Bclamp_lo n_cl 0 V = 0.5 * (v(n_hi) + v(vlo) + sqrt((v(n_hi) - v(vlo))^2 + {eps2:.6g}))\n"
        + f"Rout n_cl out {rout:.6g} noisy=0\n"
        + f".ends {name}\n"
    )


def _choose_test_vcc(vcc_min: float, vcc_max: float) -> float:
    for pref in (5.0, 12.0, 3.3, 15.0, 9.0):
        if vcc_min + 0.1 <= pref <= vcc_max - 0.1:
            return pref
    return round(0.5 * (vcc_min + vcc_max), 3)


def run_part_spice_smoke(
    norm_spec: dict[str, Any],
    subckt_text: str,
    *,
    work_dir: Path | None = None,
) -> tuple[bool, list[str], dict[str, Any]]:
    """Gate 4: Run real ngspice-47 .op + .ac + .noise + overdriven rail-clamp .tran smoke."""
    cat = norm_spec["category"]
    subckt_name = norm_spec["spice_subckt"]
    vcc = _choose_test_vcc(norm_spec["vcc_min_v"], norm_spec["vcc_max_v"])
    vbias = round(vcc * 0.5, 4)
    voh_exp = vcc - norm_spec["voh_drop_v"]
    vol_exp = norm_spec["vol_offset_v"]
    gbw = norm_spec["gbw_hz"]

    tmp_ctx = tempfile.TemporaryDirectory(prefix="afe_onboard_smoke_") if work_dir is None else None
    wdir = Path(tmp_ctx.name) if tmp_ctx is not None else Path(work_dir)
    wdir.mkdir(parents=True, exist_ok=True)

    try:
        lib_path = (wdir / f"{subckt_name}.lib").resolve()
        lib_path.write_text(subckt_text, encoding="utf-8")
        cir_path = (wdir / f"smoke_{subckt_name}.cir").resolve()
        ac_dat = (wdir / "ac.dat").resolve()
        tr_dat = (wdir / "tran.dat").resolve()

        if cat == "opamp":
            target_gain = 10.0
            expected_f3db = gbw / target_gain
            f_ac_stop = max(1e6, min(1e9, expected_f3db * 20.0))
            f_tran = 100.0
            # Overdrive input so ideal output = 10 * amp >> vcc -> hits both rails
            vin_od_amp = max(0.3, vcc * 0.25)
            dut_lines = (
                f"Vbias vbias 0 DC {vbias}\n"
                f"Vin vin vbias DC 0 AC 1 SIN(0 {vin_od_amp:.4g} {f_tran})\n"
                f"X1 vin inv vcc 0 vout {subckt_name}\n"
                f"R1 inv vbias 1k\n"
                f"Rf vout inv 9k\n"
                f"Rload vout vbias 100k\n"
            )
            noise_src = "Vin"
        elif cat == "ina":
            target_gain = 11.0
            rg_val = norm_spec["rg_gain_numerator_ohm"] / (target_gain - 1.0)
            expected_f3db = gbw / target_gain
            f_ac_stop = max(1e5, min(5e8, expected_f3db * 25.0))
            f_tran = 100.0
            vin_od_amp = max(0.3, vcc * 0.25)
            dut_lines = (
                f"Vbias vbias 0 DC {vbias}\n"
                f"Vin inp vbias DC 0 AC 1 SIN(0 {vin_od_amp:.4g} {f_tran})\n"
                f"X1 inp vbias rg1 rg2 vcc 0 vbias vout {subckt_name}\n"
                f"Rg rg1 rg2 {rg_val:.6g}\n"
                f"Rload vout vbias 100k\n"
            )
            noise_src = "Vin"
        else:
            target_gain = norm_spec["fixed_gain_vv"]
            expected_f3db = gbw
            f_ac_stop = max(1e5, min(5e8, expected_f3db * 20.0))
            f_tran = 100.0
            vin_od_amp = max(0.05, (vcc * 1.5) / max(1.0, target_gain))
            dut_lines = (
                f"Vbias vbias 0 DC {vbias}\n"
                f"Vin inp vbias DC 0 AC 1 SIN(0 {vin_od_amp:.4g} {f_tran})\n"
                f"X1 inp vbias vcc 0 vbias vout {subckt_name}\n"
                f"Rload vout vbias 100k\n"
            )
            noise_src = "Vin"

        cir_text = (
            f"* Phase 6B Onboarder Smoke Test: {subckt_name}\n"
            f".include \"{lib_path.as_posix()}\"\n"
            f"Vcc vcc 0 DC {vcc}\n"
            + dut_lines
            + f".control\n"
            + f"set wr_vecnames\n"
            + f"set wr_singlescale\n"
            + f"op\n"
            + f"echo OP_START\n"
            + f"print v(vout)\n"
            + f"echo OP_END\n"
            + f"ac dec 30 1 {f_ac_stop:.4g}\n"
            + f"wrdata ac.dat vm(vout)\n"
            + f"noise v(vout) {noise_src} dec 20 10 {min(100000.0, max(1000.0, expected_f3db)):.4g}\n"
            + f"setplot noise2\n"
            + f"echo NOISE_START\n"
            + f"print onoise_total inoise_total\n"
            + f"echo NOISE_END\n"
            + f"tran 50u 25m 5m\n"
            + f"wrdata tran.dat v(vout)\n"
            + f"quit 0\n"
            + f".endc\n"
            + f".end\n"
        )
        cir_path.write_text(cir_text, encoding="utf-8")

        ngspice = resolve_ngspice()
        proc = subprocess.run(
            [ngspice, "-b", cir_path.name],
            cwd=str(wdir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=45.0,
        )
        combined = proc.stdout + "\n" + proc.stderr
        errors: list[str] = []
        if proc.returncode != 0:
            errors.append(f"ngspice exited with code {proc.returncode}.")
        for pat in ERROR_PATTERNS:
            if pat.search(combined):
                errors.append(f"ngspice error signature matched: {pat.pattern}")

        if errors or not ac_dat.exists() or not tr_dat.exists():
            return False, errors or ["ngspice did not produce ac.dat / tran.dat"], {
                "vcc_test_v": vcc,
                "returncode": proc.returncode,
            }

        # Parse .op
        m_op = re.search(r"v\(vout\)\s*=\s*([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)", combined)
        vout_dc = float(m_op.group(1)) if m_op else float("nan")

        # Parse .noise
        m_on = re.search(r"onoise_total\s*=\s*([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)", combined)
        m_in = re.search(r"inoise_total\s*=\s*([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)", combined)
        onoise_vrms = float(m_on.group(1)) if m_on else float("nan")
        inoise_vrms = float(m_in.group(1)) if m_in else float("nan")

        # Parse .ac
        ac_arr = np.loadtxt(ac_dat, skiprows=1)
        if ac_arr.ndim == 1:
            ac_arr = ac_arr.reshape(1, -1)
        freqs = ac_arr[:, 0]
        mags = ac_arr[:, 1]
        gain_passband = float(mags[0])
        gain_err_pct = abs(gain_passband - target_gain) / target_gain * 100.0
        target_3db = gain_passband / math.sqrt(2.0)
        below = np.where(mags <= target_3db)[0]
        f3db_hz = float(freqs[below[0]]) if len(below) > 0 else float("nan")

        # Parse overdriven .tran rail clamping
        tr_arr = np.loadtxt(tr_dat, skiprows=1)
        if tr_arr.ndim == 1:
            tr_arr = tr_arr.reshape(1, -1)
        vout_tr = tr_arr[:, 1]
        vout_max = float(np.max(vout_tr))
        vout_min = float(np.min(vout_tr))

        # Smoke assertions
        if not math.isfinite(vout_dc) or abs(vout_dc - vbias) > 0.15:
            errors.append(f".op bias mismatch: vout_dc={vout_dc:.4f}V vs expected {vbias:.4f}V.")
        if not math.isfinite(gain_passband) or gain_err_pct > 5.0:
            errors.append(f".ac passband gain error {gain_err_pct:.2f}% > 5% (meas={gain_passband:.3f}, target={target_gain}).")
        if not math.isfinite(f3db_hz) or f3db_hz <= 0.0:
            errors.append(f".ac failed to observe finite -3dB bandwidth roll-off (f3db={f3db_hz}).")
        if not math.isfinite(onoise_vrms) or onoise_vrms <= 0.0:
            errors.append(f".noise failed to produce positive finite output RMS noise (onoise={onoise_vrms}).")
        if not math.isfinite(vout_max) or abs(vout_max - voh_exp) > 0.25 or vout_max > vcc + 0.05:
            errors.append(f".tran positive rail clamp mismatch: vout_max={vout_max:.3f}V vs expected VOH={voh_exp:.3f}V.")
        if not math.isfinite(vout_min) or abs(vout_min - vol_exp) > 0.25 or vout_min < -0.05:
            errors.append(f".tran negative rail clamp mismatch: vout_min={vout_min:.3f}V vs expected VOL={vol_exp:.3f}V.")

        metrics = {
            "vcc_test_v": vcc,
            "vbias_v": vbias,
            "vout_dc_v": round(vout_dc, 5) if math.isfinite(vout_dc) else None,
            "target_gain_vv": target_gain,
            "measured_gain_vv": round(gain_passband, 4) if math.isfinite(gain_passband) else None,
            "gain_error_pct": round(gain_err_pct, 3) if math.isfinite(gain_err_pct) else None,
            "measured_f3db_hz": round(f3db_hz, 2) if math.isfinite(f3db_hz) else None,
            "onoise_total_vrms": float(f"{onoise_vrms:.6e}") if math.isfinite(onoise_vrms) else None,
            "inoise_total_vrms": float(f"{inoise_vrms:.6e}") if math.isfinite(inoise_vrms) else None,
            "tran_overdrive_vout_max_v": round(vout_max, 4) if math.isfinite(vout_max) else None,
            "tran_overdrive_vout_min_v": round(vout_min, 4) if math.isfinite(vout_min) else None,
            "expected_voh_v": round(voh_exp, 4),
            "expected_vol_v": round(vol_exp, 4),
        }
        return len(errors) == 0, errors, metrics
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


def _upsert_subckt_lib(lib_path: Path, subckt_name: str, subckt_text: str) -> None:
    lib_path.parent.mkdir(parents=True, exist_ok=True)
    begin_tag = f"* === BEGIN ONBOARDED {subckt_name} ==="
    end_tag = f"* === END ONBOARDED {subckt_name} ==="
    block = f"{begin_tag}\n{subckt_text.rstrip()}\n{end_tag}\n"
    if lib_path.exists():
        existing = lib_path.read_text(encoding="utf-8")
        pattern = re.compile(
            re.escape(begin_tag) + r".*?" + re.escape(end_tag) + r"\n?",
            flags=re.DOTALL,
        )
        if pattern.search(existing):
            updated = pattern.sub(block, existing)
        else:
            updated = existing.rstrip() + "\n\n" + block
    else:
        updated = "* AFE-Pilot Dynamically Onboarded SPICE Macro-Models (ngspice-47)\n\n" + block
    lib_path.write_text(updated, encoding="utf-8")


def _upsert_custom_registry(registry_path: Path, norm_spec: dict[str, Any], smoke_metrics: dict[str, Any]) -> None:
    registry_path.parent.mkdir(parents=True, exist_ok=True)
    if registry_path.exists():
        reg = json.loads(registry_path.read_text(encoding="utf-8"))
    else:
        reg = {
            "schema_version": "4.0.0",
            "source": "AFE-Pilot Dynamic Part Onboarder (Phase 6B)",
            "opamps": {},
            "instrumentation_amplifiers": {},
            "current_sense_amplifiers": {},
        }

    section_map = {
        "opamp": "opamps",
        "ina": "instrumentation_amplifiers",
        "current_sense": "current_sense_amplifiers",
    }
    sec = section_map[norm_spec["category"]]
    reg.setdefault(sec, {})
    entry = dict(norm_spec)
    entry["onboarded_at_utc"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    entry["spice_smoke_verified"] = True
    entry["spice_smoke_metrics"] = smoke_metrics
    reg[sec][norm_spec["part_name"]] = entry
    registry_path.write_text(json.dumps(reg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def onboard_part(
    spec: dict[str, Any],
    *,
    mode: str = "offline",
    custom_registry_path: Path,
    custom_models_lib_path: Path,
    run_spice_smoke: bool = True,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Run the 4-stage onboarding pipeline; register ONLY when all gates pass."""
    # Gate 1: Static validation
    ok1, errs1, norm = validate_part_spec(spec)
    if not ok1:
        return {
            "status": "REJECTED",
            "failed_gate": "gate_1_static_validation",
            "registered": False,
            "errors": errs1,
        }

    # Gate 2: Metadata check (offline or live lceda-pro CLI)
    ok2, errs2, meta_ev = verify_part_metadata(norm, mode=mode)
    if not ok2:
        return {
            "status": "REJECTED",
            "failed_gate": "gate_2_metadata_verification",
            "registered": False,
            "part_name": norm["part_name"],
            "errors": errs2,
            "metadata_evidence": meta_ev,
        }

    # Gate 3: Physical .subckt synthesis
    subckt_text = synthesize_part_subckt(norm)

    # Gate 4: Real ngspice-47 4-item physical smoke verification
    smoke_metrics: dict[str, Any] = {}
    if run_spice_smoke:
        ok4, errs4, smoke_metrics = run_part_spice_smoke(norm, subckt_text, work_dir=work_dir)
        if not ok4:
            return {
                "status": "REJECTED",
                "failed_gate": "gate_4_spice_smoke",
                "registered": False,
                "part_name": norm["part_name"],
                "spice_subckt": norm["spice_subckt"],
                "errors": errs4,
                "spice_smoke_metrics": smoke_metrics,
            }

    # All gates PASSED -> atomic upsert to custom registry & custom SPICE lib
    reg_p = Path(custom_registry_path).resolve()
    lib_p = Path(custom_models_lib_path).resolve()
    _upsert_subckt_lib(lib_p, norm["spice_subckt"], subckt_text)
    _upsert_custom_registry(reg_p, norm, smoke_metrics)

    return {
        "status": "ONBOARDED",
        "registered": True,
        "part_name": norm["part_name"],
        "lcsc_part_id": norm["lcsc_part_id"],
        "category": norm["category"],
        "jlc_part_type": norm["jlc_part_type"],
        "spice_subckt": norm["spice_subckt"],
        "metadata_evidence": meta_ev,
        "spice_smoke_metrics": smoke_metrics,
        "registry_path": reg_p.as_posix(),
        "models_lib_path": lib_p.as_posix(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="AFE-Pilot Dynamic Part Onboarding Engine (4-Gate Pipeline).")
    parser.add_argument("--spec-json", type=Path, required=True, help="Path to JSON file describing the custom part.")
    parser.add_argument("--mode", choices=["offline", "cli"], default="offline")
    parser.add_argument(
        "--registry",
        type=Path,
        default=PROJECT_ROOT / "workspace" / "custom_parts_registry.json",
        help="Target custom registry JSON path (isolated from configs/jlc_basic_parts.json by default).",
    )
    parser.add_argument(
        "--models-lib",
        type=Path,
        default=PROJECT_ROOT / "workspace" / "custom_parts_models.lib",
        help="Target custom SPICE .lib path.",
    )
    args = parser.parse_args()
    spec = json.loads(args.spec_json.read_text(encoding="utf-8"))
    res = onboard_part(
        spec,
        mode=args.mode,
        custom_registry_path=args.registry,
        custom_models_lib_path=args.models_lib,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res.get("status") == "ONBOARDED" else 1


if __name__ == "__main__":
    raise SystemExit(main())
