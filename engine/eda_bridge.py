"""Stage-3 JLCEDA Pro Schematic Generator, ERC & SPICE-Topology Verifier, and Auto-Repair Loop.

Reads `circuit_params.json` (from `engine/afe_loop.py`) and the CLI-verified whitelist
`configs/jlc_basic_parts.json`, builds a clean 5-zone signal-flow schematic inside a new
isolated `.eprj3` project via `lceda-pro` CLI (`SCH_Source*` APIs), runs mandatory:
  1. Schematic ERC / DRC (`SCH_Drc.check`), and
  2. Pin-by-pin SPICE-vs-JLCEDA netlist topology comparison (`SCH_Netlist.getNetlist`),
iteratively auto-repairs any ERC or topology discrepancy (up to 5 rounds), validates the
persisted `.esch2` record stream (`format validate`), and exports a high-res PNG preview.
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from engine.calc_afe import format_spice_value
from engine.jlc_cli import (
    JlcSession,
    doctor,
    mode_query,
    resolve_cli_executable,
    run_cli,
    session_list,
)

DEFAULT_PARAMS_PATH = PROJECT_ROOT / "outputs" / "circuit_params.json"
DEFAULT_PARTS_PATH = PROJECT_ROOT / "configs" / "jlc_basic_parts.json"
DEFAULT_PREVIEW_PNG = PROJECT_ROOT / "outputs" / "afe_schematic_preview.png"
DEFAULT_REPORT_JSON = PROJECT_ROOT / "outputs" / "eda_bridge_report.json"

# Safe drawing bounds inside JLCEDA default Drawing-Symbol_A4 (title block occupies x>=460, y<=190)
SHEET_SAFE_BBOX = (60.0, 210.0, 1130.0, 760.0)

# PCB unit conversion (JLCEDA Pro PCB canvas APIs use mil)
MM_TO_MIL = 39.37007874015748
DEFAULT_BOARD_W_MM = 50.0
DEFAULT_BOARD_H_MM = 40.0
DEFAULT_CASE_NAME = "afe_mcp6002_5v_g50_fc1k"


def mm_to_mil(mm: float) -> float:
    return round(float(mm) * MM_TO_MIL, 3)


def mil_to_mm(mil: float) -> float:
    return round(float(mil) / MM_TO_MIL, 4)


# ---------------------------------------------------------------------------
# Formatting & Topology Data Structures
# ---------------------------------------------------------------------------


def format_human_ohm(ohm: float) -> str:
    """Format resistance value cleanly for schematic display (e.g. 10kΩ, 6.8kΩ, 330kΩ)."""
    raw = format_spice_value(ohm, unit="")
    # Replace trailing 'k' / 'Meg' / '' with Ω suffix
    if raw.endswith("Meg"):
        return f"{raw[:-3]}MΩ"
    if raw.endswith("k"):
        return f"{raw[:-1]}kΩ"
    return f"{raw}Ω"


@dataclass
class ComponentPlacementSpec:
    designator: str
    zone: str
    library_uuid: str
    device_name: str
    lcsc_part_id: str
    x: float
    y: float
    rotation: int = 0
    sub_part_name: Optional[str] = None
    properties: dict[str, str] = field(default_factory=dict)
    active_pin_numbers: list[str] = field(default_factory=list)
    role: str = ""
    slot_key: str = ""

    def __post_init__(self) -> None:
        if not self.slot_key:
            self.slot_key = self.designator


@dataclass
class ExpectedTopology:
    """Canonical expected connectivity derived strictly from circuit_params.json + hardware ports."""

    # Directional components: designator -> {pin_number: canonical_net_name}
    directional_pins: dict[str, dict[str, str]]
    # Symmetric 2-pin passives: designator -> (net_a, net_b) (order-independent)
    symmetric_passives: dict[str, tuple[str, str]]
    # Expected canonical net set
    expected_nets: set[str]


SUPPORTED_TOPOLOGIES = ("standard_afe", "ina_afe", "tia_afe", "notch_50hz", "current_sense_afe")


def _build_dual_opamp_directional_pins(
    op_wl: dict[str, Any],
    *,
    ch_a_nets: tuple[str, str, str],
    ch_b_nets: tuple[str, str, str],
) -> dict[str, str]:
    """Build U1 directional pin->net map strictly from whitelist pin_map (zero hardcoded pins)."""
    pm = op_wl["pin_map"]
    ch_a = pm["channel_a"]
    ch_b = pm["channel_b"]
    pwr = pm["power"]
    return {
        str(ch_a["in_pos"]): ch_a_nets[0],
        str(ch_a["in_neg"]): ch_a_nets[1],
        str(ch_a["out"]): ch_a_nets[2],
        str(ch_b["in_pos"]): ch_b_nets[0],
        str(ch_b["in_neg"]): ch_b_nets[1],
        str(ch_b["out"]): ch_b_nets[2],
        str(pwr["vcc"]): "VCC",
        str(pwr["gnd"]): "GND",
    }


def _resolve_opamp_placements(
    designator: str,
    op_wl: dict[str, Any],
    *,
    zone_a: str,
    x_a: float,
    y_a: float,
    zone_b: str,
    x_b: float,
    y_b: float,
) -> list[ComponentPlacementSpec]:
    """Emit either 1 combined 8-pin placement (for single-symbol parts like COS722/LM358_BASIC)
    or 2 dynamic sub-part placements reading pin_map.channel_a/b.sub_part_name."""
    pm = op_wl["pin_map"]
    ch_a_sub = pm["channel_a"]["sub_part_name"]
    ch_b_sub = pm["channel_b"]["sub_part_name"]
    is_single = bool(op_wl.get("is_single_symbol_dual_opamp", False)) or (ch_a_sub == ch_b_sub)

    ch_a_pins = sorted(
        {
            str(pm["channel_a"]["out"]),
            str(pm["channel_a"]["in_neg"]),
            str(pm["channel_a"]["in_pos"]),
            str(pm["power"]["vcc"]),
            str(pm["power"]["gnd"]),
        }
    )
    ch_b_pins = sorted(
        {
            str(pm["channel_b"]["in_pos"]),
            str(pm["channel_b"]["in_neg"]),
            str(pm["channel_b"]["out"]),
        }
    )
    if is_single:
        return [
            ComponentPlacementSpec(
                designator=designator,
                slot_key=f"{designator}.1",
                zone=zone_a,
                library_uuid=op_wl["library_uuid"],
                device_name=op_wl["device_name"],
                lcsc_part_id=op_wl["lcsc_part_id"],
                x=x_a,
                y=y_a,
                rotation=0,
                sub_part_name=ch_a_sub,
                active_pin_numbers=sorted(set(ch_a_pins) | set(ch_b_pins)),
                role="opamp_single_symbol_dual",
            )
        ]
    return [
        ComponentPlacementSpec(
            designator=designator,
            slot_key=f"{designator}.1",
            zone=zone_a,
            library_uuid=op_wl["library_uuid"],
            device_name=op_wl["device_name"],
            lcsc_part_id=op_wl["lcsc_part_id"],
            x=x_a,
            y=y_a,
            rotation=0,
            sub_part_name=ch_a_sub,
            active_pin_numbers=ch_a_pins,
            role="opamp_ch_a_pwr",
        ),
        ComponentPlacementSpec(
            designator=designator,
            slot_key=f"{designator}.2",
            zone=zone_b,
            library_uuid=op_wl["library_uuid"],
            device_name=op_wl["device_name"],
            lcsc_part_id=op_wl["lcsc_part_id"],
            x=x_b,
            y=y_b,
            rotation=0,
            sub_part_name=ch_b_sub,
            active_pin_numbers=ch_b_pins,
            role="opamp_ch_b",
        ),
    ]


def build_expected_topology(
    params: dict[str, Any],
    *,
    enable_test_points: bool = False,
    topology: str = "standard_afe",
    parts_cfg: Optional[dict[str, Any]] = None,
) -> ExpectedTopology:
    """Derive exact 1-to-1 electrical topology matching SPICE netlist + hardware I/O & decoupling.

    Supports `standard_afe` (default), `ina_afe`, `tia_afe`, and `notch_50hz`.
    """
    topo = str(topology or params.get("topology") or "standard_afe").strip().lower()
    if topo not in SUPPORTED_TOPOLOGIES:
        raise ValueError(f"Unsupported topology {topo!r}; expected one of {SUPPORTED_TOPOLOGIES}")

    if topo != "standard_afe":
        cfg = parts_cfg if parts_cfg is not None else json.loads(DEFAULT_PARTS_PATH.read_text(encoding="utf-8"))
        wl = cfg["jlc_whitelist"]
        comps = params.get("components") or {}

        directional: dict[str, dict[str, str]] = {
            "J_PWR": {"1": "VCC", "2": "GND"},
            "J_OUT": {"1": "VOUT", "2": "GND"},
        }
        symmetric: dict[str, tuple[str, str]] = {
            "C_DEC": ("VCC", "GND"),
        }

        if topo == "ina_afe":
            ina_key = str(comps.get("ina") or "INA333")
            ina_wl = wl["instrumentation_amps"][ina_key]
            ina_pm = ina_wl["pin_map"]
            # IRON LAW: Map INA333 pins strictly through configs/jlc_basic_parts.json pin_map
            directional["U1"] = {
                str(ina_pm["in_pos"]): "IN_P",
                str(ina_pm["in_neg"]): "IN_N",
                str(ina_pm["rg1"]): "INA_RG1",
                str(ina_pm["rg2"]): "INA_RG2",
                str(ina_pm["vcc"]): "VCC",
                str(ina_pm["vee"]): "GND",
                str(ina_pm["ref"]): "VBIAS",
                str(ina_pm["out"]): "S1_OUT",
            }
            directional["J_DIFF_IN"] = {"1": "IN_P", "2": "IN_N"}
            if comps.get("rg_ohm") is not None:
                symmetric["R_G"] = ("INA_RG1", "INA_RG2")

            ref_mode = str(comps.get("reference_mode") or "REF3025")
            if ref_mode == "REF3025":
                ref_pm = wl["references_and_protection"]["REF3025"]["pin_map"]
                directional["U_REF"] = {
                    str(ref_pm["vin"]): "VCC",
                    str(ref_pm["vout"]): "VBIAS",
                    str(ref_pm["gnd"]): "GND",
                }
            else:
                symmetric["R_BIAS1"] = ("VCC", "VBIAS")
                symmetric["R_BIAS2"] = ("VBIAS", "GND")
            symmetric["C_REF"] = ("VBIAS", "GND")

            post_lpf = comps.get("post_lpf")
            if post_lpf:
                buf_key = str(post_lpf.get("buffer_opamp") or "MCP6002")
                buf_wl = wl["opamps"][buf_key]
                directional["U2"] = _build_dual_opamp_directional_pins(
                    buf_wl,
                    ch_a_nets=("LPF_N", "VOUT", "VOUT"),
                    ch_b_nets=("VBIAS", "U2B_OUT", "U2B_OUT"),
                )
                symmetric["R_LPF"] = ("S1_OUT", "LPF_N")
                symmetric["C_LPF"] = ("LPF_N", "GND")
                symmetric["R_LOAD"] = ("VOUT", "VBIAS")
            else:
                symmetric["R_LOAD"] = ("S1_OUT", "VBIAS")

        elif topo == "tia_afe":
            op_key = str(comps.get("opamp") or "OPA2376")
            op_wl = wl["opamps"][op_key]
            # Ch A = TIA core (SUM_N -> S1_OUT), Ch B = unity output buffer (S1_OUT -> VOUT)
            directional["U1"] = _build_dual_opamp_directional_pins(
                op_wl,
                ch_a_nets=("VBIAS", "SUM_N", "S1_OUT"),
                ch_b_nets=("S1_OUT", "VOUT", "VOUT"),
            )
            directional["J_PD"] = {"1": "SUM_N", "2": "GND"}
            symmetric.update(
                {
                    "R_BIAS1": ("VCC", "VBIAS"),
                    "R_BIAS2": ("VBIAS", "GND"),
                    "C_BIAS": ("VBIAS", "GND"),
                    "R_F": ("SUM_N", "S1_OUT"),
                    "C_F": ("SUM_N", "S1_OUT"),
                    "R_LOAD": ("VOUT", "VBIAS"),
                }
            )

        elif topo == "notch_50hz":
            op_key = str(comps.get("opamp") or "MCP6002")
            op_wl = wl["opamps"][op_key]
            # Ch A = main unity output buffer (N_SUM -> VOUT), Ch B = Q-bootstrap buffer (N_Q -> S1_OUT)
            directional["U1"] = _build_dual_opamp_directional_pins(
                op_wl,
                ch_a_nets=("N_SUM", "VOUT", "VOUT"),
                ch_b_nets=("N_Q", "S1_OUT", "S1_OUT"),
            )
            directional["J_IN"] = {"1": "VIN", "2": "GND"}
            symmetric.update(
                {
                    "R_BIAS1": ("VCC", "VBIAS"),
                    "R_BIAS2": ("VBIAS", "GND"),
                    "C_BIAS": ("VBIAS", "GND"),
                    "R_T1": ("VIN", "N_R"),
                    "R_T2": ("N_R", "N_SUM"),
                    "C_T3A": ("N_R", "S1_OUT"),
                    "C_T3B": ("N_R", "S1_OUT"),
                    "C_T1": ("VIN", "N_C"),
                    "C_T2": ("N_C", "N_SUM"),
                    "R_T3A": ("N_C", "S1_OUT"),
                    "R_T3B": ("N_C", "S1_OUT"),
                    "R_Q1": ("VOUT", "N_Q"),
                    "R_Q2": ("N_Q", "VBIAS"),
                    "R_LOAD": ("VOUT", "VBIAS"),
                }
            )

        elif topo == "current_sense_afe":
            csa_wl = wl["current_sense_amps"]["INA199B1"]
            csa_pm = csa_wl["pin_map"]
            # Strictly decoupled physical SC-70-6 pin mapping from configs/jlc_basic_parts.json
            directional["U1"] = {
                str(csa_pm["ref"]): "VBIAS",
                str(csa_pm["gnd"]): "GND",
                str(csa_pm["vcc"]): "VCC",
                str(csa_pm["in_pos"]): "S1_OUT",
                str(csa_pm["in_neg"]): "SHUNT_N",
                str(csa_pm["out"]): "VOUT",
            }
            directional["J_IN"] = {"1": "S1_OUT", "2": "SHUNT_N"}
            if comps.get("esd_part"):
                esd_wl = wl["references_and_protection"][str(comps["esd_part"])]
                esd_pm = esd_wl["pin_map"]
                directional["D_ESD"] = {
                    str(esd_pm["io1"]): "VOUT",
                    str(esd_pm["gnd"]): "GND",
                    str(esd_pm["vbus"]): "VCC",
                }
            symmetric.update(
                {
                    "R_SHUNT": ("S1_OUT", "SHUNT_N"),
                    "R_BIAS1": ("VCC", "VBIAS"),
                    "R_BIAS2": ("VBIAS", "GND"),
                    "C_BIAS": ("VBIAS", "GND"),
                    "R_LOAD": ("VOUT", "GND"),
                }
            )

        if enable_test_points:
            directional.update(
                {
                    "TP_VBIAS": {"1": "VBIAS"},
                    "TP_S1": {"1": "S1_OUT"},
                    "TP_VOUT": {"1": "VOUT"},
                    "TP_GND": {"1": "GND"},
                }
            )

        nets_m: set[str] = set()
        for pmap in directional.values():
            nets_m.update(pmap.values())
        for na, nb in symmetric.values():
            nets_m.add(na)
            nets_m.add(nb)
        return ExpectedTopology(
            directional_pins=directional,
            symmetric_passives=symmetric,
            expected_nets=nets_m,
        )

    s1 = params["stages"]["stage1_noninv_amp"]

    directional: dict[str, dict[str, str]] = {
        # Dual op-amp U1 (JEDEC 8-pin verified in configs/jlc_basic_parts.json)
        "U1": {
            "1": "S1_OUT",   # Ch A OUT
            "2": "S1_INN",   # Ch A IN-
            "3": "S1_INP",   # Ch A IN+
            "4": "GND",      # VEE / VSS
            "5": "S2_INP",   # Ch B IN+
            "6": "VOUT",     # Ch B IN- (unity-gain Sallen-Key feedback)
            "7": "VOUT",     # Ch B OUT
            "8": "VCC",      # VCC / VDD
        },
        # 2.54mm 1x2P interface headers
        "J_PWR": {"1": "VCC", "2": "GND"},
        "J_IN": {"1": "VIN", "2": "GND"},
        "J_OUT": {"1": "VOUT", "2": "GND"},
    }
    if enable_test_points:
        # Mandatory TP_* designators (overrides TP_SMD_5015 default 'U?' prefix)
        directional.update(
            {
                "TP_VBIAS": {"1": "VBIAS"},
                "TP_S1": {"1": "S1_OUT"},
                "TP_VOUT": {"1": "VOUT"},
                "TP_GND": {"1": "GND"},
            }
        )

    symmetric: dict[str, tuple[str, str]] = {
        # Zone 1: Power decoupling
        "C_DEC": ("VCC", "GND"),
        # Zone 2: Virtual ground bias network
        "R_BIAS1": ("VCC", "VBIAS"),
        "R_BIAS2": ("VBIAS", "GND"),
        "C_BIAS": ("VBIAS", "GND"),
        # Zone 3: Stage 1 AC-coupled non-inverting amplifier
        "C_IN": ("VIN", "S1_INP"),
        "R_IN_BIAS": ("S1_INP", "VBIAS"),
        "R_F": ("S1_INN", "S1_OUT"),
        # Zone 4: Stage 2 Sallen-Key 2nd-order Butterworth LPF
        "R_SK1": ("S1_OUT", "SK_MID"),
        "R_SK2": ("SK_MID", "S2_INP"),
        "C_SK1": ("SK_MID", "VOUT"),
        "C_SK2": ("S2_INP", "GND"),
        # Zone 5: Output load
        "R_LOAD": ("VOUT", "GND"),
    }

    if s1.get("rg_ohm") is not None and s1.get("c_g_f") is not None:
        symmetric["R_G"] = ("S1_INN", "S1_CG")
        symmetric["C_G"] = ("S1_CG", "GND")

    nets: set[str] = set()
    for pmap in directional.values():
        nets.update(pmap.values())
    for na, nb in symmetric.values():
        nets.add(na)
        nets.add(nb)

    return ExpectedTopology(
        directional_pins=directional,
        symmetric_passives=symmetric,
        expected_nets=nets,
    )


def _passive_override_props(target_value: str, template_default_value: str) -> dict[str, str]:
    """Build safe business properties for an 0805 passive template.

    If target_value differs from the template LCSC part's native value, clear
    `Supplier Part` / `Manufacturer Part` / `LCSC Part Name` so JLCEDA ERC does not
    raise an `ATTRMATCHCODE` value-vs-SKU mismatch warning while keeping the 0805 footprint.
    """
    norm = lambda s: s.replace(" ", "").replace("ohm", "Ω").lower()
    if norm(target_value) == norm(template_default_value):
        return {"Value": target_value}
    return {
        "Value": target_value,
        "Supplier Part": "",
        "Manufacturer Part": "",
        "LCSC Part Name": "",
    }


def plan_zoned_layout(
    params: dict[str, Any],
    parts_cfg: dict[str, Any],
    *,
    enable_test_points: bool = False,
    topology: str = "standard_afe",
) -> dict[str, Any]:
    """Compute non-overlapping 5-zone left-to-right signal-flow layout inside A4 sheet bounds."""
    topo = str(topology or params.get("topology") or "standard_afe").strip().lower()
    if topo not in SUPPORTED_TOPOLOGIES:
        raise ValueError(f"Unsupported topology {topo!r}; expected one of {SUPPORTED_TOPOLOGIES}")

    wl = parts_cfg["jlc_whitelist"]
    res_wl = wl["passives"]["resistor_0805_template"]
    cap_x7r_wl = wl["passives"]["capacitor_0805_100nf_decoupling"]
    cap_c0g_wl = wl["passives"]["capacitor_0805_c0g_template"]
    hdr_2p_wl = wl["headers_2p54mm"]["1x2P"]

    def make_res(des: str, zone: str, ohm: float, x: float, y: float, rot: int) -> ComponentPlacementSpec:
        val = format_human_ohm(ohm)
        return ComponentPlacementSpec(
            designator=des,
            zone=zone,
            library_uuid=res_wl["library_uuid"],
            device_name=res_wl["device_name"],
            lcsc_part_id=res_wl["lcsc_part_id"],
            x=x,
            y=y,
            rotation=rot,
            properties=_passive_override_props(val, "10kΩ"),
            active_pin_numbers=["1", "2"],
            role="resistor",
        )

    def make_cap(
        des: str,
        zone: str,
        label: str,
        dielectric: str,
        x: float,
        y: float,
        rot: int,
    ) -> ComponentPlacementSpec:
        use_c0g = dielectric.upper().startswith("C0G") or dielectric.upper().startswith("NP0")
        tmpl = cap_c0g_wl if use_c0g else cap_x7r_wl
        native_val = "10nF" if use_c0g else "100nF"
        return ComponentPlacementSpec(
            designator=des,
            zone=zone,
            library_uuid=tmpl["library_uuid"],
            device_name=tmpl["device_name"],
            lcsc_part_id=tmpl["lcsc_part_id"],
            x=x,
            y=y,
            rotation=rot,
            properties=_passive_override_props(label, native_val),
            active_pin_numbers=["1", "2"],
            role="capacitor",
        )

    def make_hdr2(des: str, zone: str, label: str, x: float, y: float, rot: int) -> ComponentPlacementSpec:
        return ComponentPlacementSpec(
            designator=des,
            zone=zone,
            library_uuid=hdr_2p_wl["library_uuid"],
            device_name=hdr_2p_wl["device_name"],
            lcsc_part_id=hdr_2p_wl["lcsc_part_id"],
            x=x,
            y=y,
            rotation=rot,
            properties={"Value": label},
            active_pin_numbers=["1", "2"],
            role="header_1x2",
        )

    def make_test_points() -> list[ComponentPlacementSpec]:
        tp_wl = wl["mixed_signal_and_test"]["TP_SMD_5015"]
        tp_defs = [
            ("TP_GND", "zone1_power", "TP_GND", 215, 240),
            ("TP_VBIAS", "zone2_vbias", "TP_VBIAS", 390, 240),
            ("TP_S1", "zone3_stage1", "TP_S1", 685, 240),
            ("TP_VOUT", "zone5_output", "TP_VOUT", 1095, 240),
        ]
        out_tps: list[ComponentPlacementSpec] = []
        for tp_des, tp_zone, tp_val, tx, ty in tp_defs:
            if not tp_des.startswith("TP_") or re.match(r"^U\d*\??$", tp_des, re.I):
                raise ValueError(f"Test point designator must use TP_* prefix (got {tp_des!r})")
            out_tps.append(
                ComponentPlacementSpec(
                    designator=tp_des,
                    zone=tp_zone,
                    library_uuid=tp_wl["library_uuid"],
                    device_name=tp_wl["device_name"],
                    lcsc_part_id=tp_wl["lcsc_part_id"],
                    x=tx,
                    y=ty,
                    rotation=0,
                    properties={"Value": tp_val},
                    active_pin_numbers=["1"],
                    role="test_point_smd",
                )
            )
        return out_tps

    if topo != "standard_afe":
        comps = params.get("components") or {}
        spec = params.get("spec") or {}
        vcc_v = float(spec.get("vcc_v", 5.0))
        placements_m: list[ComponentPlacementSpec] = [
            make_hdr2("J_PWR", "zone1_power", f"PWR_{vcc_v:g}V", 150, 620, 0),
            make_cap("C_DEC", "zone1_power", "100nF", "X7R", 220, 620, 90),
        ]
        primary_key = ""
        primary_pm: dict[str, Any] = {}
        ann_m: list[dict[str, Any]] = []

        if topo == "ina_afe":
            ina_key = str(comps.get("ina") or "INA333")
            ina_wl = wl["instrumentation_amps"][ina_key]
            ina_pm = ina_wl["pin_map"]
            primary_key = ina_key
            primary_pm = ina_pm
            ina_pins = sorted(
                str(ina_pm[k]) for k in ("rg1", "in_neg", "in_pos", "vee", "ref", "out", "vcc", "rg2")
            )
            placements_m.append(make_hdr2("J_DIFF_IN", "zone1_power", "BRIDGE_DIFF", 150, 460, 0))
            if str(comps.get("reference_mode") or "REF3025") == "REF3025":
                ref_wl = wl["references_and_protection"]["REF3025"]
                ref_pm = ref_wl["pin_map"]
                placements_m.append(
                    ComponentPlacementSpec(
                        designator="U_REF",
                        zone="zone2_vbias",
                        library_uuid=ref_wl["library_uuid"],
                        device_name=ref_wl["device_name"],
                        lcsc_part_id=ref_wl["lcsc_part_id"],
                        x=320,
                        y=580,
                        rotation=0,
                        active_pin_numbers=sorted(str(ref_pm[k]) for k in ("vin", "vout", "gnd")),
                        role="voltage_reference",
                    )
                )
            else:
                placements_m.append(make_res("R_BIAS1", "zone2_vbias", 10_000.0, 320, 580, 90))
                placements_m.append(make_res("R_BIAS2", "zone2_vbias", 10_000.0, 320, 480, 90))
            placements_m.append(make_cap("C_REF", "zone2_vbias", "1uF", "X7R", 390, 480, 90))
            placements_m.append(
                ComponentPlacementSpec(
                    designator="U1",
                    zone="zone3_stage1",
                    library_uuid=ina_wl["library_uuid"],
                    device_name=ina_wl["device_name"],
                    lcsc_part_id=ina_wl["lcsc_part_id"],
                    x=580,
                    y=480,
                    rotation=0,
                    active_pin_numbers=ina_pins,
                    role="instrumentation_amp",
                )
            )
            if comps.get("rg_ohm") is not None:
                placements_m.append(make_res("R_G", "zone3_stage1", float(comps["rg_ohm"]), 490, 480, 90))
            post_lpf = comps.get("post_lpf")
            if post_lpf:
                buf_key = str(post_lpf.get("buffer_opamp") or "MCP6002")
                buf_wl = wl["opamps"][buf_key]
                placements_m.append(make_res("R_LPF", "zone4_stage2", float(post_lpf["r_lpf_ohm"]), 730, 480, 0))
                placements_m.append(
                    make_cap("C_LPF", "zone4_stage2", str(post_lpf["c_lpf_label"]), str(post_lpf["c_lpf_dielectric"]), 800, 400, 90)
                )
                placements_m.extend(
                    _resolve_opamp_placements(
                        "U2",
                        buf_wl,
                        zone_a="zone4_stage2",
                        x_a=900,
                        y_a=480,
                        zone_b="zone4_stage2",
                        x_b=900,
                        y_b=380,
                    )
                )
            placements_m.append(make_res("R_LOAD", "zone5_output", float(spec.get("r_load_ohm", 100_000.0)), 1020, 420, 90))
            placements_m.append(make_hdr2("J_OUT", "zone5_output", "VOUT_PORT", 1095, 480, 0))
            ann_m = [
                {"text": "ZONE 1: PWR & DIFF INPUT", "x": 95, "y": 720},
                {"text": "ZONE 2: REF3025 VBIAS", "x": 295, "y": 720},
                {"text": f"ZONE 3: {ina_key} INA (G={comps.get('gain_actual_vv', 100)}x)", "x": 475, "y": 720},
                {"text": "ZONE 4: POST-LPF & BUFFER", "x": 745, "y": 720},
                {"text": "ZONE 5: OUTPUT", "x": 1005, "y": 720},
            ]

        elif topo == "tia_afe":
            op_key = str(comps.get("opamp") or "OPA2376")
            op_wl = wl["opamps"][op_key]
            primary_key = op_key
            primary_pm = op_wl["pin_map"]
            cf_label = str(comps.get("cf_label") or "10pF").split()[0]
            placements_m.extend(
                [
                    make_hdr2("J_PD", "zone1_power", "PHOTODIODE_IN", 150, 460, 0),
                    make_res("R_BIAS1", "zone2_vbias", 100_000.0, 320, 580, 90),
                    make_res("R_BIAS2", "zone2_vbias", 5_100.0, 320, 460, 90),
                    make_cap("C_BIAS", "zone2_vbias", "10uF", "X7R", 390, 460, 90),
                    make_res("R_F", "zone3_stage1", float(comps.get("rf_ohm", 100_000.0)), 620, 580, 0),
                    make_cap("C_F", "zone3_stage1", cf_label, "C0G", 620, 640, 0),
                    *_resolve_opamp_placements(
                        "U1",
                        op_wl,
                        zone_a="zone3_stage1",
                        x_a=620,
                        y_a=460,
                        zone_b="zone4_stage2",
                        x_b=860,
                        y_b=460,
                    ),
                    make_res("R_LOAD", "zone5_output", 100_000.0, 1015, 400, 90),
                    make_hdr2("J_OUT", "zone5_output", "VOUT_PORT", 1095, 460, 0),
                ]
            )
            ann_m = [
                {"text": "ZONE 1: PWR & PHOTODIODE", "x": 95, "y": 720},
                {"text": "ZONE 2: LOW-VBIAS", "x": 295, "y": 720},
                {"text": f"ZONE 3: {op_key} TIA CORE (Rf+Cf C0G)", "x": 495, "y": 720},
                {"text": "ZONE 4: OUTPUT BUFFER", "x": 795, "y": 720},
                {"text": "ZONE 5: OUTPUT", "x": 1005, "y": 720},
            ]

        elif topo == "notch_50hz":
            op_key = str(comps.get("opamp") or "MCP6002")
            op_wl = wl["opamps"][op_key]
            primary_key = op_key
            primary_pm = op_wl["pin_map"]
            r_val = float(comps.get("r_ohm", 33_000.0))
            c_lbl = str(comps.get("c_label") or "100nF")
            rq1 = float(comps.get("rq1_ohm", 1_500.0))
            rq2 = float(comps.get("rq2_ohm", 22_000.0))
            placements_m.extend(
                [
                    make_hdr2("J_IN", "zone1_power", "VIN_PORT", 150, 460, 0),
                    make_res("R_BIAS1", "zone2_vbias", 10_000.0, 300, 600, 90),
                    make_res("R_BIAS2", "zone2_vbias", 10_000.0, 300, 480, 90),
                    make_cap("C_BIAS", "zone2_vbias", "10uF", "X7R", 370, 480, 90),
                    make_res("R_T1", "zone3_stage1", r_val, 470, 560, 0),
                    make_res("R_T2", "zone3_stage1", r_val, 570, 560, 0),
                    make_cap("C_T3A", "zone3_stage1", c_lbl, "C0G", 520, 630, 90),
                    make_cap("C_T3B", "zone3_stage1", c_lbl, "C0G", 600, 630, 90),
                    make_cap("C_T1", "zone3_stage1", c_lbl, "C0G", 470, 440, 0),
                    make_cap("C_T2", "zone3_stage1", c_lbl, "C0G", 570, 440, 0),
                    make_res("R_T3A", "zone3_stage1", r_val, 520, 360, 90),
                    make_res("R_T3B", "zone3_stage1", r_val, 600, 360, 90),
                    *_resolve_opamp_placements(
                        "U1",
                        op_wl,
                        zone_a="zone4_stage2",
                        x_a=780,
                        y_a=500,
                        zone_b="zone4_stage2",
                        x_b=780,
                        y_b=380,
                    ),
                    make_res("R_Q1", "zone4_stage2", rq1, 880, 420, 90),
                    make_res("R_Q2", "zone4_stage2", rq2, 880, 340, 90),
                    make_res("R_LOAD", "zone5_output", 100_000.0, 1015, 440, 90),
                    make_hdr2("J_OUT", "zone5_output", "VOUT_PORT", 1095, 500, 0),
                ]
            )
            ann_m = [
                {"text": "ZONE 1: PWR & INPUT", "x": 95, "y": 720},
                {"text": "ZONE 2: VBIAS", "x": 285, "y": 720},
                {"text": "ZONE 3: 50Hz TWIN-T (C0G)", "x": 465, "y": 720},
                {"text": f"ZONE 4: {op_key} Q-BOOTSTRAP", "x": 745, "y": 720},
                {"text": "ZONE 5: OUTPUT", "x": 1005, "y": 720},
            ]

        elif topo == "current_sense_afe":
            csa_wl = wl["current_sense_amps"]["INA199B1"]
            primary_key = "INA199B1"
            primary_pm = csa_wl["pin_map"]
            r_shunt_val = float(comps.get("r_shunt_ohm", 0.02))
            placements_m.extend(
                [
                    make_hdr2("J_IN", "zone1_power", "SHUNT_BUS", 150, 460, 0),
                    make_res("R_SHUNT", "zone2_vbias", r_shunt_val, 310, 560, 0),
                    make_res("R_BIAS1", "zone2_vbias", 10_000.0, 310, 430, 90),
                    make_res("R_BIAS2", "zone2_vbias", 10_000.0, 390, 430, 90),
                    make_cap("C_BIAS", "zone2_vbias", "10uF", "X7R", 460, 430, 90),
                    ComponentPlacementSpec(
                        designator="U1",
                        zone="zone3_stage1",
                        library_uuid=csa_wl["library_uuid"],
                        device_name=csa_wl["device_name"],
                        lcsc_part_id=csa_wl["lcsc_part_id"],
                        sub_part_name=None,
                        x=640,
                        y=520,
                        rotation=0,
                        properties={"Name": "INA199B1", "Comment": "INA199B1 (50V/V)"},
                        active_pin_numbers=[
                            str(primary_pm["ref"]),
                            str(primary_pm["gnd"]),
                            str(primary_pm["vcc"]),
                            str(primary_pm["in_pos"]),
                            str(primary_pm["in_neg"]),
                            str(primary_pm["out"]),
                        ],
                        role="current_sense_amp",
                    ),
                    make_res("R_LOAD", "zone5_output", 100_000.0, 960, 440, 90),
                    make_hdr2("J_OUT", "zone5_output", "VOUT_PORT", 1060, 500, 0),
                ]
            )
            if comps.get("esd_part"):
                esd_wl = wl["references_and_protection"][str(comps["esd_part"])]
                esd_pm = esd_wl["pin_map"]
                placements_m.append(
                    ComponentPlacementSpec(
                        designator="D_ESD",
                        zone="zone4_stage2",
                        library_uuid=esd_wl["library_uuid"],
                        device_name=esd_wl["device_name"],
                        lcsc_part_id=esd_wl["lcsc_part_id"],
                        sub_part_name=None,
                        x=830,
                        y=500,
                        rotation=0,
                        properties={"Name": str(comps["esd_part"]), "Comment": "5V ESD"},
                        active_pin_numbers=[str(esd_pm["io1"]), str(esd_pm["gnd"]), str(esd_pm["vbus"])],
                        role="esd_protection",
                    )
                )
            ann_m = [
                {"text": "ZONE 1: PWR & BUS", "x": 95, "y": 720},
                {"text": "ZONE 2: SHUNT & REF", "x": 285, "y": 720},
                {"text": "ZONE 3: INA199B1 (50V/V)", "x": 580, "y": 720},
                {"text": "ZONE 4: ESD CLAMP", "x": 800, "y": 720},
                {"text": "ZONE 5: OUTPUT", "x": 990, "y": 720},
            ]

        if enable_test_points:
            placements_m.extend(make_test_points())

        return {
            "topology": topo,
            "opamp_key": primary_key,
            "opamp_pin_map": primary_pm,
            "enable_test_points": enable_test_points,
            "placements": [p.__dict__ for p in placements_m],
            "annotations": ann_m,
        }

    opamp_key = params["opamp"]["part_name"]
    if opamp_key not in wl["opamps"]:
        raise KeyError(f"Op-amp {opamp_key!r} not found in configs/jlc_basic_parts.json jlc_whitelist.opamps")

    op_wl = wl["opamps"][opamp_key]

    bias = params["stages"]["bias_network"]
    s1 = params["stages"]["stage1_noninv_amp"]
    s2 = params["stages"]["stage2_sallen_key_lpf"]
    load = params["stages"]["output_load"]

    ch_a_sub = op_wl["pin_map"]["channel_a"]["sub_part_name"]
    ch_b_sub = op_wl["pin_map"]["channel_b"]["sub_part_name"]
    ch_a_pins = sorted(
        {
            op_wl["pin_map"]["channel_a"]["out"],
            op_wl["pin_map"]["channel_a"]["in_neg"],
            op_wl["pin_map"]["channel_a"]["in_pos"],
            op_wl["pin_map"]["power"]["vcc"],
            op_wl["pin_map"]["power"]["gnd"],
        }
    )
    ch_b_pins = sorted(
        {
            op_wl["pin_map"]["channel_b"]["in_pos"],
            op_wl["pin_map"]["channel_b"]["in_neg"],
            op_wl["pin_map"]["channel_b"]["out"],
        }
    )

    placements: list[ComponentPlacementSpec] = [
        # --- ZONE 1: Power & Decoupling + Signal Input Header ---
        # rot=0 keeps Pin 1 on top and Pin 2 on bottom (pins facing left) -> zero visual wire crossing!
        make_hdr2("J_PWR", "zone1_power", f"PWR_{params['spec']['vcc_v']:g}V", 150, 600, 0),
        make_cap("C_DEC", "zone1_power", "100nF", "X7R", 215, 600, 90),
        make_hdr2("J_IN", "zone1_power", "VIN_PORT", 150, 440, 0),
        # --- ZONE 2: Virtual Ground Bias Network ---
        make_res("R_BIAS1", "zone2_vbias", float(bias["r_bias1_ohm"]), 320, 560, 90),
        make_res("R_BIAS2", "zone2_vbias", float(bias["r_bias2_ohm"]), 320, 440, 90),
        make_cap("C_BIAS", "zone2_vbias", str(bias["c_bias_label"]), str(bias["c_bias_dielectric"]), 390, 440, 90),
        # --- ZONE 3: Stage 1 AC-Coupled Non-Inverting Amplifier ---
        make_cap("C_IN", "zone3_stage1", str(s1["c_in_label"]), str(s1["c_in_dielectric"]), 480, 440, 0),
        make_res("R_IN_BIAS", "zone3_stage1", float(s1["r_in_bias_ohm"]), 530, 360, 90),
        ComponentPlacementSpec(
            designator="U1",
            slot_key="U1.1",
            zone="zone3_stage1",
            library_uuid=op_wl["library_uuid"],
            device_name=op_wl["device_name"],
            lcsc_part_id=op_wl["lcsc_part_id"],
            x=620,
            y=450,
            rotation=0,
            sub_part_name=ch_a_sub,
            active_pin_numbers=ch_a_pins,
            role="opamp_ch_a_pwr",
        ),
        make_res("R_F", "zone3_stage1", float(s1["rf_ohm"]), 620, 570, 0),
        # --- ZONE 4: Stage 2 Sallen-Key 2nd-Order Butterworth LPF ---
        make_res("R_SK1", "zone4_stage2", float(s2["r_sk1_ohm"]), 750, 450, 0),
        make_res("R_SK2", "zone4_stage2", float(s2["r_sk2_ohm"]), 830, 450, 0),
        make_cap("C_SK1", "zone4_stage2", str(s2["c_sk1_label"]), str(s2["c_sk1_dielectric"]), 890, 570, 0),
        make_cap("C_SK2", "zone4_stage2", str(s2["c_sk2_label"]), str(s2["c_sk2_dielectric"]), 870, 380, 90),
        ComponentPlacementSpec(
            designator="U1",
            slot_key="U1.2",
            zone="zone4_stage2",
            library_uuid=op_wl["library_uuid"],
            device_name=op_wl["device_name"],
            lcsc_part_id=op_wl["lcsc_part_id"],
            x=930,
            y=460,
            rotation=0,
            sub_part_name=ch_b_sub,
            active_pin_numbers=ch_b_pins,
            role="opamp_ch_b",
        ),
        # --- ZONE 5: Output Load & Output Header ---
        make_res("R_LOAD", "zone5_output", float(load["r_load_ohm"]), 1025, 400, 90),
        make_hdr2("J_OUT", "zone5_output", "VOUT_PORT", 1095, 455, 0),
    ]

    if s1.get("rg_ohm") is not None and s1.get("c_g_f") is not None:
        placements.extend(
            [
                make_res("R_G", "zone3_stage1", float(s1["rg_ohm"]), 510, 570, 0),
                make_cap("C_G", "zone3_stage1", str(s1["c_g_label"]), str(s1["c_g_dielectric"]), 460, 520, 90),
            ]
        )

    if enable_test_points:
        tp_wl = wl["mixed_signal_and_test"]["TP_SMD_5015"]
        tp_defs = [
            ("TP_GND", "zone1_power", "TP_GND", 215, 340),
            ("TP_VBIAS", "zone2_vbias", "TP_VBIAS", 390, 340),
            ("TP_S1", "zone3_stage1", "TP_S1", 685, 340),
            ("TP_VOUT", "zone5_output", "TP_VOUT", 1095, 340),
        ]
        for tp_des, tp_zone, tp_val, tx, ty in tp_defs:
            if not tp_des.startswith("TP_") or re.match(r"^U\d*\??$", tp_des, re.I):
                raise ValueError(f"Test point designator must use TP_* prefix (got {tp_des!r})")
            placements.append(
                ComponentPlacementSpec(
                    designator=tp_des,
                    zone=tp_zone,
                    library_uuid=tp_wl["library_uuid"],
                    device_name=tp_wl["device_name"],
                    lcsc_part_id=tp_wl["lcsc_part_id"],
                    x=tx,
                    y=ty,
                    rotation=0,
                    properties={"Value": tp_val},
                    active_pin_numbers=["1"],
                    role="test_point_smd",
                )
            )

    annotations = [
        {"text": "ZONE 1: POWER & INPUT", "x": 95, "y": 720},
        {"text": f"ZONE 2: VBIAS ({bias['vbias_actual_v']:g}V)", "x": 295, "y": 720},
        {"text": f"ZONE 3: STAGE-1 AMP (G={s1['gain_actual_vv']:.1f}x)", "x": 475, "y": 720},
        {"text": f"ZONE 4: STAGE-2 SALLEN-KEY (fc={s2['fc_actual_hz']:.0f}Hz)", "x": 745, "y": 720},
        {"text": "ZONE 5: OUTPUT", "x": 1005, "y": 720},
        {
            "text": (
                f"AFE Auto-Design | {opamp_key} ({op_wl['lcsc_part_id']}) | "
                f"Vcc={params['spec']['vcc_v']:g}V | G={s1['gain_actual_vv']:.2f}x | "
                f"fc={s2['fc_actual_hz']:.1f}Hz"
            ),
            "x": 95,
            "y": 690,
        },
    ]

    return {
        "opamp_key": opamp_key,
        "opamp_pin_map": op_wl["pin_map"],
        "has_stage1_rg_cg": s1.get("rg_ohm") is not None and s1.get("c_g_f") is not None,
        "enable_test_points": enable_test_points,
        "placements": [p.__dict__ for p in placements],
        "annotations": annotations,
    }


def validate_layout_geometry(layout: dict[str, Any]) -> list[str]:
    """Static pre-flight geometry check: verify all anchors are inside safe A4 bounds and non-overlapping."""
    errors: list[str] = []
    xmin, ymin, xmax, ymax = SHEET_SAFE_BBOX
    comps = layout["placements"]

    for c in comps:
        x, y = float(c["x"]), float(c["y"])
        if not (xmin <= x <= xmax and ymin <= y <= ymax):
            errors.append(f"{c['designator']} at ({x}, {y}) is outside safe A4 bbox {SHEET_SAFE_BBOX}")

    for i in range(len(comps)):
        for j in range(i + 1, len(comps)):
            a, b = comps[i], comps[j]
            dx = abs(float(a["x"]) - float(b["x"]))
            dy = abs(float(a["y"]) - float(b["y"]))
            # Minimum clearance between component centers
            if dx < 40.0 and dy < 40.0:
                errors.append(
                    f"Potential overlap between {a['designator']} ({a['x']},{a['y']}) "
                    f"and {b['designator']} ({b['x']},{b['y']})"
                )
    return errors


# ---------------------------------------------------------------------------
# JLCEDA Netlist Parser & SPICE-Topology Comparator
# ---------------------------------------------------------------------------


def _canonical_base_designator(raw_des: str) -> str:
    """Normalize multi-part designators like 'U1.1' or 'U1.2' -> 'U1'; keep others intact."""
    s = str(raw_des).strip()
    m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\.\d+$", s)
    return m.group(1) if m else s


def parse_jlceda_netlist(netlist_raw: str) -> dict[str, dict[str, str]]:
    """Parse `SCH_Netlist.getNetlist('JLCEDA')` JSON into `{base_designator: {pin_number: net_name}}`.

    Handles both list and dict shapes of `components` in JLCEDA Pro netlist JSON.
    """
    if not netlist_raw or not netlist_raw.strip():
        return {}
    data = json.loads(netlist_raw)
    comps = data.get("components")
    parsed: dict[str, dict[str, str]] = {}

    def _consume_component(comp_obj: dict[str, Any], fallback_key: str = "") -> None:
        props = comp_obj.get("props") or comp_obj.get("properties") or {}
        raw_des = (
            comp_obj.get("designator")
            or props.get("Designator")
            or props.get("designator")
            or comp_obj.get("name")
            or fallback_key
        )
        if not raw_des:
            return
        base = _canonical_base_designator(str(raw_des))
        bucket = parsed.setdefault(base, {})
        pin_info_map = comp_obj.get("pinInfoMap")
        if isinstance(pin_info_map, dict):
            for pkey, pval in pin_info_map.items():
                if isinstance(pval, dict):
                    pnum = str(pval.get("number") or pval.get("pinNumber") or pkey)
                    net_str = str(pval.get("net") or pval.get("netName") or "").strip()
                else:
                    pnum = str(pkey)
                    net_str = "" if pval is None else str(pval).strip()
                if net_str:
                    bucket[pnum] = net_str
                else:
                    bucket.setdefault(pnum, "")
            return
        pins = comp_obj.get("pins") or {}
        if isinstance(pins, dict):
            for pnum, net in pins.items():
                if isinstance(net, dict):
                    net_str = str(net.get("net") or net.get("netName") or "").strip()
                else:
                    net_str = "" if net is None else str(net).strip()
                if net_str:
                    bucket[str(pnum)] = net_str
                else:
                    bucket.setdefault(str(pnum), "")
        elif isinstance(pins, list):
            for p in pins:
                if not isinstance(p, dict):
                    continue
                pnum = str(p.get("number") or p.get("pinNumber") or p.get("pin") or "")
                net_str = str(p.get("net") or p.get("netName") or "").strip()
                if pnum:
                    if net_str:
                        bucket[pnum] = net_str
                    else:
                        bucket.setdefault(pnum, "")

    if isinstance(comps, dict):
        for k, v in comps.items():
            if isinstance(v, dict):
                _consume_component(v, fallback_key=str(k))
    elif isinstance(comps, list):
        for v in comps:
            if isinstance(v, dict):
                _consume_component(v)

    return parsed


def parse_jlceda_netlist_full(netlist_raw: str) -> dict[str, Any]:
    """Parse `SCH_Netlist.getNetlist('JLCEDA')` JSON preserving both `{des: {pin: net}}` and component properties."""
    pin_to_net = parse_jlceda_netlist(netlist_raw)
    components: dict[str, dict[str, Any]] = {}
    if not netlist_raw or not netlist_raw.strip():
        return {"pin_to_net": pin_to_net, "components": components}

    data = json.loads(netlist_raw)
    comps = data.get("components")

    def _consume_meta(comp_obj: dict[str, Any], fallback_key: str = "") -> None:
        props = comp_obj.get("props") or comp_obj.get("properties") or {}
        raw_des = (
            comp_obj.get("designator")
            or props.get("Designator")
            or props.get("designator")
            or comp_obj.get("name")
            or fallback_key
        )
        if not raw_des:
            return
        raw_s = str(raw_des).strip()
        base = _canonical_base_designator(raw_s)
        entry = components.setdefault(
            base,
            {
                "designator": base,
                "raw_designators": [],
                "primitive_ids": [],
                "value": "",
                "lcsc_part_id": "",
                "device_name": "",
                "dielectric": "",
                "props": {},
            },
        )
        if raw_s not in entry["raw_designators"]:
            entry["raw_designators"].append(raw_s)
        if fallback_key and fallback_key not in entry["primitive_ids"]:
            entry["primitive_ids"].append(fallback_key)
        if isinstance(props, dict):
            for pk, pv in props.items():
                if pv not in (None, ""):
                    entry["props"][str(pk)] = str(pv)
            val = (
                props.get("Value")
                or props.get("Resistance")
                or props.get("Capacitance")
                or props.get("value")
                or ""
            )
            if val and not entry["value"]:
                entry["value"] = str(val).strip()
            lcsc = props.get("Supplier Part") or props.get("LCSC Part") or props.get("lcsc") or ""
            if lcsc and not entry["lcsc_part_id"]:
                entry["lcsc_part_id"] = str(lcsc).strip()
            dev = props.get("DeviceName") or props.get("Device") or props.get("Name") or comp_obj.get("name") or ""
            if dev and not entry["device_name"]:
                entry["device_name"] = str(dev).strip()
            tc = props.get("Temperature Coefficient") or props.get("Dielectric") or ""
            if tc and not entry["dielectric"]:
                entry["dielectric"] = str(tc).strip()

    if isinstance(comps, dict):
        for k, v in comps.items():
            if isinstance(v, dict):
                _consume_meta(v, fallback_key=str(k))
    elif isinstance(comps, list):
        for v in comps:
            if isinstance(v, dict):
                _consume_meta(v)

    return {"pin_to_net": pin_to_net, "components": components}


def compare_topology(
    expected: ExpectedTopology,
    actual_netlist: dict[str, dict[str, str]],
) -> dict[str, Any]:
    """Compare parsed JLCEDA netlist pin-by-pin against SPICE-derived ExpectedTopology.

    Checks:
      1. Every expected component exists in the exported netlist.
      2. Directional pins (op-amp U1 pins 1..8, headers J_PWR/J_IN/J_OUT pins 1..2) match
         exact canonical net names (catches missing VDD/VSS or swapped IN+/IN-).
      3. Symmetric 2-pin passives match exact unordered {net_a, net_b} pairs.
      4. No two distinct expected canonical nets were accidentally shorted together.
      5. No expected pin is floating (empty net name).
    """
    mismatches: list[dict[str, Any]] = []
    missing_components: list[str] = []
    node_checks: list[dict[str, Any]] = []
    canonical_to_actual_nets: dict[str, set[str]] = {}

    def _record_net_binding(expected_net: str, actual_net: str) -> None:
        if actual_net:
            canonical_to_actual_nets.setdefault(expected_net, set()).add(actual_net)

    # 1. Directional components (strict pin-to-net match)
    for des, exp_pins in expected.directional_pins.items():
        if des not in actual_netlist:
            missing_components.append(des)
            for pnum, exp_net in exp_pins.items():
                mismatches.append(
                    {
                        "kind": "MISSING_COMPONENT",
                        "designator": des,
                        "pin_number": pnum,
                        "expected_net": exp_net,
                        "actual_net": None,
                        "message": f"Component {des} missing from exported netlist",
                    }
                )
            continue
        act_pins = actual_netlist[des]
        for pnum, exp_net in exp_pins.items():
            act_net = act_pins.get(pnum, "")
            ok = act_net.upper() == exp_net.upper()
            _record_net_binding(exp_net, act_net.upper())
            node_checks.append(
                {
                    "designator": des,
                    "pin_number": pnum,
                    "mode": "directional",
                    "expected_net": exp_net,
                    "actual_net": act_net,
                    "pass": ok,
                }
            )
            if not ok:
                mismatches.append(
                    {
                        "kind": "FLOATING_PIN" if not act_net else "PIN_NET_MISMATCH",
                        "designator": des,
                        "pin_number": pnum,
                        "expected_net": exp_net,
                        "actual_net": act_net,
                        "message": f"{des}.{pnum}: expected net '{exp_net}', got '{act_net or '<FLOATING>'}'",
                    }
                )

    # 2. Symmetric 2-pin passives (unordered net pair match)
    for des, (exp_a, exp_b) in expected.symmetric_passives.items():
        if des not in actual_netlist:
            missing_components.append(des)
            mismatches.append(
                {
                    "kind": "MISSING_COMPONENT",
                    "designator": des,
                    "pin_number": "1,2",
                    "expected_net": f"{exp_a}|{exp_b}",
                    "actual_net": None,
                    "message": f"Passive {des} missing from exported netlist",
                }
            )
            continue
        act_pins = actual_netlist[des]
        n1 = act_pins.get("1", "").upper()
        n2 = act_pins.get("2", "").upper()
        exp_sorted = sorted([exp_a.upper(), exp_b.upper()])
        act_sorted = sorted([n1, n2])
        ok = act_sorted == exp_sorted
        node_checks.append(
            {
                "designator": des,
                "pin_number": "1,2",
                "mode": "symmetric_2pin",
                "expected_net": f"{{{exp_a}, {exp_b}}}",
                "actual_net": f"{{{act_pins.get('1', '')}, {act_pins.get('2', '')}}}",
                "pass": ok,
            }
        )
        if not ok:
            # Identify which specific pin(s) failed for targeted auto-repair
            if not n1:
                mismatches.append(
                    {
                        "kind": "FLOATING_PIN",
                        "designator": des,
                        "pin_number": "1",
                        "expected_net": exp_a if n2 == exp_b.upper() else exp_b,
                        "actual_net": "",
                        "message": f"{des}.1 is floating (actual pair={act_sorted}, expected={exp_sorted})",
                    }
                )
            if not n2:
                mismatches.append(
                    {
                        "kind": "FLOATING_PIN",
                        "designator": des,
                        "pin_number": "2",
                        "expected_net": exp_b if n1 == exp_a.upper() else exp_a,
                        "actual_net": "",
                        "message": f"{des}.2 is floating (actual pair={act_sorted}, expected={exp_sorted})",
                    }
                )
            if n1 and n2:
                mismatches.append(
                    {
                        "kind": "PASSIVE_NET_MISMATCH",
                        "designator": des,
                        "pin_number": "1,2",
                        "expected_net": f"{{{exp_a}, {exp_b}}}",
                        "actual_net": f"{{{n1}, {n2}}}",
                        "message": f"{des} connected to {{{n1}, {n2}}}, expected {{{exp_a}, {exp_b}}}",
                    }
                )

    # 3. Cross-net short-circuit detection: verify distinct expected nets map to distinct actual nets
    actual_to_expected: dict[str, set[str]] = {}
    for exp_net, act_set in canonical_to_actual_nets.items():
        for an in act_set:
            actual_to_expected.setdefault(an, set()).add(exp_net)
    for act_net, exp_set in actual_to_expected.items():
        if len(exp_set) > 1:
            mismatches.append(
                {
                    "kind": "SHORT_CIRCUIT",
                    "designator": "*",
                    "pin_number": "*",
                    "expected_net": sorted(exp_set),
                    "actual_net": act_net,
                    "message": f"Distinct SPICE nets {sorted(exp_set)} shorted onto single net '{act_net}'",
                }
            )

    return {
        "match": len(mismatches) == 0 and len(missing_components) == 0,
        "mismatch_count": len(mismatches),
        "missing_components": missing_components,
        "mismatches": mismatches,
        "checked_entries": len(node_checks),
        "node_checks": node_checks,
    }


# ---------------------------------------------------------------------------
# JLCEDA Pro JavaScript Payloads (Executed via `--code-file`)
# ---------------------------------------------------------------------------

CREATE_PROJECT_JS = r"""
const { projectName } = __CLI__.args;
const sleep = (ms) => new Promise((r) => eda.sys_Timer.setTimeoutTimer('cp-' + Math.random(), ms, r));
const projectsPaths = await eda.sys_FileSystem.getProjectsPaths();
const projectUuid = await eda.dmt_Project.createProject(
  projectName,
  projectName,
  undefined,
  undefined,
  'Auto-generated two-stage AFE schematic by engine/eda_bridge.py',
  undefined,
  'eprj3'
);
if (!projectUuid) {
  throw new Error('DMT_Project.createProject returned undefined');
}
await sleep(1500);
return { projectUuid, projectsPaths };
"""

INIT_PAGE_JS = r"""
const { projectPath } = __CLI__.args;
const sleep = (ms) => new Promise((r) => eda.sys_Timer.setTimeoutTimer('ip-' + Math.random(), ms, r));

