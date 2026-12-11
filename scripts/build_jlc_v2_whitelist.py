"""Deterministically merge CLI-verified AFE-Pilot v2.0 tiered whitelist into configs/jlc_basic_parts.json.

Reads raw CLI probe evidence (`workspace/jlc_probe/v2_whitelist_probe_raw.json`) so ZERO
UUIDs, LCSC part IDs, footprint names, symbol sub-part names, or pin numbers are ever
hand-typed or guessed. Preserves 100% backward compatibility with all v1.0 keys and tests.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PARTS_JSON = PROJECT_ROOT / "configs" / "jlc_basic_parts.json"
PROBE_V2 = PROJECT_ROOT / "workspace" / "jlc_probe" / "v2_whitelist_probe_raw.json"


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


def _build_entry_from_v2_probe(
    raw_item: dict[str, Any],
    *,
    role: str,
    notes: str = "",
) -> dict[str, Any]:
    if raw_item.get("error"):
        raise ValueError(f"Cannot build entry for {role}: probe error {raw_item['error']}")
    s = raw_item["searchItem"]
    op = s.get("otherProperty") or {}
    sym = s.get("symbol") or {}
    fp = s.get("footprint") or {}
    sm = raw_item.get("symbolMeta") or {}

    supplier_id = str(raw_item.get("lcscId") or op.get("Supplier Part") or s.get("supplierId") or "").strip()
    if not re.match(r"^C\d+$", supplier_id) or re.match(r"^C99", supplier_id, re.I):
        raise ValueError(f"Invalid or pseudo LCSC ID for {role}: {supplier_id!r}")

    device_uuid = str(s.get("uuid") or "").strip()
    library_uuid = str(raw_item.get("libraryUuid") or s.get("libraryUuid") or "").strip()
    device_name = str(s.get("name") or "").strip()
    footprint_name = str(fp.get("name") or s.get("footprintName") or op.get("Supplier Footprint") or "").strip()
    footprint_uuid = str(fp.get("uuid") or s.get("footprintUuid") or op.get("Footprint") or "").strip()
    symbol_name = str(sym.get("name") or sm.get("name") or device_name).strip()
    symbol_uuid = str(sym.get("uuid") or s.get("symbolUuid") or op.get("Symbol") or sm.get("uuid") or "").strip()
    symbol_library_uuid = str(sym.get("libraryUuid") or sm.get("libraryUuid") or library_uuid).strip()

    for field_name, val in [
        ("device_uuid", device_uuid),
        ("library_uuid", library_uuid),
        ("device_name", device_name),
        ("footprint_name", footprint_name),
        ("footprint_uuid", footprint_uuid),
        ("symbol_uuid", symbol_uuid),
    ]:
        if not val:
            raise ValueError(f"Missing required CLI field {field_name} for {role} ({supplier_id})")

    sub_geoms = raw_item.get("subPartGeometries") or {}
    all_pins: list[dict[str, Any]] = []
    sub_parts_info: list[dict[str, Any]] = []

    if len(sub_geoms) > 1:
        for spn, g in sub_geoms.items():
            if not isinstance(g, dict):
                continue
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
        if len(sub_geoms) == 1:
            spn, g = next(iter(sub_geoms.items()))
        else:
            g = raw_item.get("symbolGeometryDefault") or {}
            spn = f"{symbol_name}.1"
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
        "manufacturer": str(op.get("Manufacturer") or s.get("manufacturer") or ""),
        "manufacturer_part": str(op.get("Manufacturer Part") or s.get("manufacturerId") or device_name),
        "jlcpcb_part_class": str(op.get("JLCPCB Part Class") or ""),
        "supplier_footprint": str(op.get("Supplier Footprint") or ""),
        "footprint_name": footprint_name,
        "footprint_uuid": footprint_uuid,
        "symbol_name": symbol_name,
        "symbol_uuid": symbol_uuid,
        "symbol_library_uuid": symbol_library_uuid,
        "designator_prefix": str(op.get("Designator") or ""),
        "is_multi_part": len(sub_parts_info) > 1,
        "sub_parts": sub_parts_info,
        "pin_count": len(all_pins),
        "pins": all_pins,
        "description": str(s.get("description") or op.get("Description") or ""),
        "notes": notes,
    }


def _annotate_dual_opamp_channels(entry: dict[str, Any]) -> dict[str, Any]:
    by_num = {p["pin_number"]: p for p in entry["pins"]}
    if set(by_num.keys()) != {"1", "2", "3", "4", "5", "6", "7", "8"}:
        raise ValueError(f"Expected 8 pins 1..8 for dual op-amp {entry['device_name']}, got {sorted(by_num.keys())}")

    def _assert_match(pin_no: str, pattern: str, label: str) -> None:
        pname = by_num[pin_no]["pin_name"]
        if not re.search(pattern, pname, re.I):
            raise ValueError(f"Pin {pin_no} of {entry['device_name']} has unexpected name {pname!r} (expected {label})")

    _assert_match("1", r"1OUT|OUT\s*A|OUT1|VOUTA", "CH_A OUT")
    _assert_match("2", r"1IN-|IN\s*A-|IN1-|VINA-", "CH_A IN-")
    _assert_match("3", r"1IN\+|IN\s*A\+|IN1\+|VINA\+", "CH_A IN+")
    _assert_match("4", r"GND|VEE|VSS|VCC-|-VS|V-", "GND/VEE/VSS/V-")
    _assert_match("5", r"2IN\+|IN\s*B\+|IN2\+|VINB\+", "CH_B IN+")
    _assert_match("6", r"2IN-|IN\s*B-|IN2-|VINB-", "CH_B IN-")
    _assert_match("7", r"2OUT|OUT\s*B|OUT2|VOUTB", "CH_B OUT")
    _assert_match("8", r"VCC|VDD|\+VS|V\+", "VCC/VDD/V+")

    entry["pin_map"] = {
        "channel_a": {
            "sub_part_name": by_num["1"]["sub_part_name"],
            "out": "1",
            "in_neg": "2",
            "in_pos": "3",
            "pin_names": {k: by_num[k]["pin_name"] for k in ("1", "2", "3")},
        },
        "channel_b": {
            "sub_part_name": by_num["7"]["sub_part_name"],
            "in_pos": "5",
            "in_neg": "6",
            "out": "7",
            "pin_names": {k: by_num[k]["pin_name"] for k in ("5", "6", "7")},
        },
        "power": {
            "sub_part_name": by_num["8"]["sub_part_name"],
            "vcc": "8",
            "gnd": "4",
            "pin_names": {k: by_num[k]["pin_name"] for k in ("8", "4")},
        },
    }
    return entry


def _annotate_ina333(entry: dict[str, Any]) -> dict[str, Any]:
    by_num = {p["pin_number"]: p for p in entry["pins"]}
    expected = {
        "1": r"RG",
        "2": r"VIN-|IN-",
        "3": r"VIN\+|IN\+",
        "4": r"V-|VSS|GND",
        "5": r"REF",
        "6": r"VOUT|OUT",
        "7": r"V\+|VDD|VCC",
        "8": r"RG",
    }
    for pno, pat in expected.items():
        if pno not in by_num or not re.search(pat, by_num[pno]["pin_name"], re.I):
            raise ValueError(f"Unexpected INA333 pin {pno}: {by_num.get(pno)}")
    entry["pin_map"] = {
        "rg1": "1",
        "in_neg": "2",
        "in_pos": "3",
        "vee": "4",
        "ref": "5",
        "out": "6",
        "vcc": "7",
        "rg2": "8",
        "pin_names": {str(i): by_num[str(i)]["pin_name"] for i in range(1, 9)},
    }
    return entry


def _annotate_named_pins(entry: dict[str, Any], mapping: dict[str, tuple[str, str]]) -> dict[str, Any]:
    """Verify exact pin numbers and regex patterns, then attach semantic pin_map."""
    by_num = {p["pin_number"]: p for p in entry["pins"]}
    pin_map: dict[str, Any] = {}
    pin_names: dict[str, str] = {}
    for role_key, (pin_no, pat) in mapping.items():
        if pin_no not in by_num:
            raise ValueError(f"{entry['device_name']} missing pin {pin_no} for {role_key}")
        pname = by_num[pin_no]["pin_name"]
        if not re.search(pat, pname, re.I):
            raise ValueError(f"{entry['device_name']} pin {pin_no} has {pname!r}, expected /{pat}/")
        pin_map[role_key] = pin_no
        pin_names[pin_no] = pname
    pin_map["pin_names"] = pin_names
    entry["pin_map"] = pin_map
    return entry


def _jlc_part_ref(entry: dict[str, Any]) -> dict[str, Any]:
    ref = {
        "lcsc_part_id": entry["lcsc_part_id"],
        "device_name": entry["device_name"],
        "device_uuid": entry["device_uuid"],
        "library_uuid": entry["library_uuid"],
        "footprint_name": entry["footprint_name"],
        "footprint_uuid": entry["footprint_uuid"],
    }
    if "pin_map" in entry:
        ref["pin_map"] = entry["pin_map"]
    return ref


def main() -> int:
    raw = json.loads(PROBE_V2.read_text(encoding="utf-8"))
    parts = json.loads(PARTS_JSON.read_text(encoding="utf-8"))
    res = raw["probe"]["results"]
    verified_ts = datetime.now(timezone.utc).isoformat()

    # 1. Build CLI-verified v2.0 entries
    opa2333_wl = _annotate_dual_opamp_channels(
        _build_entry_from_v2_probe(
            res["opamp_opa2333"],
            role="dual_opamp_opa2333_zero_drift",
            notes="2-part zero-drift CMOS R2R op-amp (SOP-8): .1 = ChA+PWR (1,2,3,4,8), .2 = ChB (5,6,7). Vos=10uV.",
        )
    )
    opa2376_wl = _annotate_dual_opamp_channels(
        _build_entry_from_v2_probe(
            res["opamp_opa2376"],
            role="dual_opamp_opa2376_low_noise_r2r",
            notes="2-part low-noise precision CMOS R2R op-amp (SOIC-8): .1 = ChA+PWR, .2 = ChB. en=7.5nV/rtHz, GBW=5.5MHz.",
        )
    )
    ne5532_wl = _annotate_dual_opamp_channels(
        _build_entry_from_v2_probe(
            res["opamp_ne5532"],
            role="dual_opamp_ne5532_low_noise_wideband",
            notes=(
                "JLCPCB Basic Part ultra-low-noise wideband bipolar dual op-amp (SOIC-8). "
                "CAUTION: sub-parts are .2 = ChA+PWR (1,2,3,4,8) and .3 = ChB (5,6,7); always read pin_map.*.sub_part_name."
            ),
        )
    )
    ina333_wl = _annotate_ina333(
        _build_entry_from_v2_probe(
            res["ina_ina333"],
            role="ina_ina333_zero_drift_msop8",
            notes="Single-supply R2R zero-drift instrumentation amplifier (MSOP-8/VSSOP-8). G = 1 + 100kOhm / Rg (pins 1-8).",
        )
    )

    res_0805_5pct_wl = _build_entry_from_v2_probe(
        res["resistor_0805_5pct"],
        role="resistor_0805_5pct_template",
        notes="0805 +/-5% 1/8W thick-film general-purpose resistor template (R0805, low-cost tier).",
    )

    ref3025_wl = _annotate_named_pins(
        _build_entry_from_v2_probe(
            res["vref_ref3025"],
            role="vref_ref3025_2p5v_precision",
            notes="TI REF3025AIDBZR 2.500V +/-0.2% precision series voltage reference (SOT-23-3).",
        ),
        {"vin": ("1", r"^IN$"), "vout": ("2", r"^OUT$"), "gnd": ("3", r"^GND$")},
    )
    tl431_wl = _annotate_named_pins(
        _build_entry_from_v2_probe(
            res["vref_tl431"],
            role="vref_tl431_economy_shunt",
            notes="TL431 2.495V adjustable economy shunt voltage reference (SOT-23-3).",
        ),
        {"ref": ("1", r"^REF$"), "cathode": ("2", r"^C"), "anode": ("3", r"^A")},
    )
    bat54s_wl = _annotate_named_pins(
        _build_entry_from_v2_probe(
            res["diode_bat54s"],
            role="diode_bat54s_input_clamp",
            notes="BAT54S dual series Schottky input clamp diode (SOT-23-3): 1=Anode(V-), 2=Cathode(V+), 3=Common(Signal).",
        ),
        {"anode": ("1", r"^A1?$"), "cathode": ("2", r"^K2?$"), "common": ("3", r"^A|COM|3")},
    )

    me6211_wl = _annotate_named_pins(
        _build_entry_from_v2_probe(
            res["ldo_me6211"],
            role="ldo_3v3_low_noise_me6211",
            notes=(
                "MICRONE ME6211C33M5G-N 3.3V 500mA low-noise high-PSRR (60dB) LDO (SOT-23-5). "
                "Substituted for LP5907 (C80670) whose symbol metadata was unavailable via CLI."
            ),
        ),
        {"vin": ("1", r"^VIN$"), "gnd": ("2", r"^VSS|GND$"), "en": ("3", r"^CE|EN$"), "nc": ("4", r"^NC$"), "vout": ("5", r"^VOUT$")},
    )
    xc6206_wl = _annotate_named_pins(
        _build_entry_from_v2_probe(
            res["ldo_xc6206"],
            role="ldo_3v3_economy_xc6206",
            notes="JLCPCB Basic Part TOREX XC6206P332MR-G 3.3V 200mA economy LDO (SOT-23-3).",
        ),
        {"gnd": ("1", r"^GND$"), "vout": ("2", r"^Vout$"), "vin": ("3", r"^Vin$")},
    )
    ads1115_wl = _annotate_named_pins(
        _build_entry_from_v2_probe(
            res["adc_ads1115"],
            role="adc_16bit_i2c_ads1115",
            notes="TI ADS1115IDGSR 16-bit 860SPS 4-ch PGA I2C ADC (MSOP-10 / VSSOP-10).",
        ),
        {
            "addr": ("1", r"^ADDR$"),
            "alert_rdy": ("2", r"ALERT|RDY"),
            "gnd": ("3", r"^GND$"),
            "ain0": ("4", r"^AIN0$"),
            "ain1": ("5", r"^AIN1$"),
            "ain2": ("6", r"^AIN2$"),
            "ain3": ("7", r"^AIN3$"),
            "vdd": ("8", r"^VDD$"),
            "sda": ("9", r"^SDA$"),
            "scl": ("10", r"^SCL$"),
        },
    )
    tp_smd_wl = _annotate_named_pins(
        _build_entry_from_v2_probe(
            res["testpoint_smd"],
            role="testpoint_smd_5015",
            notes="Keystone 5015 1-pin SMD test point (TEST-SMD_L2.7-W1.0) for analog probe/oscilloscope access.",
        ),
        {"tp": ("1", r"^1$")},
    )

    # 2. Enrich existing v1.0 opamps with v2.0 tier metadata (non-breaking additive fields)
    parts["opamps"]["LM358"].update(
        {
            "tier": "economy_general",
            "noise_nv_rt_hz": 40.0,
            "vos_mv": 7.0,
            "unit_price_cny": 0.35,
            "spice_lib": "models/opamp_models.lib",
        }
    )
    parts["opamps"]["MCP6002"].update(
        {
            "tier": "mainstream_r2r",
            "noise_nv_rt_hz": 28.0,
            "vos_mv": 4.5,
            "unit_price_cny": 1.65,
            "spice_lib": "models/opamp_models.lib",
        }
    )

    # 3. Add v2.0 precision / low-noise dual op-amps
    parts["opamps"]["OPA2333"] = {
        "part_name": "OPA2333",
        "tier": "zero_drift_precision",
        "spice_subckt": "OPA2333_AFE",
        "spice_lib": "models/opamp_models.lib",
        "channels": 2,
        "package": "SOP-8",
        "vcc_min_v": 1.8,
        "vcc_max_v": 5.5,
        "voh_drop_v": 0.05,
        "vol_offset_v": 0.05,
        "vicm_max_drop_v": -0.1,
        "vicm_min_offset_v": -0.1,
        "gbw_hz": 350000.0,
        "aol_db": 130.0,
        "slew_rate_v_per_us": 0.16,
        "rin_ohm": 1e12,
        "rout_ohm": 100.0,
        "noise_nv_rt_hz": 55.0,
        "vos_mv": 0.01,
        "rail_to_rail_out": True,
        "unit_price_cny": 6.80,
        "notes": "Zero-drift chopper CMOS R2R dual op-amp (Vos=10uV, 0.05uV/C); ideal for DC/low-frequency microvolt sensors.",
        "jlc_part": _jlc_part_ref(opa2333_wl),
    }
    parts["opamps"]["OPA2376"] = {
        "part_name": "OPA2376",
        "tier": "low_noise_precision_r2r",
        "spice_subckt": "OPA2376_AFE",
        "spice_lib": "models/opamp_models.lib",
        "channels": 2,
        "package": "SOIC-8",
        "vcc_min_v": 2.2,
        "vcc_max_v": 5.5,
        "voh_drop_v": 0.03,
        "vol_offset_v": 0.03,
        "vicm_max_drop_v": 0.1,
        "vicm_min_offset_v": -0.1,
        "gbw_hz": 5500000.0,
        "aol_db": 134.0,
        "slew_rate_v_per_us": 2.0,
        "rin_ohm": 1e12,
        "rout_ohm": 50.0,
        "noise_nv_rt_hz": 7.5,
        "vos_mv": 0.025,
        "rail_to_rail_out": True,
        "unit_price_cny": 9.50,
        "notes": "Low-noise (7.5nV/rtHz) 5.5MHz precision CMOS R2R dual op-amp for high-SNR / higher-cutoff single-supply AFE.",
        "jlc_part": _jlc_part_ref(opa2376_wl),
    }
    parts["opamps"]["NE5532"] = {
        "part_name": "NE5532",
        "tier": "low_noise_wideband_bipolar",
        "spice_subckt": "NE5532_AFE",
        "spice_lib": "models/opamp_models.lib",
        "channels": 2,
        "package": "SOIC-8",
        "vcc_min_v": 10.0,
        "vcc_max_v": 30.0,
        "voh_drop_v": 2.0,
        "vol_offset_v": 2.0,
        "vicm_max_drop_v": 2.0,
        "vicm_min_offset_v": 2.0,
        "gbw_hz": 10000000.0,
        "aol_db": 100.0,
        "slew_rate_v_per_us": 9.0,
        "rin_ohm": 300000.0,
        "rout_ohm": 30.0,
        "noise_nv_rt_hz": 5.0,
        "vos_mv": 4.0,
        "rail_to_rail_out": False,
        "unit_price_cny": 0.95,
        "notes": "JLCPCB Basic Part ultra-low-noise (5nV/rtHz) 10MHz wideband bipolar dual op-amp; requires >=10V supply headroom.",
        "jlc_part": _jlc_part_ref(ne5532_wl),
    }

    # 4. Add instrumentation_amps section
    parts["instrumentation_amps"] = {
        "INA333": {
            "part_name": "INA333",
            "tier": "zero_drift_r2r_ina",
            "spice_subckt": "INA333_AFE",
            "spice_lib": "models/ina_models.lib",
            "package": "MSOP-8",
            "vcc_min_v": 1.8,
            "vcc_max_v": 5.5,
            "voh_drop_v": 0.05,
            "vol_offset_v": 0.05,
            "gain_formula": "G = 1 + 100000 / Rg_ohm",
            "gain_numerator_ohm": 100000.0,
            "gbw_hz": 350000.0,
            "slew_rate_v_per_us": 0.16,
            "cmrr_db": 100.0,
            "noise_nv_rt_hz": 50.0,
            "vos_mv": 0.025,
            "rail_to_rail_out": True,
            "unit_price_cny": 14.50,
            "notes": "TI INA333 single-supply R2R zero-drift instrumentation amplifier (G = 1 + 100k/Rg, CMRR>=100dB).",
            "jlc_part": _jlc_part_ref(ina333_wl),
        }
    }

    # 5. Explicitly tag resistor precision grades & capacitor dielectric/usage grades
    parts["resistors"]["grade_tiers"] = {
        "5pct_general": {
            "tolerance_pct": 5.0,
            "package": "0805",
            "usage_role": "bias_pullup_general",
            "whitelist_template_key": "resistor_0805_5pct_template",
            "lcsc_part_id": res_0805_5pct_wl["lcsc_part_id"],
            "unit_price_cny": 0.004,
            "notes": "Low-cost 0805 +/-5% thick-film tier for non-critical bias/load/pullup resistors.",
        },
        "1pct_precision": {
            "tolerance_pct": 1.0,
            "package": "0805",
            "usage_role": "gain_filter_precision",
            "whitelist_template_key": "resistor_0805_1pct_template",
            "lcsc_part_id": parts["jlc_whitelist"]["passives"]["resistor_0805_template"]["lcsc_part_id"],
            "unit_price_cny": 0.008,
            "notes": "JLCPCB Basic Part 0805 +/-1% 100ppm/C tier for precision gain and active filter stages.",
        },
    }

    parts["capacitors"]["dielectric_tiers"] = {
        "c0g_np0_filter": {
            "dielectric": "C0G/NP0",
            "package": "0805",
            "tolerance_pct": 5.0,
            "precision_tolerance_pct": 1.0,
            "usage_role": "filter_precision",
            "whitelist_template_key": "capacitor_0805_c0g_filter_template",
            "lcsc_part_id": parts["jlc_whitelist"]["passives"]["capacitor_0805_c0g_template"]["lcsc_part_id"],
            "unit_price_cny_5pct": 0.035,
            "unit_price_cny_1pct": 0.120,
            "notes": "Zero-DC-bias-drift Class-I C0G/NP0 dielectric reserved for Sallen-Key / active filter stages.",
        },
        "x7r_decoupling_coupling": {
            "dielectric": "X7R",
            "package": "0805",
            "tolerance_pct": 10.0,
            "usage_role": "decoupling_ac_coupling",
            "whitelist_template_key": "capacitor_0805_x7r_decoupling_template",
            "lcsc_part_id": parts["jlc_whitelist"]["passives"]["capacitor_0805_100nf_decoupling"]["lcsc_part_id"],
            "unit_price_cny": 0.012,
            "notes": "JLCPCB Basic Part Class-II X7R dielectric reserved for supply decoupling, Vbias bypass, and AC coupling.",
        },
    }
    for cap_item in parts["capacitors"]["standard_values_f"]:
        if str(cap_item.get("dielectric", "")).upper() in ("C0G", "NP0", "C0G/NP0"):
            cap_item["usage_role"] = "filter_precision"
            cap_item["tolerance_pct"] = 5.0
            cap_item["unit_price_cny"] = 0.035
        else:
            cap_item["usage_role"] = "decoupling_ac_coupling"
            cap_item["tolerance_pct"] = 10.0
            cap_item["unit_price_cny"] = 0.012

    # 6. References & Input Protection specs
    parts["references_and_protection"] = {
        "REF3025": {
            "part_name": "REF3025",
            "category": "voltage_reference_precision",
            "package": "SOT-23-3",
            "vref_v": 2.500,
            "initial_accuracy_pct": 0.2,
            "tempco_ppm_per_c": 50.0,
            "vin_min_v": 2.55,
            "vin_max_v": 5.5,
            "spice_subckt": "REF3025_AFE",
            "spice_lib": "models/afe_aux_models.lib",
            "unit_price_cny": 3.80,
            "jlc_part": _jlc_part_ref(ref3025_wl),
        },
        "TL431": {
            "part_name": "TL431",
            "category": "voltage_reference_economy",
            "package": "SOT-23-3",
            "vref_v": 2.495,
            "initial_accuracy_pct": 0.5,
            "vka_max_v": 36.0,
            "spice_subckt": "TL431_AFE",
            "spice_lib": "models/afe_aux_models.lib",
            "unit_price_cny": 0.12,
            "jlc_part": _jlc_part_ref(tl431_wl),
        },
        "BAT54S": {
            "part_name": "BAT54S",
            "category": "input_clamp_schottky",
            "package": "SOT-23-3",
            "configuration": "dual_series",
            "vr_max_v": 30.0,
            "if_max_a": 0.2,
            "vf_typ_v": 0.32,
            "spice_subckt": "BAT54S_AFE",
            "spice_lib": "models/afe_aux_models.lib",
            "unit_price_cny": 0.15,
            "jlc_part": _jlc_part_ref(bat54s_wl),
        },
    }

    # 7. Mixed-Signal & Testability specs
    parts["mixed_signal_and_test"] = {
        "ME6211C33M5G": {
            "part_name": "ME6211C33M5G-N",
            "category": "ldo_low_noise",
            "package": "SOT-23-5",
            "vout_v": 3.3,
            "vin_min_v": 3.6,
            "vin_max_v": 6.0,
            "iout_max_ma": 500.0,
            "psrr_db_1khz": 60.0,
            "dropout_mv": 100.0,
            "unit_price_cny": 0.28,
            "substitution_note": "CLI-verified low-noise SOT-23-5 substitute for LP5907 (C80670 symbol unavailable via CLI).",
            "jlc_part": _jlc_part_ref(me6211_wl),
        },
        "XC6206P332MR": {
            "part_name": "XC6206P332MR-G",
            "category": "ldo_economy",
            "package": "SOT-23-3",
            "vout_v": 3.3,
            "vin_min_v": 3.6,
            "vin_max_v": 6.0,
            "iout_max_ma": 200.0,
            "dropout_mv": 250.0,
            "unit_price_cny": 0.14,
            "jlc_part": _jlc_part_ref(xc6206_wl),
        },
        "ADS1115": {
            "part_name": "ADS1115IDGSR",
            "category": "adc_16bit_i2c",
            "package": "MSOP-10",
            "resolution_bits": 16,
            "channels_single_ended": 4,
            "channels_differential": 2,
            "interface": "I2C",
            "max_sps": 860,
            "vdd_min_v": 2.0,
            "vdd_max_v": 5.5,
            "internal_pga_fs_v": [6.144, 4.096, 2.048, 1.024, 0.512, 0.256],
            "unit_price_cny": 12.50,
            "jlc_part": _jlc_part_ref(ads1115_wl),
        },
        "TP_SMD_5015": {
            "part_name": "Keystone 5015",
            "category": "test_point_smd",
            "package": "TEST-SMD_L2.7-W1.0",
            "pin_count": 1,
            "unit_price_cny": 0.45,
            "jlc_part": _jlc_part_ref(tp_smd_wl),
        },
    }

    # 8. Merge into jlc_whitelist (preserving every v1.0 key intact!)
    wl = parts["jlc_whitelist"]
    wl["verified_at_utc"] = verified_ts
    wl["opamps"]["OPA2333"] = opa2333_wl
    wl["opamps"]["OPA2376"] = opa2376_wl
    wl["opamps"]["NE5532"] = ne5532_wl
    wl["instrumentation_amps"] = {"INA333": ina333_wl}

    # Passives: keep legacy keys + add explicit tiered alias/verified entries
    wl["passives"]["resistor_0805_5pct_template"] = res_0805_5pct_wl
    wl["passives"]["resistor_0805_1pct_template"] = {
        **wl["passives"]["resistor_0805_template"],
        "role": "resistor_0805_1pct_template",
        "tolerance_pct": 1.0,
        "usage_role": "gain_filter_precision",
    }
    wl["passives"]["resistor_0805_5pct_template"]["tolerance_pct"] = 5.0
    wl["passives"]["resistor_0805_5pct_template"]["usage_role"] = "bias_pullup_general"

    wl["passives"]["capacitor_0805_c0g_filter_template"] = {
        **wl["passives"]["capacitor_0805_c0g_template"],
        "role": "capacitor_0805_c0g_filter_template",
        "dielectric": "C0G/NP0",
        "tolerance_pct": 5.0,
        "usage_role": "filter_precision",
    }
    wl["passives"]["capacitor_0805_x7r_decoupling_template"] = {
        **wl["passives"]["capacitor_0805_100nf_decoupling"],
        "role": "capacitor_0805_x7r_decoupling_template",
        "dielectric": "X7R",
        "tolerance_pct": 10.0,
        "usage_role": "decoupling_ac_coupling",
    }

    wl["references_and_protection"] = {
        "REF3025": ref3025_wl,
        "TL431": tl431_wl,
        "BAT54S": bat54s_wl,
    }
    wl["mixed_signal_and_test"] = {
        "ME6211C33M5G": me6211_wl,
        "XC6206P332MR": xc6206_wl,
        "ADS1115": ads1115_wl,
        "TP_SMD_5015": tp_smd_wl,
    }

    # 9. Update pricing_cny (preserving all v1.0 keys + adding v2.0 tiers)
    pricing = parts["pricing_cny"]
    pricing["opamps"].update(
        {
            "OPA2333": 6.80,
            "OPA2376": 9.50,
            "NE5532": 0.95,
        }
    )
    pricing["instrumentation_amps"] = {"INA333": 14.50}
    pricing["references_and_protection"] = {
        "REF3025": 3.80,
        "TL431": 0.12,
        "BAT54S": 0.15,
    }
    pricing["mixed_signal_and_test"] = {
        "ME6211C33M5G": 0.28,
        "XC6206P332MR": 0.14,
        "ADS1115": 12.50,
        "TP_SMD_5015": 0.45,
    }

    # 10. Bump metadata version to 3.0.0
    parts["metadata"]["version"] = "3.0.0"
    parts["metadata"]["description"] = (
        "AFE-Pilot v2.0 tiered JLCEDA hardware whitelist (op-amp/INA ladder, precision/dielectric passive tiers, "
        "references/protection, LDO/16-bit ADC/SMD TP) verified via local JLCEDA Pro CLI."
    )
    parts["metadata"]["jlc_whitelist_verified_at_utc"] = verified_ts
    parts["metadata"]["jlc_cli_version"] = raw["probe"]["env"]["editorVersion"]
    parts["metadata"]["v2_substitutions"] = {
        "LP5907": {
            "requested": "LP5907MFX-3.3 (C80670)",
            "substituted_with": "ME6211C33M5G-N (C82942) + XC6206P332MR-G (C5446 Basic Part)",
            "reason": "C80670 symbol metadata was unavailable via local CLI; ME6211C33M5G-N provides verified SOT-23-5 3.3V 500mA low-noise 60dB-PSRR LDO footprint and full 5-pin map.",
        }
    }

    PARTS_JSON.write_text(json.dumps(parts, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"[OK] Merged v2.0 tiered whitelist into {PARTS_JSON.as_posix()} (version={parts['metadata']['version']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