await eda.dmt_Project.waitForReady(projectPath, 25000).catch(() => false);
let curProj = null;
for (let i = 0; i < 30; i++) {
  curProj = await eda.dmt_Project.getCurrentProjectInfo().catch(() => null);
  if (curProj && curProj.uuid) break;
  await sleep(500);
}
if (!curProj || !curProj.uuid) {
  throw new Error(`No active project in session for ${projectPath}`);
}
const projectId = curProj.uuid;
await eda.dmt_Project.waitForReady(projectId, 25000).catch(() => false);

// Reuse existing Schematic paired with a Board (or any existing schematic with a page); wait briefly for project tree
let schInfo = null;
for (let i = 0; i < 12; i++) {
  const existing = await eda.dmt_Schematic.getAllSchematicsInfo().catch(() => []);
  if (Array.isArray(existing) && existing.length > 0) {
    schInfo = existing.find((s) => s && Array.isArray(s.page) && s.page.length > 0) || null;
    if (schInfo) break;
  }
  await sleep(500);
}
if (!schInfo) {
  const schematicUuid = await eda.dmt_Schematic.createSchematic();
  if (!schematicUuid) throw new Error('createSchematic returned undefined');
  for (let i = 0; i < 20; i++) {
    await eda.dmt_Project.waitForReady(projectId, 10000).catch(() => false);
    schInfo = await eda.dmt_Schematic.getSchematicInfo(schematicUuid).catch(() => null);
    if (schInfo && Array.isArray(schInfo.page) && schInfo.page.length > 0) break;
    await sleep(500);
  }
}
if (!schInfo || !schInfo.page || schInfo.page.length === 0) {
  throw new Error(`Schematic init failed: ${JSON.stringify(schInfo)}`);
}
const pageInfo = schInfo.page[0];
const tabId = await eda.dmt_EditorControl.openDocument(pageInfo.uuid);
if (!tabId || !(await eda.dmt_EditorControl.waitForDocumentReady(tabId, 25000))) {
  throw new Error('openDocument / waitForDocumentReady failed');
}

return {
  env: {
    editorVersion: eda.sys_Environment.getEditorCurrentVersion(),
    isClient: eda.sys_Environment.isClient(),
    isHalfOfflineMode: eda.sys_Environment.isHalfOfflineMode(),
  },
  schematicUuid: schInfo.uuid,
  identity: {
    projectId,
    schematicName: schInfo.name,
    pageName: pageInfo.name,
  },
};
"""

PLACE_BATCH_JS = r"""
const { identity, components } = __CLI__.args;
const sleep = (ms) => new Promise((r) => eda.sys_Timer.setTimeoutTimer('pb-' + Math.random(), ms, r));

const placed = {};
for (const c of components) {
  const opts = {
    ...identity,
    libraryUuid: c.library_uuid,
    name: c.device_name,
    x: c.x,
    y: c.y,
    designator: c.designator,
    rotation: c.rotation || 0,
    mirror: false,
  };
  if (c.sub_part_name) opts.subPartName = c.sub_part_name;
  if (c.properties && Object.keys(c.properties).length > 0) opts.properties = c.properties;

  let res = null;
  for (let attempt = 1; attempt <= 3; attempt++) {
    res = await eda.sch_SourcePrimitiveComponent.add(opts);
    if (res && res.ok) break;
    const code = res && res.error ? String(res.error.code || '') : '';
    if (attempt < 3 && (code === 'TIMEOUT' || code === 'DOCUMENT_NOT_READY' || code === 'INTERNAL_ERROR')) {
      await sleep(1200);
      continue;
    }
    break;
  }
  if (!res || !res.ok) {
    throw new Error(`add(${c.slot_key || c.designator} / ${c.device_name}) failed: ${JSON.stringify(res)}`);
  }
  placed[c.slot_key || c.designator] = {
    primitiveId: res.value.primitiveId,
    designator: res.value.designator,
    spec: c,
  };
}
return placed;
"""

ANNOTATE_AND_PINS_JS = r"""
const { identity, annotations, placed } = __CLI__.args;

for (const ann of (annotations || [])) {
  const tr = await eda.sch_SourcePrimitiveText.add({
    ...identity,
    text: ann.text,
    x: ann.x,
    y: ann.y,
  });
  if (!tr || !tr.ok) {
    throw new Error(`addText(${ann.text}) failed: ${JSON.stringify(tr)}`);
  }
}

const pAdd = await eda.sch_SourceDocument.waitForPersistReady({ projectId: identity.projectId, timeoutMs: 60000 });
if (!pAdd || !pAdd.ok) throw new Error(`waitForPersistReady after add failed: ${JSON.stringify(pAdd)}`);

const livePins = {};
for (const [des, info] of Object.entries(placed)) {
  const gRes = await eda.sch_SourcePin.getGeometry({ ...identity, primitiveId: info.primitiveId });
  if (!gRes || !gRes.ok) {
    throw new Error(`getGeometry(${des}) failed: ${JSON.stringify(gRes)}`);
  }
  const activeSet = new Set(info.spec.active_pin_numbers || []);
  const pinMap = {};
  for (const p of (gRes.value || [])) {
    const pnum = String(p.pinNumber);
    if (activeSet.size > 0 && !activeSet.has(pnum)) continue;
    pinMap[pnum] = {
      pinId: p.pinId,
      pinNumber: pnum,
      pinName: String(p.pinName),
      x: Math.round(Number(p.x) * 1000) / 1000,
      y: Math.round(Number(p.y) * 1000) / 1000,
      side: p.side,
    };
  }
  livePins[des] = pinMap;
}
return { livePins, persistAfterAdd: pAdd };
"""

WIRE_SCHEMATIC_JS = r"""
const { identity, layout, livePins } = __CLI__.args;
const sleep = (ms) => new Promise((r) => eda.sys_Timer.setTimeoutTimer('ws-' + Math.random(), ms, r));

// Helpers for passive pin orientation (auto-detect top/bottom or left/right from live coords!)
function topBotPins(des) {
  const arr = Object.values(livePins[des]);
  arr.sort((a, b) => b.y - a.y);
  return { top: arr[0], bot: arr[arr.length - 1] };
}
function leftRightPins(des) {
  const arr = Object.values(livePins[des]);
  arr.sort((a, b) => a.x - b.x);
  return { left: arr[0], right: arr[arr.length - 1] };
}

const wireLogs = [];
async function addWire(pts, net) {
  // Collapse consecutive duplicate vertices and assert pure orthogonal segments
  const clean = [];
  for (const pt of pts) {
    const p = [Math.round(pt[0] * 1000) / 1000, Math.round(pt[1] * 1000) / 1000];
    if (clean.length === 0 || clean[clean.length - 1][0] !== p[0] || clean[clean.length - 1][1] !== p[1]) {
      clean.push(p);
    }
  }
  if (clean.length < 2) return null;
  const r = await eda.sch_SourcePrimitiveWire.add({ ...identity, line: clean, net });
  if (!r || !r.ok) {
    throw new Error(`wire.add(net=${net}, line=${JSON.stringify(clean)}) failed: ${JSON.stringify(r)}`);
  }
  wireLogs.push({ net, line: clean, id: r.value.primitiveId });
  return r.value.primitiveId;
}

async function addNetLabel(net, x, y) {
  const r = await eda.sch_SourcePrimitiveAttribute.addNetLabel({
    ...identity,
    net,
    x: Math.round(x * 1000) / 1000,
    y: Math.round(y * 1000) / 1000,
  });
  if (!r || !r.ok) {
    throw new Error(`addNetLabel(${net} @ ${x},${y}) failed: ${JSON.stringify(r)}`);
  }
  return r.value.primitiveId;
}

let preferredGndType = 'Ground'; // Auto-switches to 'AnalogGround' or 'NETLABEL' if LCSC cloud returns 500 once

async function addNetFlagWithRetry(flagType, net, x, y) {
  const effectiveType = flagType === 'Ground' ? preferredGndType : flagType;
  if (effectiveType === 'NETLABEL') {
    return await addNetLabel(net, x, y);
  }
  const maxAttempts = effectiveType === 'Ground' ? 2 : 3;
  let r = null;
  for (let attempt = 1; attempt <= maxAttempts; attempt++) {
    r = await eda.sch_SourcePrimitiveComponent.addNetFlag({
      ...identity,
      type: effectiveType,
      net,
      x: Math.round(x * 1000) / 1000,
      y: Math.round(y * 1000) / 1000,
      rotation: 0,
    });
    if (r && r.ok) return r.value.primitiveId;
    const code = r && r.error ? String(r.error.code || '') : '';
    if (attempt < maxAttempts && (code === 'INTERNAL_ERROR' || code === 'TIMEOUT' || code === 'DOCUMENT_NOT_READY')) {
      await sleep(1000);
      continue;
    }
    break;
  }
  // Cache fallback so subsequent GND pins don't re-hit a 500ing cloud endpoint
  if (flagType === 'Ground' && effectiveType === 'Ground') {
    const alt = await eda.sch_SourcePrimitiveComponent.addNetFlag({
      ...identity,
      type: 'AnalogGround',
      net,
      x: Math.round(x * 1000) / 1000,
      y: Math.round(y * 1000) / 1000,
      rotation: 0,
    });
    if (alt && alt.ok) {
      preferredGndType = 'AnalogGround';
      return alt.value.primitiveId;
    }
    preferredGndType = 'NETLABEL';
  }
  return await addNetLabel(net, x, y);
}

async function addPowerFlag(x, y, net = 'VCC') {
  return await addNetFlagWithRetry('Power', net, x, y);
}

async function addGndFlag(x, y, net = 'GND') {
  return await addNetFlagWithRetry('Ground', net, x, y);
}

// Helper: attach orthogonal stub + Power/Ground/NetLabel away from component pin
async function tiePinToVcc(pin, dx = 0, dy = 20) {
  const ex = pin.x + dx;
  const ey = pin.y + dy;
  if (dx !== 0 && dy !== 0) {
    await addWire([[pin.x, pin.y], [ex, pin.y], [ex, ey]], 'VCC');
  } else {
    await addWire([[pin.x, pin.y], [ex, ey]], 'VCC');
  }
  await addPowerFlag(ex, ey, 'VCC');
}

async function tiePinToGnd(pin, dx = 0, dy = -20) {
  const ex = pin.x + dx;
  const ey = pin.y + dy;
  if (dx !== 0 && dy !== 0) {
    await addWire([[pin.x, pin.y], [ex, pin.y], [ex, ey]], 'GND');
  } else {
    await addWire([[pin.x, pin.y], [ex, ey]], 'GND');
  }
  await addGndFlag(ex, ey, 'GND');
}

// 5. Wire all 5 zones with clean zero-crossing orthogonal Manhattan geometry
// --- ZONE 1: J_PWR, C_DEC, J_IN (rot=0 headers: Pin 1 top, Pin 2 bottom, pins face left -> zero crossings) ---
{
  const jp1 = livePins['J_PWR']['1']; // VCC (top-left)
  const jp2 = livePins['J_PWR']['2']; // GND (bot-left)
  await tiePinToVcc(jp1, -20, 20);
  await tiePinToGnd(jp2, -20, -20);

  const cdec = topBotPins('C_DEC');
  await tiePinToVcc(cdec.top, 0, 20);
  await tiePinToGnd(cdec.bot, 0, -20);

  const jin1 = livePins['J_IN']['1']; // VIN (top-left)
  const jin2 = livePins['J_IN']['2']; // GND (bot-left)
  await addWire([[jin1.x, jin1.y], [jin1.x - 35, jin1.y]], 'VIN');
  await addNetLabel('VIN', jin1.x - 25, jin1.y);
  await tiePinToGnd(jin2, -20, -20);
}

// --- ZONE 2: Virtual Ground Bias (R_BIAS1, R_BIAS2, C_BIAS) ---
{
  const rb1 = topBotPins('R_BIAS1');
  const rb2 = topBotPins('R_BIAS2');
  const cb = topBotPins('C_BIAS');
  const vbiasY = 500;

  await tiePinToVcc(rb1.top, 0, 20);
  await tiePinToGnd(rb2.bot, 0, -20);
  await tiePinToGnd(cb.bot, 0, -20);

  // Split vertical wire at exact T-junction (rb1.bot.x, vbiasY)
  await addWire([[rb1.bot.x, rb1.bot.y], [rb1.bot.x, vbiasY]], 'VBIAS');
  await addWire([[rb1.bot.x, vbiasY], [rb2.top.x, rb2.top.y]], 'VBIAS');
  await addWire([[rb1.bot.x, vbiasY], [cb.top.x, vbiasY], [cb.top.x, cb.top.y]], 'VBIAS');
  await addNetLabel('VBIAS', (rb1.bot.x + cb.top.x) / 2, vbiasY);
}

// --- ZONE 3: Stage 1 Non-Inverting Amplifier ---
{
  const cin = leftRightPins('C_IN');
  const rinb = topBotPins('R_IN_BIAS');
  const rf = leftRightPins('R_F');
  const u1a = livePins['U1.1'];
  const pOut1 = u1a['1'];
  const pInn1 = u1a['2'];
  const pInp1 = u1a['3'];
  const pGnd1 = u1a['4'];
  const pVcc1 = u1a['8'];

  // VIN input stub on C_IN left
  await addWire([[cin.left.x - 30, cin.left.y], [cin.left.x, cin.left.y]], 'VIN');
  await addNetLabel('VIN', cin.left.x - 20, cin.left.y);

  // S1_INP trunk: C_IN.right -> T-junction (rinb.top.x, pInp1.y) -> U1.1 Pin 3 (IN+)
  const jxS1Inp = rinb.top.x;
  const jyS1Inp = pInp1.y;
  await addWire([[cin.right.x, cin.right.y], [jxS1Inp, jyS1Inp]], 'S1_INP');
  await addWire([[jxS1Inp, jyS1Inp], [pInp1.x, pInp1.y]], 'S1_INP');
  await addWire([[jxS1Inp, jyS1Inp], [rinb.top.x, rinb.top.y]], 'S1_INP');
  await addNetLabel('S1_INP', jxS1Inp + 20, jyS1Inp);

  // R_IN_BIAS bottom -> VBIAS label
  await addWire([[rinb.bot.x, rinb.bot.y], [rinb.bot.x, rinb.bot.y - 25]], 'VBIAS');
  await addNetLabel('VBIAS', rinb.bot.x, rinb.bot.y - 20);

  // U1.1 power rails (Pin 8 = VCC, Pin 4 = GND)
  await tiePinToVcc(pVcc1, 0, 20);
  await tiePinToGnd(pGnd1, 0, -20);

  // S1_INN & feedback network (R_F, optional R_G + C_G)
  const jxS1Inn = 560;
  const jyFb = rf.left.y; // 570
  await addWire([[pInn1.x, pInn1.y], [jxS1Inn, pInn1.y], [jxS1Inn, jyFb]], 'S1_INN');
  await addWire([[jxS1Inn, jyFb], [rf.left.x, rf.left.y]], 'S1_INN');
  await addNetLabel('S1_INN', jxS1Inn + 15, jyFb);

  if (layout.has_stage1_rg_cg) {
    const rg = leftRightPins('R_G');
    const cg = topBotPins('C_G');
    // Connect R_G.right to S1_INN junction (jxS1Inn, jyFb)
    await addWire([[rg.right.x, rg.right.y], [jxS1Inn, jyFb]], 'S1_INN');
    // Connect R_G.left to C_G.top (S1_CG)
    await addWire([[rg.left.x, rg.left.y], [cg.top.x, rg.left.y], [cg.top.x, cg.top.y]], 'S1_CG');
    await addNetLabel('S1_CG', cg.top.x + 10, rg.left.y);
    // Connect C_G.bot to GND
    await tiePinToGnd(cg.bot, 0, -20);
  }

  // S1_OUT trunk: U1.1 Pin 1 -> junction (690, pOut1.y) -> R_F.right AND Stage-2 R_SK1.left
  const rsk1 = leftRightPins('R_SK1');
  const jxS1Out = 690;
  const jyS1Out = pOut1.y; // 450
  await addWire([[pOut1.x, pOut1.y], [jxS1Out, jyS1Out]], 'S1_OUT');
  await addWire([[jxS1Out, jyS1Out], [jxS1Out, rf.right.y], [rf.right.x, rf.right.y]], 'S1_OUT');
  await addWire([[jxS1Out, jyS1Out], [rsk1.left.x, rsk1.left.y]], 'S1_OUT');
  await addNetLabel('S1_OUT', jxS1Out + 15, jyS1Out);
}

// --- ZONE 4: Stage 2 Sallen-Key 2nd-Order Butterworth LPF ---
{
  const rsk1 = leftRightPins('R_SK1');
  const rsk2 = leftRightPins('R_SK2');
  const csk1 = leftRightPins('C_SK1');
  const csk2 = topBotPins('C_SK2');
  const u1b = livePins['U1.2'];
  const pInp2 = u1b['5'];
  const pInn2 = u1b['6'];
  const pOut2 = u1b['7'];

  // SK_MID junction at (790, 450): connects R_SK1.right, R_SK2.left, and C_SK1.left
  const jxSkMid = 790;
  const jySkMid = rsk1.right.y; // 450
  await addWire([[rsk1.right.x, rsk1.right.y], [jxSkMid, jySkMid]], 'SK_MID');
  await addWire([[jxSkMid, jySkMid], [rsk2.left.x, rsk2.left.y]], 'SK_MID');
  await addWire([[jxSkMid, jySkMid], [jxSkMid, csk1.left.y], [csk1.left.x, csk1.left.y]], 'SK_MID');
  await addNetLabel('SK_MID', jxSkMid + 15, csk1.left.y);

  // S2_INP junction at (csk2.top.x, pInp2.y): connects R_SK2.right, C_SK2.top, U1.2 Pin 5 (IN+)
  const jxS2Inp = csk2.top.x; // 870
  const jyS2Inp = pInp2.y;    // 450
  await addWire([[rsk2.right.x, rsk2.right.y], [jxS2Inp, jyS2Inp]], 'S2_INP');
  await addWire([[jxS2Inp, jyS2Inp], [pInp2.x, pInp2.y]], 'S2_INP');
  await addWire([[jxS2Inp, jyS2Inp], [csk2.top.x, csk2.top.y]], 'S2_INP');
  await addNetLabel('S2_INP', jxS2Inp, jyS2Inp - 20);
  await tiePinToGnd(csk2.bot, 0, -20);

  // VOUT trunk & unity-gain feedback + C_SK1 feedback
  const rload = topBotPins('R_LOAD');
  const jout1 = livePins['J_OUT']['1'];
  const jout2 = livePins['J_OUT']['2'];

  const jxVout = 990;
  const jyVout = pOut2.y; // 460
  const jyUnity = 520;

  // U1.2 Pin 7 (OUT) -> (990, 460)
  await addWire([[pOut2.x, pOut2.y], [jxVout, jyVout]], 'VOUT');
  // Vertical VOUT feedback column split at (990, 520) for exact T-junction with Pin 6 unity-gain loop
  await addWire([[jxVout, jyVout], [jxVout, jyUnity]], 'VOUT');
  await addWire([[jxVout, jyUnity], [jxVout, csk1.right.y], [csk1.right.x, csk1.right.y]], 'VOUT');
  // U1.2 Pin 6 (IN-) -> (875, 470) -> (875, 520) -> (990, 520)
  await addWire([[pInn2.x, pInn2.y], [pInn2.x - 15, pInn2.y], [pInn2.x - 15, jyUnity], [jxVout, jyUnity]], 'VOUT');

  // --- ZONE 5: R_LOAD & J_OUT ---
  const jxLoad = rload.top.x; // 1030
  await addWire([[jxVout, jyVout], [jxLoad, jyVout]], 'VOUT');
  await addWire([[jxLoad, jyVout], [rload.top.x, rload.top.y]], 'VOUT');
  await addWire([[jxLoad, jyVout], [jout1.x, jout1.y]], 'VOUT');
  await addNetLabel('VOUT', jxLoad + 15, jyVout);

  await tiePinToGnd(rload.bot, 0, -20);
  await tiePinToGnd(jout2, -15, -30);
}

const pWire = await eda.sch_SourceDocument.waitForPersistReady({ projectId: identity.projectId, timeoutMs: 60000 });
if (!pWire || !pWire.ok) throw new Error(`waitForPersistReady after wire failed: ${JSON.stringify(pWire)}`);

return {
  wireCount: wireLogs.length,
  preferredGndType,
  persistAfterWire: pWire,
};
"""

CHECK_ERC_NETLIST_JS = r"""
const { identity } = __CLI__.args;
const pRes = await eda.sch_SourceDocument.waitForPersistReady({ projectId: identity.projectId, timeoutMs: 60000 });
const consistent = await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 60000 });
const drcViolations = await eda.sch_Drc.check(true, false, true);
const drcBool = await eda.sch_Drc.check(true, false, false);
const netlistRaw = await eda.sch_Netlist.getNetlist('JLCEDA');
return {
  persist: pRes,
  consistent,
  drc: { boolPassed: drcBool, violations: drcViolations },
  netlistRaw,
};
"""

REPAIR_ACTIONS_JS = r"""
const { identity, repairs, livePins, placed } = __CLI__.args;
const applied = [];

for (const rep of repairs) {
  if (rep.action === 'ATTACH_NET') {
    // Look up pin in livePins (handle base U1 -> U1.1/U1.2)
    let pin = null;
    if (livePins[rep.designator] && livePins[rep.designator][rep.pin_number]) {
      pin = livePins[rep.designator][rep.pin_number];
    } else {
      for (const [k, pmap] of Object.entries(livePins)) {
        if (k.startsWith(rep.designator + '.') && pmap[rep.pin_number]) {
          pin = pmap[rep.pin_number];
          break;
        }
      }
    }
    if (!pin) continue;

    // Derive short stub outward along pin.side
    let dx = 0, dy = 0;
    if (pin.side === 'left') dx = -20;
    else if (pin.side === 'right') dx = 20;
    else if (pin.side === 'top') dy = 20;
    else if (pin.side === 'bottom') dy = -20;
    else dx = 20;

    const ex = pin.x + dx;
    const ey = pin.y + dy;
    const wr = await eda.sch_SourcePrimitiveWire.add({
      ...identity,
      line: [[pin.x, pin.y], [ex, ey]],
      net: rep.expected_net,
    });
    if (rep.expected_net === 'VCC') {
      await eda.sch_SourcePrimitiveComponent.addNetFlag({ ...identity, type: 'Power', net: 'VCC', x: ex, y: ey, rotation: 0 });
    } else if (rep.expected_net === 'GND') {
      await eda.sch_SourcePrimitiveComponent.addNetFlag({ ...identity, type: 'Ground', net: 'GND', x: ex, y: ey, rotation: 0 });
    } else {
      await eda.sch_SourcePrimitiveAttribute.addNetLabel({ ...identity, net: rep.expected_net, x: ex, y: ey });
    }
    applied.push({ ...rep, wireOk: Boolean(wr && wr.ok) });
  } else if (rep.action === 'CLEAR_MISMATCHED_SKU') {
    const entry = placed[rep.designator];
    if (!entry) continue;
    const uRes = await eda.sch_SourcePrimitiveComponent.update({
      ...identity,
      primitiveId: entry.primitiveId,
      properties: {
        ...(entry.spec.properties || {}),
        'Supplier Part': '',
        'Manufacturer Part': '',
        'LCSC Part Name': '',
      },
    });
    applied.push({ ...rep, updateOk: Boolean(uRes && uRes.ok) });
  }
}

const pRes = await eda.sch_SourceDocument.waitForPersistReady({ projectId: identity.projectId, timeoutMs: 60000 });
return { applied, persist: pRes };
"""

EXPORT_PNG_JS = r"""
const { width } = __CLI__.args;
const file = await eda.sch_ManufactureData.getPngFile('afe_schematic', { width: width || 2400 });
if (!file) {
  throw new Error('SCH_ManufactureData.getPngFile returned undefined');
}
const b64 = await new Promise((resolve, reject) => {
  const reader = new FileReader();
  reader.onload = () => {
    const s = String(reader.result || '');
    resolve(s.includes(',') ? s.split(',')[1] : s);
  };
  reader.onerror = () => reject(new Error('FileReader failed on exported PNG'));
  reader.readAsDataURL(file);
});
return {
  fileName: file.name || 'afe_schematic.png',
  size: file.size || 0,
  type: file.type || 'image/png',
  base64: b64,
};
"""


# ---------------------------------------------------------------------------
# Stage-4 PCB Structured Layout Planner & Geometry Gate (50mm x 40mm default)
# ---------------------------------------------------------------------------


def plan_pcb_layout(
    params: dict[str, Any],
    *,
    board_w_mm: float = DEFAULT_BOARD_W_MM,
    board_h_mm: float = DEFAULT_BOARD_H_MM,
    enable_test_points: bool = False,
    topology: str = "standard_afe",
) -> dict[str, Any]:
    """Compute structured left->center->right PCB placement inside board_w_mm x board_h_mm.

    Supports `standard_afe` (default), `ina_afe`, `tia_afe`, and `notch_50hz`.
    """
    topo = str(topology or params.get("topology") or "standard_afe").strip().lower()
    if topo not in SUPPORTED_TOPOLOGIES:
        raise ValueError(f"Unsupported topology {topo!r}; expected one of {SUPPORTED_TOPOLOGIES}")

    if topo != "standard_afe":
        comps = params.get("components") or {}
        if topo == "ina_afe":
            raw_specs = [
                ("J_PWR", "left_power", 5.0, 31.0, 0),
                ("J_DIFF_IN", "left_input", 5.0, 13.0, 0),
                ("C_REF", "left_bias", 13.0, 24.0, 0),
                ("U1", "center_core", 24.0, 21.0, 0),
                ("C_DEC", "center_decoupling", 24.0, 28.0, 0),
                ("R_LOAD", "right_output", 41.0, 20.0, 90),
                ("J_OUT", "right_output", 45.5, 20.0, 0),
            ]
            if str(comps.get("reference_mode") or "REF3025") == "REF3025":
                raw_specs.append(("U_REF", "left_bias", 13.0, 31.0, 0))
            else:
                raw_specs.extend([("R_BIAS1", "left_bias", 13.0, 34.0, 0), ("R_BIAS2", "left_bias", 13.0, 29.0, 0)])
            if comps.get("rg_ohm") is not None:
                raw_specs.append(("R_G", "center_stage1", 16.0, 13.0, 0))
            if comps.get("post_lpf"):
                raw_specs.extend(
                    [
                        ("R_LPF", "center_stage2", 32.0, 21.0, 0),
                        ("C_LPF", "center_stage2", 32.0, 28.0, 0),
                        ("U2", "center_stage2", 35.0, 12.0, 0),
                    ]
                )
            if enable_test_points:
                raw_specs.extend(
                    [
                        ("TP_GND", "test_points", 12.0, 5.0, 0),
                        ("TP_VBIAS", "test_points", 21.0, 35.0, 0),
                        ("TP_S1", "test_points", 30.0, 35.0, 0),
                        ("TP_VOUT", "test_points", 45.5, 30.0, 0),
                    ]
                )
        elif topo == "tia_afe":
            raw_specs = [
                ("J_PWR", "left_power", 5.0, 31.0, 0),
                ("J_PD", "left_input", 5.0, 13.0, 0),
                ("R_BIAS1", "left_bias", 13.0, 31.0, 0),
                ("R_BIAS2", "left_bias", 13.0, 24.0, 0),
                ("C_BIAS", "left_bias", 13.0, 17.0, 0),
                ("U1", "center_core", 26.0, 21.0, 0),
                ("C_DEC", "center_decoupling", 26.0, 28.0, 0),
                ("R_F", "center_stage1", 26.0, 13.0, 0),
                ("C_F", "center_stage1", 20.0, 13.0, 0),
                ("R_LOAD", "right_output", 38.0, 21.0, 90),
                ("J_OUT", "right_output", 45.5, 21.0, 0),
            ]
            if enable_test_points:
                raw_specs.extend(
                    [
                        ("TP_GND", "test_points", 13.0, 5.0, 0),
                        ("TP_VBIAS", "test_points", 20.0, 35.0, 0),
                        ("TP_S1", "test_points", 32.0, 35.0, 0),
                        ("TP_VOUT", "test_points", 45.5, 31.0, 0),
                    ]
                )
        elif topo == "current_sense_afe":
            comps_c = params.get("components") or {}
            raw_specs = [
                ("J_PWR", "left_power", 5.0, 32.0, 0),
                ("J_IN", "left_input", 5.0, 14.0, 0),
                ("R_SHUNT", "left_input", 13.0, 14.0, 0),
                ("R_BIAS1", "left_bias", 13.0, 32.0, 0),
                ("R_BIAS2", "left_bias", 13.0, 26.0, 0),
                ("C_BIAS", "left_bias", 13.0, 20.0, 0),
                ("U1", "center_core", 24.0, 21.0, 0),
                ("C_DEC", "center_decoupling", 24.0, 28.0, 0),
                ("R_LOAD", "right_output", 38.0, 21.0, 90),
                ("J_OUT", "right_output", 45.5, 21.0, 0),
            ]
            if comps_c.get("esd_part"):
                raw_specs.append(("D_ESD", "right_protection", 32.0, 21.0, 0))
            if enable_test_points:
                raw_specs.extend(
                    [
                        ("TP_GND", "test_points", 13.0, 6.0, 0),
                        ("TP_VBIAS", "test_points", 24.0, 35.0, 0),
                        ("TP_S1", "test_points", 24.0, 9.0, 0),
                        ("TP_VOUT", "test_points", 45.5, 31.0, 0),
                    ]
                )
        else:  # notch_50hz
            raw_specs = [
                ("J_PWR", "left_power", 5.0, 32.0, 0),
                ("J_IN", "left_input", 5.0, 14.0, 0),
                ("R_BIAS1", "left_bias", 11.0, 32.0, 0),
                ("R_BIAS2", "left_bias", 11.0, 26.0, 0),
                ("C_BIAS", "left_bias", 11.0, 20.0, 0),
                ("R_T1", "center_stage1", 18.0, 26.0, 0),
                ("R_T2", "center_stage1", 18.0, 20.0, 0),
                ("C_T1", "center_stage1", 18.0, 14.0, 0),
                ("C_T2", "center_stage1", 18.0, 8.0, 0),
                ("C_T3A", "center_stage1", 24.0, 32.0, 0),
                ("C_T3B", "center_stage1", 24.0, 26.0, 0),
                ("R_T3A", "center_stage1", 24.0, 14.0, 0),
                ("R_T3B", "center_stage1", 24.0, 8.0, 0),
                ("U1", "center_core", 33.0, 21.0, 0),
                ("C_DEC", "center_decoupling", 33.0, 28.0, 0),
                ("R_Q1", "center_stage2", 33.0, 13.0, 0),
                ("R_Q2", "center_stage2", 33.0, 7.0, 0),
                ("R_LOAD", "right_output", 41.0, 21.0, 90),
                ("J_OUT", "right_output", 45.5, 21.0, 0),
            ]
            if enable_test_points:
                raw_specs.extend(
                    [
                        ("TP_GND", "test_points", 11.0, 6.0, 0),
                        ("TP_VBIAS", "test_points", 18.0, 35.0, 0),
                        ("TP_S1", "test_points", 33.0, 35.0, 0),
                        ("TP_VOUT", "test_points", 45.5, 31.0, 0),
                    ]
                )

        sx = board_w_mm / 50.0
        sy = board_h_mm / 40.0
        components_m = [
            {
                "designator": des,
                "zone": zone,
                "layer": 1,
                "x_mm": round(xmm * sx, 3),
                "y_mm": round(ymm * sy, 3),
                "x_mil": mm_to_mil(round(xmm * sx, 3)),
                "y_mil": mm_to_mil(round(ymm * sy, 3)),
                "rotation": rot,
            }
            for des, zone, xmm, ymm, rot in raw_specs
        ]
        return {
            "topology": topo,
            "board_w_mm": board_w_mm,
            "board_h_mm": board_h_mm,
            "board_w_mil": mm_to_mil(board_w_mm),
            "board_h_mil": mm_to_mil(board_h_mm),
            "pour_inset_mm": 0.4,
            "pour_inset_mil": mm_to_mil(0.4),
            "components": components_m,
        }

    s1 = params["stages"]["stage1_noninv_amp"]
    has_rg_cg = s1.get("rg_ohm") is not None and s1.get("c_g_f") is not None

    # Coordinates in mm relative to board bottom-left origin (0, 0)
    raw_specs: list[tuple[str, str, float, float, int]] = [
        # Left Input & Bias Zone
        ("J_PWR", "left_power", 5.0, 31.0, 0),
        ("J_IN", "left_input", 5.0, 12.0, 0),
        ("R_BIAS1", "left_bias", 12.5, 32.0, 0),
        ("R_BIAS2", "left_bias", 12.5, 26.0, 0),
        ("C_BIAS", "left_bias", 12.5, 20.0, 0),
        ("C_IN", "left_input", 12.5, 12.0, 0),
        ("R_IN_BIAS", "left_input", 18.0, 16.0, 90),
        # Center Analog Core (U1 + tight C_DEC decoupling + Stage 1/2 networks)
        ("U1", "center_core", 27.0, 21.0, 0),
        ("C_DEC", "center_decoupling", 27.0, 28.0, 0),
        ("R_F", "center_stage1", 27.0, 13.5, 0),
        ("R_SK1", "center_stage2", 34.5, 16.0, 0),
        ("R_SK2", "center_stage2", 34.5, 22.0, 0),
        ("C_SK1", "center_stage2", 34.5, 28.0, 0),
        ("C_SK2", "center_stage2", 34.5, 34.0, 0),
        # Right Output Zone
        ("R_LOAD", "right_output", 41.0, 20.0, 90),
        ("J_OUT", "right_output", 45.5, 20.0, 0),
    ]
    if has_rg_cg:
        raw_specs.extend(
            [
                ("R_G", "center_stage1", 20.5, 9.0, 0),
                ("C_G", "center_stage1", 27.0, 8.0, 0),
            ]
        )
    if enable_test_points:
        # Perimeter probe-friendly SMD test points (>=4.5mm board edge, >=6.5mm spacing)
        raw_specs.extend(
            [
                ("TP_GND", "test_points", 12.5, 4.5, 0),
                ("TP_VBIAS", "test_points", 20.5, 35.5, 0),
                ("TP_S1", "test_points", 27.0, 35.5, 0),
                ("TP_VOUT", "test_points", 45.5, 30.0, 0),
            ]
        )

    sx = board_w_mm / 50.0
    sy = board_h_mm / 40.0
    components = []
    for des, zone, xmm, ymm, rot in raw_specs:
        xm = round(xmm * sx, 3)
        ym = round(ymm * sy, 3)
        components.append(
            {
                "designator": des,
                "zone": zone,
                "layer": 1,  # EPCB_LayerId.TOP
                "x_mm": xm,
                "y_mm": ym,
                "x_mil": mm_to_mil(xm),
                "y_mil": mm_to_mil(ym),
                "rotation": rot,
            }
        )

    return {
        "board_w_mm": board_w_mm,
        "board_h_mm": board_h_mm,
        "board_w_mil": mm_to_mil(board_w_mm),
        "board_h_mil": mm_to_mil(board_h_mm),
        "pour_inset_mm": 0.4,
        "pour_inset_mil": mm_to_mil(0.4),
        "components": components,
    }


def validate_pcb_layout_geometry(pcb_layout: dict[str, Any]) -> list[str]:
    """Static pre-flight check: verify all PCB parts stay inside edge margin, don't collide, and C_DEC hugs U1."""
    errors: list[str] = []
    w = float(pcb_layout["board_w_mm"])
    h = float(pcb_layout["board_h_mm"])
    margin = 3.5
    comps = pcb_layout["components"]
    by_des = {c["designator"]: c for c in comps}

    for c in comps:
        x, y = float(c["x_mm"]), float(c["y_mm"])
        if not (margin <= x <= w - margin and margin <= y <= h - margin):
            errors.append(
                f"PCB component {c['designator']} at ({x}, {y})mm violates {margin}mm margin on {w}x{h}mm board"
            )

    for i in range(len(comps)):
        for j in range(i + 1, len(comps)):
            a, b = comps[i], comps[j]
            dist = ((float(a["x_mm"]) - float(b["x_mm"])) ** 2 + (float(a["y_mm"]) - float(b["y_mm"])) ** 2) ** 0.5
            min_clear = 5.5 if ("U1" in (a["designator"], b["designator"])) else 4.2
            if dist < min_clear:
                errors.append(
                    f"PCB overlap risk: {a['designator']} & {b['designator']} distance={dist:.2f}mm < {min_clear}mm"
                )

    if "U1" in by_des and "C_DEC" in by_des:
        u1, cdec = by_des["U1"], by_des["C_DEC"]
        d_dec = ((float(u1["x_mm"]) - float(cdec["x_mm"])) ** 2 + (float(u1["y_mm"]) - float(cdec["y_mm"])) ** 2) ** 0.5
        if d_dec > 9.0:
            errors.append(f"C_DEC too far from U1 power pins: {d_dec:.2f}mm > 9.0mm")

    return errors


def verify_topology_board_offline(
    params: dict[str, Any],
    parts_cfg: Optional[dict[str, Any]] = None,
    *,
    topology: str = "standard_afe",
    enable_test_points: bool = True,
    with_pcb: bool = True,
    board_w_mm: float = DEFAULT_BOARD_W_MM,
    board_h_mm: float = DEFAULT_BOARD_H_MM,
) -> dict[str, Any]:
    """Deterministic offline board verifier (zero GUI launch) across all 4 supported topologies."""
    cfg = parts_cfg if parts_cfg is not None else json.loads(DEFAULT_PARTS_PATH.read_text(encoding="utf-8"))
    topo = str(topology or params.get("topology") or "standard_afe").strip().lower()

    sch_layout = plan_zoned_layout(params, cfg, enable_test_points=enable_test_points, topology=topo)
    sch_issues = validate_layout_geometry(sch_layout)
    expected_topo = build_expected_topology(params, enable_test_points=enable_test_points, topology=topo, parts_cfg=cfg)

    pcb_issues: list[str] = []
    pcb_layout: Optional[dict[str, Any]] = None
    if with_pcb:
        pcb_layout = plan_pcb_layout(
            params,
            board_w_mm=board_w_mm,
            board_h_mm=board_h_mm,
            enable_test_points=enable_test_points,
            topology=topo,
        )
        pcb_issues = validate_pcb_layout_geometry(pcb_layout)

    sch_des = {str(p["designator"]) for p in sch_layout["placements"]}
    topo_des = set(expected_topo.directional_pins.keys()) | set(expected_topo.symmetric_passives.keys())
    pcb_des = {str(c["designator"]) for c in pcb_layout["components"]} if pcb_layout else set()

    consistency_issues: list[str] = []
    if sch_des != topo_des:
        consistency_issues.append(f"Schematic vs Topology mismatch: sch-topo={sch_des-topo_des}, topo-sch={topo_des-sch_des}")
    if with_pcb and pcb_des != topo_des:
        consistency_issues.append(f"PCB vs Topology mismatch: pcb-topo={pcb_des-topo_des}, topo-pcb={topo_des-pcb_des}")

    tp_des = sorted(d for d in sch_des if d.startswith("TP_"))
    illegal_u_tp = [
        p["designator"]
        for p in sch_layout["placements"]
        if p.get("role") == "test_point_smd" and not str(p["designator"]).startswith("TP_")
    ]
    if illegal_u_tp:
        consistency_issues.append(f"Illegal non-TP designators on test points: {illegal_u_tp}")

    return {
        "mode": "offline_verified",
        "topology": topo,
        "opamp_or_ic": sch_layout.get("opamp_key"),
        "overall_valid": len(sch_issues) == 0 and len(pcb_issues) == 0 and len(consistency_issues) == 0,
        "schematic_layout_valid": len(sch_issues) == 0,
        "schematic_issues": sch_issues,
        "pcb_layout_valid": len(pcb_issues) == 0,
        "pcb_issues": pcb_issues,
        "consistency_issues": consistency_issues,
        "expected_component_count": len(topo_des),
        "schematic_placement_slots": len(sch_layout["placements"]),
        "expected_pcb_component_count": len(pcb_des),
        "expected_net_count": len(expected_topo.expected_nets),
        "tp_designators": tp_des,
        "u1_directional_pin_map": expected_topo.directional_pins.get("U1", {}),
        "schematic_layout": sch_layout,
        "pcb_layout": pcb_layout,
    }


def decode_jlceda_csv_bytes(raw_bytes: bytes) -> str:
    """Decode JLCEDA CSV bytes (often UTF-16LE with BOM + TAB delimiters) into clean UTF-8 CSV text."""
    if raw_bytes.startswith(b"\xff\xfe") or raw_bytes.startswith(b"\xfe\xff"):
        text = raw_bytes.decode("utf-16")
    elif raw_bytes.startswith(b"\xef\xbb\xbf"):
        text = raw_bytes.decode("utf-8-sig")
    else:
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            text = raw_bytes.decode("gb18030", errors="replace")
    return text.replace("\r\n", "\n").replace("\r", "\n")


# ---------------------------------------------------------------------------
# Stage-4 PCB JavaScript Payloads (Canvas APIs per AGENTS.md)
# ---------------------------------------------------------------------------

PCB_SYNC_AND_PLACE_JS = r"""
const { projectId, schematicUuid, pcbLayout } = __CLI__.args;
const sleep = (ms) => new Promise((r) => eda.sys_Timer.setTimeoutTimer('ps-' + Math.random(), ms, r));

// 1. Find Board explicitly bound to THIS schematicUuid; NEVER bind to an unrelated board's empty PCB
let pcbUuid = null;
let boardName = null;
await eda.dmt_Project.waitForReady(projectId, 20000).catch(() => false);
const boards = await eda.dmt_Board.getAllBoardsInfo().catch(() => []);

if (Array.isArray(boards) && boards.length > 0) {
  const matched = boards.find(
    (b) => b && (b.schematic?.uuid === schematicUuid || b.schematicUuid === schematicUuid)
  );
  if (matched) {
    boardName = matched.name || null;
    pcbUuid = (matched.pcb && matched.pcb.uuid) || matched.pcbUuid || null;
  }
}
if (!pcbUuid) {
  pcbUuid = await eda.dmt_Pcb.createPcb();
  if (!pcbUuid) throw new Error('DMT_Pcb.createPcb returned undefined');
  await eda.dmt_Project.waitForReady(projectId, 20000).catch(() => false);
  boardName = await eda.dmt_Board.createBoard(schematicUuid, pcbUuid);
  await eda.dmt_Project.waitForReady(projectId, 20000).catch(() => false);
}

// 2. Open PCB document and wait until canvas is ready
const pcbTabId = await eda.dmt_EditorControl.openDocument(pcbUuid);
if (!pcbTabId || !(await eda.dmt_EditorControl.waitForDocumentReady(pcbTabId, 30000))) {
  throw new Error(`Failed to open PCB document ${pcbUuid}`);
}

// 3. Import changes from schematic (force=true -> non-interactive full sync)
const imported = await eda.pcb_Document.importChanges(schematicUuid, true);
if (!imported) {
  throw new Error(`PCB_Document.importChanges(${schematicUuid}, true) returned false (board=${boardName})`);
}

// Wait for imported components to appear on the PCB canvas (hard gate: must not be 0!)
let allComps = [];
for (let i = 0; i < 20; i++) {
  allComps = (await eda.pcb_PrimitiveComponent.getAll().catch(() => [])) || [];
  if (allComps.length >= pcbLayout.components.length) break;
  await sleep(500);
}
if (allComps.length === 0) {
  throw new Error(
    `PCB importChanges succeeded but 0 components appeared on PCB ${pcbUuid} (board=${boardName}, sch=${schematicUuid})`
  );
}

// 4. Replace any existing board outline polylines on Layer 11 (BOARD_OUTLINE) with clean 50mm x 40mm rectangle
const oldOutlines = await eda.pcb_PrimitivePolyline.getAll(undefined, 11).catch(() => []);
if (Array.isArray(oldOutlines) && oldOutlines.length > 0) {
  const ids = oldOutlines.map((p) => p.getState_PrimitiveId()).filter(Boolean);
  if (ids.length > 0) {
    await eda.pcb_PrimitivePolyline.delete(ids).catch(() => false);
  }
}
const w = pcbLayout.board_w_mil;
const h = pcbLayout.board_h_mil;
const outlinePoly = eda.pcb_MathPolygon.createPolygon([0, 0, 'L', w, 0, w, h, 0, h, 0, 0]);
const outlinePrim = await eda.pcb_PrimitivePolyline.create('', 11, outlinePoly, 10, false);
if (!outlinePrim) {
  throw new Error('Failed to create BOARD_OUTLINE polyline');
}

// 5. Place all imported PCB components onto structured coordinates (unit: mil)
const targetMap = {};
for (const c of pcbLayout.components) {
  targetMap[c.designator] = c;
}

const placedSummary = [];
const unmatchedPcb = [];
for (const comp of allComps) {
  const des = String(comp.getState_Designator ? comp.getState_Designator() : '');
  const pid = comp.getState_PrimitiveId();
  const tgt = targetMap[des];
  if (!tgt) {
    unmatchedPcb.push({ designator: des, primitiveId: pid });
    continue;
  }
  await eda.pcb_PrimitiveComponent.modify(pid, {
    layer: tgt.layer || 1,
    x: tgt.x_mil,
    y: tgt.y_mil,
    rotation: tgt.rotation || 0,
  });
  placedSummary.push({
    designator: des,
    primitiveId: pid,
    x_mil: tgt.x_mil,
    y_mil: tgt.y_mil,
    rotation: tgt.rotation || 0,
  });
}

if (placedSummary.length < pcbLayout.components.length) {
  throw new Error(
    `Expected ${pcbLayout.components.length} PCB components placed, got ${placedSummary.length} `
    + `(imported=${allComps.length}, unmatched=${JSON.stringify(unmatchedPcb)})`
  );
}

await eda.pcb_Document.zoomToBoardOutline().catch(() => false);
await eda.pcb_Document.startCalculatingRatline().catch(() => false);
await sleep(500);
await eda.pcb_Document.save();

return {
  pcbUuid,
  pcbTabId,
  imported,
  outlineId: outlinePrim.getState_PrimitiveId(),
  importedCount: (allComps || []).length,
  placedCount: placedSummary.length,
  placedSummary,
  unmatchedPcb,
};
"""

PCB_ROUTE_AND_POUR_JS = r"""
const { pcbLayout, signalWidthMil, powerWidthMil, optimization, pourBottomGnd } = __CLI__.args;
const sleep = (ms) => new Promise((r) => eda.sys_Timer.setTimeoutTimer('pr-' + Math.random(), ms, r));

// 1. Remove any existing pours before routing so autorouter has full visibility
const existingPours = await eda.pcb_PrimitivePour.getAll().catch(() => []);
if (Array.isArray(existingPours) && existingPours.length > 0) {
  const pids = existingPours.map((p) => p.getState_PrimitiveId()).filter(Boolean);
  if (pids.length > 0) await eda.pcb_PrimitivePour.delete(pids).catch(() => false);
}

// 2. Discover real nets on PCB and launch non-blocking auto-routing job
const allNets = (await eda.pcb_Net.getAllNetsName().catch(() => [])) || [];
const pwrNets = allNets.filter((n) => n === 'VCC' || n === 'GND');
const sigNets = allNets.filter((n) => n && n !== 'VCC' && n !== 'GND');

const optVal = optimization === undefined ? 2 : optimization; // 2=ULTRA_FAST, 1=COMPLETION
let jobProps;
if (optVal === 2) {
  const classes = [];
  if (pwrNets.length > 0) classes.push({ name: 'PWR', nets: pwrNets, width: powerWidthMil || 16, priority: 20 });
  if (sigNets.length > 0) classes.push({ name: 'SIG', nets: sigNets, width: signalWidthMil || 10, priority: 10 });
  jobProps = {
    optimization: 2,
    existingPrimitiveMode: 'remove',
    engineConfig: {
      layers: [
        { id: 1, dir: 'H' },
        { id: 2, dir: 'V' },
      ],
      classes,
    },
  };
} else {
  jobProps = {
    optimization: optVal,
    existingPrimitiveMode: 'remove',
    layers: [1, 2],
  };
}

const job = await eda.pcb_Document.startAutoRouting(jobProps);
if (!job || !job.jobId) {
  throw new Error(`startAutoRouting failed to return jobId: ${JSON.stringify(job)}`);
}

// Poll auto-routing job status until terminal state
let finalStatus = null;
for (let i = 0; i < 180; i++) {
  await sleep(1000);
  const st = await eda.pcb_Document.getAutoJobStatus(job.jobId);
  finalStatus = st;
  const stateStr = String((st && (st.state || st.status)) || '').toLowerCase();
  if (['completed', 'done', 'success', 'succeeded', 'failed', 'error', 'cancelled', 'canceled'].includes(stateStr)) {
    break;
  }
}

// 3. Pour solid Bottom-layer (Layer 2) GND plane and rebuild all copper regions
let pourInfo = null;
if (pourBottomGnd !== false && allNets.includes('GND')) {
  const inset = pcbLayout.pour_inset_mil || 16;
  const w = pcbLayout.board_w_mil;
  const h = pcbLayout.board_h_mil;
  const pourPoly = eda.pcb_MathPolygon.createPolygon([
    inset, inset, 'L',
    w - inset, inset,
    w - inset, h - inset,
    inset, h - inset,
    inset, inset,
  ]);
  const pour = await eda.pcb_PrimitivePour.create(
    'GND',
    2, // EPCB_LayerId.BOTTOM
    pourPoly,
    'solid',
    false,
    'GND_BOTTOM_POUR',
    1,
    10,
    false
  );
  await eda.pcb_PrimitivePour.rebuildAllCopperRegions();
  pourInfo = {
    primitiveId: pour ? pour.getState_PrimitiveId() : null,
    net: 'GND',
    layer: 2,
  };
}

await eda.pcb_Document.startCalculatingRatline().catch(() => false);
await sleep(800);
await eda.pcb_Document.save();

return {
  allNets,
  jobId: job.jobId,
  jobStatus: finalStatus,
  pourInfo,
};
"""

PCB_CHECK_DRC_JS = r"""
const sleep = (ms) => new Promise((r) => eda.sys_Timer.setTimeoutTimer('pd-' + Math.random(), ms, r));
await eda.pcb_Document.startCalculatingRatline().catch(() => false);
await sleep(600);
const drcResult = await eda.pcb_Drc.checkDetailed({ includeGroups: true });
const ratlines = await eda.pcb_Document.getRatlines({ limit: 200 });
const allNets = (await eda.pcb_Net.getAllNetsName().catch(() => [])) || [];
return {
  drcResult,
  ratlines,
  netCount: allNets.length,
  nets: allNets,
};
"""

PCB_REPAIR_STEP_JS = r"""
const { strategy, pcbLayout, spreadScale, gndViaTargets } = __CLI__.args;
const sleep = (ms) => new Promise((r) => eda.sys_Timer.setTimeoutTimer('prp-' + Math.random(), ms, r));
const actions = [];

if (strategy === 'DROP_GND_VIAS' && Array.isArray(gndViaTargets) && gndViaTargets.length > 0) {
  for (const t of gndViaTargets) {
    const via = await eda.pcb_PrimitiveVia.create('GND', t.x, t.y, 12, 24);
    actions.push({ type: 'via', x: t.x, y: t.y, id: via ? via.getState_PrimitiveId() : null });
  }
  await eda.pcb_PrimitivePour.rebuildAllCopperRegions();
  await sleep(500);
  await eda.pcb_Document.save();
  return { strategy, actions };
}

if (strategy === 'SPREAD_AND_REROUTE') {
  // Gently expand peripheral components around center (within safe board bounds) to relieve congestion
  const cx = pcbLayout.board_w_mil / 2.0;
  const cy = pcbLayout.board_h_mil / 2.0;
  const margin = 130; // ~3.3mm
  const scale = spreadScale || 1.04;

  const allComps = await eda.pcb_PrimitiveComponent.getAll();
  for (const comp of (allComps || [])) {
    const des = String(comp.getState_Designator ? comp.getState_Designator() : '');
    if (des === 'U1' || des === 'C_DEC') continue; // Keep U1 & tight decoupling intact
    const pid = comp.getState_PrimitiveId();
    const ox = comp.getState_X();
    const oy = comp.getState_Y();
    const nx = Math.max(margin, Math.min(pcbLayout.board_w_mil - margin, cx + (ox - cx) * scale));
    const ny = Math.max(margin, Math.min(pcbLayout.board_h_mil - margin, cy + (oy - cy) * scale));
    await eda.pcb_PrimitiveComponent.modify(pid, { x: nx, y: ny });
    actions.push({ type: 'nudge', designator: des, from: [ox, oy], to: [nx, ny] });
  }
  await eda.pcb_Document.clearRouting().catch(() => false);
  await sleep(500);
  await eda.pcb_Document.save();
  return { strategy, actions };
}

return { strategy, actions };
"""

PCB_EXPORT_DELIVERABLES_JS = r"""
const { pcbTabId, pcbLayout } = __CLI__.args;
const sleep = (ms) => new Promise((r) => eda.sys_Timer.setTimeoutTimer('pe-' + Math.random(), ms, r));

async function blobToBase64(blob) {
  if (!blob) return null;
  const b64 = await new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const s = String(reader.result || '');
      resolve(s.includes(',') ? s.split(',')[1] : s);
    };
    reader.onerror = () => reject(new Error('FileReader failed'));
    reader.readAsDataURL(blob);
  });
  return {
    name: blob.name || '',
    size: blob.size || 0,
    type: blob.type || '',
    base64: b64,
  };
}

// 1. Export Manufacturing Files: Gerber, BOM (xlsx + csv), CPL (xlsx + csv)
const gerberFile = await eda.pcb_ManufactureData.getGerberFile(
  'gerber',
  false,
  'mm',
  { integerNumber: 4, decimalNumber: 5 }
);
const bomXlsxFile = await eda.pcb_ManufactureData.getBomFile('bom', 'xlsx');
const bomCsvFile = await eda.pcb_ManufactureData.getBomFile('bom', 'csv');
const cplXlsxFile = await eda.pcb_ManufactureData.getPickAndPlaceFile('cpl', 'xlsx', 'mm');
const cplCsvFile = await eda.pcb_ManufactureData.getPickAndPlaceFile('cpl', 'csv', 'mm');

const manufacturing = {
  gerber_zip: await blobToBase64(gerberFile),
  bom_xlsx: await blobToBase64(bomXlsxFile),
  bom_csv: await blobToBase64(bomCsvFile),
  cpl_xlsx: await blobToBase64(cplXlsxFile),
  cpl_csv: await blobToBase64(cplCsvFile),
};

// 2. Capture PCB Top & Bottom 2D High-Res Renders via PCB_Layer visibility + zoomToBoardOutline
async function showOnlyLayers(keepIds) {
  const ok = await eda.pcb_Layer.setLayerVisible(keepIds, true).catch(() => false);
  if (!ok) {
    const allLayers = (await eda.pcb_Layer.getAllLayers().catch(() => [])) || [];
    const keepSet = new Set(keepIds);
    for (const l of allLayers) {
      if (!l || l.id === undefined) continue;
      if (keepSet.has(l.id)) await eda.pcb_Layer.setLayerVisible(l.id, false).catch(() => false);
      else await eda.pcb_Layer.setLayerInvisible(l.id).catch(() => false);
    }
  }
}

// Top view: TOP(1), TOP_SILKSCREEN(3), TOP_SOLDER_MASK(5), BOARD_OUTLINE(11), MULTI(12), HOLE(47)
await showOnlyLayers([1, 3, 5, 11, 12, 47]);
await eda.pcb_Layer.selectLayer(1).catch(() => false);
await eda.pcb_Document.zoomToBoardOutline().catch(() => false);
await sleep(700);
const topImgBlob = await eda.dmt_EditorControl.getCurrentRenderedAreaImage(pcbTabId);

// Bottom view: BOTTOM(2), BOTTOM_SILKSCREEN(4), BOTTOM_SOLDER_MASK(6), BOARD_OUTLINE(11), MULTI(12), HOLE(47)
await showOnlyLayers([2, 4, 6, 11, 12, 47]);
await eda.pcb_Layer.selectLayer(2).catch(() => false);
await eda.pcb_Document.zoomToBoardOutline().catch(() => false);
await sleep(700);
const botImgBlob = await eda.dmt_EditorControl.getCurrentRenderedAreaImage(pcbTabId);

// Restore standard 2-layer visibility and save
await showOnlyLayers([1, 2, 3, 4, 5, 6, 11, 12, 47]);
await eda.pcb_Layer.selectLayer(1).catch(() => false);
await eda.pcb_Document.save();

// 3. Collect complete pcb_layout_meta (components, footprints, pads, silkscreen strings)
const allCompsRaw = await eda.pcb_PrimitiveComponent.getAll().catch(() => []);
const allComps = Array.isArray(allCompsRaw) ? allCompsRaw : [];
const componentsMeta = [];
for (const c of allComps) {
  if (!c) continue;
  const pid = c.getState_PrimitiveId();
  const safe = (fn) => {
    try { return typeof fn === 'function' ? fn.call(c) : null; } catch (_) { return null; }
  };
  const xMil = Number(safe(c.getState_X) ?? 0);
  const yMil = Number(safe(c.getState_Y) ?? 0);
  const fpObj = safe(c.getState_Footprint);
  const fpName = typeof fpObj === 'string' ? fpObj : (fpObj && (fpObj.name || fpObj.title)) || '';
  const otherProp = safe(c.getState_OtherProperty) || {};

  let rawPins = [];
  try {
    const rp = await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(pid);
    if (Array.isArray(rp)) rawPins = rp;
  } catch (_) {
    rawPins = [];
  }
  const pads = rawPins.filter(Boolean).map((p) => {
    const sp = (fn) => {
      try { return typeof fn === 'function' ? fn.call(p) : null; } catch (_) { return null; }
    };
    const px = Number(sp(p.getState_X) ?? 0);
    const py = Number(sp(p.getState_Y) ?? 0);
    return {
      pad_number: String(sp(p.getState_PadNumber) ?? ''),
      net: String(sp(p.getState_Net) ?? ''),
      layer: sp(p.getState_Layer),
      x_mil: Math.round(px * 1000) / 1000,
      y_mil: Math.round(py * 1000) / 1000,
      x_mm: Math.round((px / 39.37007874015748) * 1000) / 1000,
      y_mm: Math.round((py / 39.37007874015748) * 1000) / 1000,
    };
  });

  // Also capture designator silkscreen position if available via getState_DesignatorPosition or component position
  componentsMeta.push({
    primitive_id: pid,
    designator: String(safe(c.getState_Designator) ?? ''),
    name: String(safe(c.getState_Name) ?? ''),
    value: String(otherProp['Value'] || safe(c.getState_Name) || ''),
    footprint: fpName || String(otherProp['FootprintName'] || otherProp['Supplier Footprint'] || ''),
    supplier_part: String(safe(c.getState_SupplierId) || otherProp['Supplier Part'] || ''),
    layer: safe(c.getState_Layer),
    x_mil: Math.round(xMil * 1000) / 1000,
    y_mil: Math.round(yMil * 1000) / 1000,
    x_mm: Math.round((xMil / 39.37007874015748) * 1000) / 1000,
    y_mm: Math.round((yMil / 39.37007874015748) * 1000) / 1000,
    rotation: Number(safe(c.getState_Rotation) ?? 0),
    pads,
  });
}

const rawAttrsRes = await eda.pcb_PrimitiveAttribute.getAll(undefined, 3).catch(() => []);
const rawAttrs = Array.isArray(rawAttrsRes) ? rawAttrsRes : [];
const compIdToDes = {};
for (const cm of componentsMeta) compIdToDes[cm.primitive_id] = cm.designator;
const designatorSilks = [];
for (const a of rawAttrs) {
  if (!a) continue;
  const sa = (fn) => {
    try { return typeof fn === 'function' ? fn.call(a) : null; } catch (_) { return null; }
  };
  if (!sa(a.getState_ValueVisible) && !sa(a.getState_KeyVisible)) continue;
  const ax = sa(a.getState_X);
  const ay = sa(a.getState_Y);
  if (ax === null || ax === undefined || ay === null || ay === undefined) continue;
  const xMil = Number(ax);
  const yMil = Number(ay);
  if (!Number.isFinite(xMil) || !Number.isFinite(yMil)) continue;
  const parentId = String(sa(a.getState_ParentPrimitiveId) ?? '');
  const val = String(sa(a.getState_Value) ?? '');
  designatorSilks.push({
    primitive_id: String(sa(a.getState_PrimitiveId) ?? ''),
    parent_primitive_id: parentId,
    designator: compIdToDes[parentId] || val,
    key: String(sa(a.getState_Key) ?? ''),
    text: val,
    layer: sa(a.getState_Layer),
    x_mil: Math.round(xMil * 1000) / 1000,
    y_mil: Math.round(yMil * 1000) / 1000,
    x_mm: Math.round((xMil / 39.37007874015748) * 1000) / 1000,
    y_mm: Math.round((yMil / 39.37007874015748) * 1000) / 1000,
    font_size_mil: Number(sa(a.getState_FontSize) ?? 45),
    line_width_mil: Number(sa(a.getState_LineWidth) ?? 6),
    align_mode: sa(a.getState_AlignMode) ?? 3,
    rotation: Number(sa(a.getState_Rotation) ?? 0),
  });
}

const rawStringsRes = await eda.pcb_PrimitiveString.getAll().catch(() => []);
const rawStrings = Array.isArray(rawStringsRes) ? rawStringsRes : [];
const silkscreens = rawStrings.filter(Boolean).map((s) => {
  const ss = (fn) => {
    try { return typeof fn === 'function' ? fn.call(s) : null; } catch (_) { return null; }
  };
  const sx = Number(ss(s.getState_X) ?? 0);
  const sy = Number(ss(s.getState_Y) ?? 0);
  return {
    primitive_id: ss(s.getState_PrimitiveId),
    text: String(ss(s.getState_Text) ?? ''),
    layer: ss(s.getState_Layer),
    x_mil: Math.round(sx * 1000) / 1000,
    y_mil: Math.round(sy * 1000) / 1000,
    x_mm: Math.round((sx / 39.37007874015748) * 1000) / 1000,
    y_mm: Math.round((sy / 39.37007874015748) * 1000) / 1000,
    font_size_mil: Number(ss(s.getState_FontSize) ?? 45),
    line_width_mil: Number(ss(s.getState_LineWidth) ?? 6),
    align_mode: ss(s.getState_AlignMode) ?? 3,
    rotation: Number(ss(s.getState_Rotation) ?? 0),
  };
});

const rawViasRes = await eda.pcb_PrimitiveVia.getAll().catch(() => []);
const rawVias = Array.isArray(rawViasRes) ? rawViasRes : [];
const viasMeta = rawVias.filter(Boolean).map((v) => {
  const sv = (fn) => {
    try { return typeof fn === 'function' ? fn.call(v) : null; } catch (_) { return null; }
  };
  const vx = Number(sv(v.getState_X) ?? 0);
  const vy = Number(sv(v.getState_Y) ?? 0);
  const od = Number(sv(v.getState_Diameter) ?? 24);
  const hd = Number(sv(v.getState_HoleDiameter) ?? 12);
  return {
    primitive_id: String(sv(v.getState_PrimitiveId) ?? ''),
    net: String(sv(v.getState_Net) ?? ''),
    x_mil: Math.round(vx * 1000) / 1000,
    y_mil: Math.round(vy * 1000) / 1000,
    x_mm: Math.round((vx / 39.37007874015748) * 1000) / 1000,
    y_mm: Math.round((vy / 39.37007874015748) * 1000) / 1000,
    outer_diameter_mm: Math.round((od / 39.37007874015748) * 1000) / 1000,
    hole_diameter_mm: Math.round((hd / 39.37007874015748) * 1000) / 1000,
  };
});

return {
  manufacturing,
  renders: {
    pcb_top_2d: await blobToBase64(topImgBlob),
    pcb_bottom_2d: await blobToBase64(botImgBlob),
  },
  layout_meta: {
    board: {
      width_mm: pcbLayout.board_w_mm,
      height_mm: pcbLayout.board_h_mm,
      width_mil: pcbLayout.board_w_mil,
      height_mil: pcbLayout.board_h_mil,
      layers: 2,
      bottom_gnd_pour: true,
    },
    components: componentsMeta,
    designator_silkscreens: designatorSilks,
    silkscreen_texts: silkscreens,
    vias: viasMeta,
  },
};
"""


# ---------------------------------------------------------------------------
# Auto-Repair Planner & Main Orchestrator
# ---------------------------------------------------------------------------


def plan_repairs(
    drc_errors: list[dict[str, Any]],
    drc_warnings: list[dict[str, Any]],
    topo_diff: dict[str, Any],
) -> list[dict[str, Any]]:
    """Derive deterministic repair actions from ERC violations and netlist mismatches."""
    repairs: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()

    for mm in topo_diff.get("mismatches") or []:
        if mm["kind"] in ("FLOATING_PIN", "PIN_NET_MISMATCH"):
            key = ("ATTACH_NET", str(mm["designator"]), str(mm["pin_number"]))
            if key not in seen:
                seen.add(key)
                repairs.append(
                    {
                        "action": "ATTACH_NET",
                        "designator": str(mm["designator"]),
                        "pin_number": str(mm["pin_number"]),
                        "expected_net": str(mm["expected_net"]),
                        "reason": mm["message"],
                    }
                )

    for v in [*drc_errors, *drc_warnings]:
        if isinstance(v, dict) and v.get("rule") == "ATTRMATCHCODE":
            for prim in v.get("primitives") or []:
                raw_name = str(prim.get("name") or "")
                des = raw_name.split("(")[0].strip()
                if des:
                    key = ("CLEAR_MISMATCHED_SKU", des, "")
                    if key not in seen:
                        seen.add(key)
                        repairs.append(
                            {
                                "action": "CLEAR_MISMATCHED_SKU",
                                "designator": des,
                                "reason": f"DRC ATTRMATCHCODE on {raw_name}",
                            }
                        )
    return repairs


def run_eda_bridge(
    params_path: Path = DEFAULT_PARAMS_PATH,
    parts_path: Path = DEFAULT_PARTS_PATH,
    preview_png_path: Path = DEFAULT_PREVIEW_PNG,
    report_path: Path = DEFAULT_REPORT_JSON,
    *,
    max_repair_iters: int = 5,
    project_prefix: str = "afe-auto",
    with_pcb: bool = True,
    case_name: Optional[str] = None,
    case_output_dir: Optional[Path] = None,
    board_w_mm: float = DEFAULT_BOARD_W_MM,
    board_h_mm: float = DEFAULT_BOARD_H_MM,
    max_pcb_repair_iters: int = 5,
    enable_test_points: bool = False,
    topology: str = "standard_afe",
) -> dict[str, Any]:
    """Execute full Schematic + (optional) PCB generation, ERC/DRC/Netlist gates, auto-repair & deliverables export."""
    params = json.loads(params_path.read_text(encoding="utf-8"))
    parts_cfg = json.loads(parts_path.read_text(encoding="utf-8"))
    topo = str(topology or params.get("topology") or "standard_afe").strip().lower()

    layout = plan_zoned_layout(params, parts_cfg, enable_test_points=enable_test_points, topology=topo)
    geom_errors = validate_layout_geometry(layout)
    if geom_errors:
        raise ValueError(f"Static schematic layout geometry check failed: {geom_errors}")

    pcb_layout: Optional[dict[str, Any]] = None
    if with_pcb:
        pcb_layout = plan_pcb_layout(
            params,
            board_w_mm=board_w_mm,
            board_h_mm=board_h_mm,
            enable_test_points=enable_test_points,
            topology=topo,
        )
        pcb_geom_errors = validate_pcb_layout_geometry(pcb_layout)
        if pcb_geom_errors:
            raise ValueError(f"Static PCB layout geometry check failed: {pcb_geom_errors}")

    expected_topo = build_expected_topology(
        params,
        enable_test_points=enable_test_points,
        topology=topo,
        parts_cfg=parts_cfg,
    )
    exe = resolve_cli_executable()
    doc_before = doctor(executable=exe)
    mode = mode_query(executable=exe)

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    op_slug = re.sub(r"[^a-zA-Z0-9]+", "-", params["opamp"]["part_name"].lower()).strip("-")
    project_name = f"{project_prefix}-{op_slug}-{stamp}"

    resolved_case = case_name or (
        f"afe_{params['opamp']['part_name'].lower()}_"
        f"{int(round(float(params['spec']['vcc_v'])))}v_"
        f"g{int(round(float(params['spec']['target_gain_vv'])))}_"
        f"fc{int(round(float(params['spec']['target_fc_hz'])))}hz"
    )
    case_out_dir = case_output_dir if case_output_dir is not None else (PROJECT_ROOT / "outputs" / resolved_case)
    mfg_dir = case_out_dir / "manufacturing"
    vis_dir = case_out_dir / "visual"

    print(f"[EDA-BRIDGE] CLI={exe} | mode={mode['mode']} | doctor.connected={doc_before.get('connected')}", flush=True)
    print(f"[EDA-BRIDGE] Creating isolated .eprj3 project: {project_name}", flush=True)

    # Step 1: Create fresh isolated .eprj3 project in a clean short-lived session
    with JlcSession(headless=True, executable=exe) as creator_sess:
        created = creator_sess.invoke(
            CREATE_PROJECT_JS,
            args_obj={"projectName": project_name},
            timeout_ms=60000,
        )

    eprj3_path: Optional[Path] = None
    for root_str in created.get("projectsPaths") or []:
        cand = Path(root_str) / project_name / f"{project_name}.eprj3"
        if cand.exists():
            eprj3_path = cand.resolve()
            break
    if eprj3_path is None:
        raise FileNotFoundError(
            f"Created .eprj3 file not found for {project_name} under {created.get('projectsPaths')}"
        )
    print(f"[EDA-BRIDGE] Created .eprj3: {eprj3_path.as_posix()}", flush=True)

    iterations_log: list[dict[str, Any]] = []
    final_erc_errors: list[Any] = []
    final_erc_warnings: list[Any] = []
    final_drc_bool = False
    final_topo_diff: dict[str, Any] = {}
    final_netlist_parsed: dict[str, dict[str, str]] = {}
    png_info: dict[str, Any] = {}
    pcb_report: Optional[dict[str, Any]] = None
    deliverables_written: dict[str, Any] = {}

    # Step 2: Open project in standard session (headless=False for cloud library decryption)
    with JlcSession(project_path=eprj3_path, headless=False, executable=exe) as sess:
        print(f"[EDA-BRIDGE] Opened project sessionId={sess.session_id}", flush=True)
        init_res = sess.invoke(
            INIT_PAGE_JS,
            args_obj={"projectPath": eprj3_path.as_posix()},
            timeout_ms=60000,
        )
        identity = init_res["identity"]
        schematic_uuid = init_res["schematicUuid"]
        print(f"[EDA-BRIDGE] Active page ready: {identity['schematicName']}/{identity['pageName']}", flush=True)

        # Place components zone-by-zone for observable progress and bounded per-call timeout
        placed_all: dict[str, Any] = {}
        zones_order = ["zone1_power", "zone2_vbias", "zone3_stage1", "zone4_stage2", "zone5_output"]
        for z in zones_order:
            z_comps = [c for c in layout["placements"] if c["zone"] == z]
            if not z_comps:
                continue
            z_placed = sess.invoke(
                PLACE_BATCH_JS,
                args_obj={"identity": identity, "components": z_comps},
                timeout_ms=90000,
            )
            placed_all.update(z_placed)
            print(f"[EDA-BRIDGE] Placed {z}: {list(z_placed.keys())}", flush=True)

        pin_res = sess.invoke(
            ANNOTATE_AND_PINS_JS,
            args_obj={"identity": identity, "annotations": layout["annotations"], "placed": placed_all},
            timeout_ms=90000,
        )
        live_pins = pin_res["livePins"]

        wire_res = sess.invoke(
            WIRE_SCHEMATIC_JS,
            args_obj={"identity": identity, "layout": layout, "livePins": live_pins},
            timeout_ms=90000,
        )
        build_res = {
            "env": init_res["env"],
            "identity": identity,
            "placedCount": len(placed_all),
            "wireCount": wire_res["wireCount"],
            "placed": placed_all,
            "livePins": live_pins,
        }
        print(
            f"[EDA-BRIDGE] Placed {build_res['placedCount']} components & {build_res['wireCount']} orthogonal wires "
            f"on {identity['schematicName']}/{identity['pageName']} (GND flag mode={wire_res.get('preferredGndType')})",
            flush=True,
        )

        # Step 3: Mandatory Schematic ERC + SPICE-Netlist Verification & Auto-Repair Loop
        for it in range(1, max_repair_iters + 1):
            chk = sess.invoke(CHECK_ERC_NETLIST_JS, args_obj={"identity": identity}, timeout_ms=90000)
            raw_violations = chk["drc"]["violations"] or []
            erc_errors = [
                v for v in raw_violations if isinstance(v, dict) and v.get("type") in ("fatalError", "error")
            ]
            erc_warnings = [
                v for v in raw_violations if isinstance(v, dict) and v.get("type") not in ("fatalError", "error")
            ]
            parsed_netlist = parse_jlceda_netlist(chk["netlistRaw"])
            topo_diff = compare_topology(expected_topo, parsed_netlist)

            final_erc_errors = erc_errors
            final_erc_warnings = erc_warnings
            final_drc_bool = bool(chk["drc"]["boolPassed"])
            final_topo_diff = topo_diff
            final_netlist_parsed = parsed_netlist

            passed = (len(erc_errors) == 0) and bool(topo_diff["match"])
            iter_record: dict[str, Any] = {
                "iteration": it,
                "erc_error_count": len(erc_errors),
                "erc_warning_count": len(erc_warnings),
                "drc_bool_passed": final_drc_bool,
                "netlist_match": topo_diff["match"],
                "netlist_mismatch_count": topo_diff["mismatch_count"],
                "erc_errors": erc_errors,
                "erc_warnings": erc_warnings,
                "netlist_mismatches": topo_diff["mismatches"],
                "repairs_applied": [],
            }
            print(
                f"[EDA-BRIDGE] SCH Iter {it}: ERC errors={len(erc_errors)}, warnings={len(erc_warnings)}, "
                f"netlist_match={topo_diff['match']} (mismatches={topo_diff['mismatch_count']})",
                flush=True,
            )

            repairs = plan_repairs(erc_errors, erc_warnings if not passed else [], topo_diff)
            if passed and not repairs:
                iterations_log.append(iter_record)
                break
            if it >= max_repair_iters or not repairs:
                iterations_log.append(iter_record)
                break

            print(f"[EDA-BRIDGE] SCH Iter {it}: applying {len(repairs)} auto-repair action(s)...", flush=True)
            rep_res = sess.invoke(
                REPAIR_ACTIONS_JS,
                args_obj={
                    "identity": identity,
                    "repairs": repairs,
                    "livePins": build_res["livePins"],
                    "placed": build_res["placed"],
                },
                timeout_ms=90000,
            )
            iter_record["repairs_applied"] = rep_res.get("applied") or []
            iterations_log.append(iter_record)

        # Step 4: Export high-resolution schematic preview PNG (to both legacy preview_png_path & case visual dir)
        png_res = sess.invoke(EXPORT_PNG_JS, args_obj={"width": 2400}, timeout_ms=60000)
        png_bytes = base64.b64decode(png_res["base64"])
        preview_png_path.parent.mkdir(parents=True, exist_ok=True)
        preview_png_path.write_bytes(png_bytes)
        png_info = {
            "path": preview_png_path.resolve().as_posix(),
            "bytes": len(png_bytes),
            "source_file_name": png_res.get("fileName"),
        }
        print(f"[EDA-BRIDGE] Exported schematic PNG: {png_info['path']} ({png_info['bytes']} bytes)", flush=True)

        # Step 5: Stage-4 PCB Sync, Structured Pre-Layout, Auto-Routing, Bottom GND Pour, DRC-Zero Loop & Delivery
        sch_passed = (len(final_erc_errors) == 0) and bool(final_topo_diff.get("match"))
        if with_pcb and sch_passed and pcb_layout is not None:
            print(
                f"[EDA-BRIDGE] Starting Stage-4 PCB sync & {board_w_mm}x{board_h_mm}mm structured placement...",
                flush=True,
            )
            sync_res = sess.invoke(
                PCB_SYNC_AND_PLACE_JS,
                args_obj={
                    "projectId": identity["projectId"],
                    "schematicUuid": schematic_uuid,
                    "pcbLayout": pcb_layout,
                },
                timeout_ms=120000,
            )
            print(
                f"[EDA-BRIDGE] PCB synced & placed {sync_res['placedCount']}/{sync_res['importedCount']} components "
                f"inside {board_w_mm}x{board_h_mm}mm outline (pcbUuid={sync_res['pcbUuid']})",
                flush=True,
            )

            pcb_iters: list[dict[str, Any]] = []
            final_pcb_drc: dict[str, Any] = {}
            final_ratlines: list[Any] = []
            last_route_res: dict[str, Any] = {}

            for pit in range(1, max_pcb_repair_iters + 1):
                if pit == 1:
                    route_opt = 2  # ULTRA_FAST first
                    sig_w, pwr_w = 10, 16
                elif pit == 2:
                    route_opt = 1  # COMPLETION fallback if any unrouted / DRC
                    sig_w, pwr_w = 8, 14
                else:
                    route_opt = 1
                    sig_w, pwr_w = 8, 12

                last_route_res = sess.invoke(
                    PCB_ROUTE_AND_POUR_JS,
                    args_obj={
                        "pcbLayout": pcb_layout,
                        "signalWidthMil": sig_w,
                        "powerWidthMil": pwr_w,
                        "optimization": route_opt,
                        "pourBottomGnd": True,
                    },
                    timeout_ms=240000,
                )
                drc_chk = sess.invoke(PCB_CHECK_DRC_JS, args_obj={}, timeout_ms=90000)
                drc_res = drc_chk["drcResult"] or {}
                rat_items = (drc_chk["ratlines"] or {}).get("items") or []
                drc_total = int(drc_res.get("totalCount", 0))
                drc_failed_rules = int(drc_res.get("failedItems", 0))
                drc_state = str(drc_res.get("state", "unknown"))

                final_pcb_drc = drc_res
                final_ratlines = rat_items

                pcb_pass = (drc_total == 0) and (drc_failed_rules == 0) and (len(rat_items) == 0)
                rec: dict[str, Any] = {
                    "iteration": pit,
                    "optimization": route_opt,
                    "signal_width_mil": sig_w,
                    "power_width_mil": pwr_w,
                    "route_job_status": last_route_res.get("jobStatus"),
                    "pour_info": last_route_res.get("pourInfo"),
                    "drc_state": drc_state,
                    "drc_total_count": drc_total,
                    "drc_failed_items": drc_failed_rules,
                    "drc_groups": drc_res.get("groups") or [],
                    "ratline_count": len(rat_items),
                    "repair_step": None,
                }
                print(
                    f"[EDA-BRIDGE] PCB Iter {pit}: state={drc_state}, DRC violations={drc_total} "
                    f"(failedRules={drc_failed_rules}), unrouted ratlines={len(rat_items)}",
                    flush=True,
                )

                if pcb_pass or pit >= max_pcb_repair_iters:
                    pcb_iters.append(rec)
                    break

                # Diagnose and apply targeted PCB repair before next routing/pour iteration
                gnd_rats = [r for r in rat_items if isinstance(r, dict) and str(r.get("net", "")).upper() == "GND"]
                if gnd_rats and drc_total <= len(gnd_rats) + 2:
                    via_targets = []
                    for gr in gnd_rats[:8]:
                        sx = gr.get("startX") or (gr.get("start") or {}).get("x")
                        sy = gr.get("startY") or (gr.get("start") or {}).get("y")
                        if sx is not None and sy is not None:
                            via_targets.append({"x": float(sx) + 35.0, "y": float(sy)})
                    rep_step = sess.invoke(
                        PCB_REPAIR_STEP_JS,
                        args_obj={"strategy": "DROP_GND_VIAS", "pcbLayout": pcb_layout, "gndViaTargets": via_targets},
                        timeout_ms=60000,
                    )
                else:
                    rep_step = sess.invoke(
                        PCB_REPAIR_STEP_JS,
                        args_obj={
                            "strategy": "SPREAD_AND_REROUTE",
                            "pcbLayout": pcb_layout,
                            "spreadScale": 1.03 + 0.02 * (pit - 1),
                        },
                        timeout_ms=60000,
                    )
                rec["repair_step"] = rep_step
                pcb_iters.append(rec)

            # Export full deliverables package to outputs/<case_name>/
            print(f"[EDA-BRIDGE] Exporting manufacturing & visual deliverables to {case_out_dir.as_posix()}...", flush=True)
            exp = sess.invoke(
                PCB_EXPORT_DELIVERABLES_JS,
                args_obj={"pcbTabId": sync_res["pcbTabId"], "pcbLayout": pcb_layout},
                timeout_ms=120000,
            )

            mfg_dir.mkdir(parents=True, exist_ok=True)
            vis_dir.mkdir(parents=True, exist_ok=True)

            # Copy schematic preview PNG into case visual dir as well
            sch_vis_png = vis_dir / "schematic_preview.png"
            sch_vis_png.write_bytes(png_bytes)
            deliverables_written["schematic_preview_png"] = {
                "path": sch_vis_png.resolve().as_posix(),
                "bytes": len(png_bytes),
            }

            # Write manufacturing binaries & decoded UTF-8 CSVs
            mfg_blobs = exp["manufacturing"] or {}
            binary_targets = [
                ("gerber_zip", mfg_dir / "gerber.zip"),
                ("bom_xlsx", mfg_dir / "bom.xlsx"),
                ("cpl_xlsx", mfg_dir / "cpl_pick_and_place.xlsx"),
            ]
            for bkey, out_p in binary_targets:
                bobj = mfg_blobs.get(bkey)
                if bobj and bobj.get("base64"):
                    raw = base64.b64decode(bobj["base64"])
                    out_p.write_bytes(raw)
                    deliverables_written[bkey] = {"path": out_p.resolve().as_posix(), "bytes": len(raw)}

            csv_targets = [
                ("bom_csv", mfg_dir / "bom_utf8.csv"),
                ("cpl_csv", mfg_dir / "cpl_utf8.csv"),
            ]
            for ckey, out_p in csv_targets:
                bobj = mfg_blobs.get(ckey)
                if bobj and bobj.get("base64"):
                    raw = base64.b64decode(bobj["base64"])
                    decoded = decode_jlceda_csv_bytes(raw)
                    out_p.write_text(decoded, encoding="utf-8-sig")
                    deliverables_written[ckey] = {
                        "path": out_p.resolve().as_posix(),
                        "bytes": out_p.stat().st_size,
                    }

            # Write PCB Top & Bottom 2D high-res PNG renders
            render_blobs = exp["renders"] or {}
            for rkey, fname in [("pcb_top_2d", "pcb_top_2d.png"), ("pcb_bottom_2d", "pcb_bottom_2d.png")]:
                bobj = render_blobs.get(rkey)
                if bobj and bobj.get("base64"):
                    raw = base64.b64decode(bobj["base64"])
                    out_p = vis_dir / fname
                    out_p.write_bytes(raw)
                    deliverables_written[rkey] = {"path": out_p.resolve().as_posix(), "bytes": len(raw)}

            # Write pcb_layout_meta.json (enriched with DRC & ratline verification summary)
            meta_payload = exp["layout_meta"] or {}
            meta_payload["case_name"] = resolved_case
            meta_payload["opamp"] = params["opamp"]["part_name"]
            meta_payload["generated_at_utc"] = datetime.now(timezone.utc).isoformat()
            meta_payload["drc_summary"] = {
                "state": final_pcb_drc.get("state"),
                "total_count": int(final_pcb_drc.get("totalCount", 0)),
                "failed_items": int(final_pcb_drc.get("failedItems", 0)),
                "unrouted_ratlines": len(final_ratlines),
                "groups": final_pcb_drc.get("groups") or [],
            }
            meta_path = vis_dir / "pcb_layout_meta.json"
            meta_path.write_text(json.dumps(meta_payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            deliverables_written["pcb_layout_meta_json"] = {
                "path": meta_path.resolve().as_posix(),
                "bytes": meta_path.stat().st_size,
                "component_count": len(meta_payload.get("components") or []),
                "silkscreen_count": len(meta_payload.get("silkscreen_texts") or []),
            }

            pcb_report = {
                "case_dir": case_out_dir.resolve().as_posix(),
                "pcb_uuid": sync_res["pcbUuid"],
                "board_mm": [board_w_mm, board_h_mm],
                "placed_component_count": sync_res["placedCount"],
                "imported_component_count": sync_res["importedCount"],
                "iterations": pcb_iters,
                "final_drc": {
                    "state": final_pcb_drc.get("state"),
                    "total_count": int(final_pcb_drc.get("totalCount", 0)),
                    "failed_items": int(final_pcb_drc.get("failedItems", 0)),
                    "groups": final_pcb_drc.get("groups") or [],
                    "violations": final_pcb_drc.get("violations") or [],
                },
                "unrouted_ratlines_count": len(final_ratlines),
                "deliverables": deliverables_written,
                "status": (
                    "PASS"
                    if (
                        int(sync_res["placedCount"]) == len(pcb_layout["components"])
                        and int(sync_res["placedCount"]) > 0
                        and int(final_pcb_drc.get("totalCount", 0)) == 0
                        and int(final_pcb_drc.get("failedItems", 0)) == 0
                        and len(final_ratlines) == 0
                        and "gerber_zip" in deliverables_written
                        and ("bom_xlsx" in deliverables_written or "bom_csv" in deliverables_written)
                        and ("cpl_xlsx" in deliverables_written or "cpl_csv" in deliverables_written)
                        and "pcb_top_2d" in deliverables_written
                        and "pcb_bottom_2d" in deliverables_written
                        and "pcb_layout_meta_json" in deliverables_written
                    )
                    else "FAIL"
                ),
            }
            print(
                f"[EDA-BRIDGE] PCB pipeline status={pcb_report['status']} "
                f"(DRC={pcb_report['final_drc']['total_count']}, ratlines={len(final_ratlines)}, "
                f"deliverables={len(deliverables_written)})",
                flush=True,
            )

    # Step 6: Verify CLI session cleanup (excluding user's own `origin: "user"` windows) & run `format validate`
    active_sessions = [
        s for s in session_list(executable=exe)
        if s.get("status") != "closed" and s.get("origin") == "cli"
    ]
    esch2_path = eprj3_path.parent / "sch" / identity["schematicName"] / f"{identity['pageName']}.esch2"
    format_val_summary: dict[str, Any] = {}
    if esch2_path.exists():
        fv = run_cli(["format", "validate", "--file", esch2_path.resolve().as_posix()], executable=exe)
        format_val_summary = {
            "file": esch2_path.resolve().as_posix(),
            "ok": bool((fv.get("value") or {}).get("ok")),
            "summary": (fv.get("value") or {}).get("summary"),
        }

    overall_pass = (
        len(final_erc_errors) == 0
        and bool(final_topo_diff.get("match"))
        and bool(format_val_summary.get("ok"))
        and preview_png_path.exists()
        and preview_png_path.stat().st_size > 0
        and (not with_pcb or (pcb_report is not None and pcb_report["status"] == "PASS"))
    )

    report = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "cli_executable": exe,
        "editor_version": build_res["env"]["editorVersion"],
        "mode": mode["mode"],
        "case_name": resolved_case,
        "input_params_path": params_path.resolve().as_posix(),
        "input_parts_path": parts_path.resolve().as_posix(),
        "opamp": params["opamp"]["part_name"],
        "project_name": project_name,
        "project_eprj3_path": eprj3_path.as_posix(),
        "schematic_identity": identity,
        "placed_component_count": build_res["placedCount"],
        "wire_count": build_res["wireCount"],
        "iterations": iterations_log,
        "final_erc": {
            "error_count": len(final_erc_errors),
            "warning_count": len(final_erc_warnings),
            "bool_passed": final_drc_bool,
            "errors": final_erc_errors,
            "warnings": final_erc_warnings,
        },
        "final_netlist_comparison": final_topo_diff,
        "exported_netlist_components": final_netlist_parsed,
        "format_validate": format_val_summary,
        "preview_png": png_info,
        "pcb": pcb_report,
        "active_sessions_after_close": active_sessions,
        "status": "PASS" if overall_pass else "FAIL",
    }

    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if with_pcb and case_out_dir.exists():
        (case_out_dir / "eda_bridge_report.json").write_text(
            json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
    print(f"[EDA-BRIDGE] Report saved: {report_path.resolve().as_posix()}", flush=True)
    print(f"[EDA-BRIDGE] Active sessions remaining: {len(active_sessions)}", flush=True)
    print(f"[EDA-BRIDGE] OVERALL STATUS: {report['status']}", flush=True)
    return report


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate, wire, ERC/netlist-verify schematic and build DRC-zero PCB + deliverables in JLCEDA Pro."
    )
    parser.add_argument("--params", type=Path, default=DEFAULT_PARAMS_PATH, help="Path to circuit_params.json")
    parser.add_argument("--parts", type=Path, default=DEFAULT_PARTS_PATH, help="Path to jlc_basic_parts.json")
    parser.add_argument("--preview", type=Path, default=DEFAULT_PREVIEW_PNG, help="Output schematic PNG preview path")
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT_JSON, help="Output JSON report path")
    parser.add_argument("--max-iters", type=int, default=5, help="Max schematic ERC/netlist auto-repair iterations")
    parser.add_argument("--skip-pcb", action="store_true", help="Skip Stage-4 PCB generation & deliverables export")
    parser.add_argument("--case-name", type=str, default=None, help="Output subfolder name under outputs/")
    parser.add_argument("--board-w-mm", type=float, default=DEFAULT_BOARD_W_MM, help="PCB width in mm (default 50.0)")
    parser.add_argument("--board-h-mm", type=float, default=DEFAULT_BOARD_H_MM, help="PCB height in mm (default 40.0)")
    parser.add_argument("--max-pcb-iters", type=int, default=5, help="Max PCB DRC repair iterations")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    report = run_eda_bridge(
        params_path=args.params,
        parts_path=args.parts,
        preview_png_path=args.preview,
        report_path=args.report,
        max_repair_iters=args.max_iters,
        with_pcb=not args.skip_pcb,
        case_name=args.case_name,
        board_w_mm=args.board_w_mm,
        board_h_mm=args.board_h_mm,
        max_pcb_repair_iters=args.max_pcb_iters,
    )
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
