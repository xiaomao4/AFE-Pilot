"""PCB High-Z Node Parasitic Extraction & ngspice-47 Post-Layout Verification Engine (Phase 7A).

Extracts trace & pad ground parasitic capacitances from `pcb_layout_meta.json` using
transparent IPC-2141 / Wadell microstrip + parallel-plate/fringing formulas, injects them
into real `ngspice-47` netlists (`standard_afe` and `tia_afe`), detects post-layout
peaking or cutoff drift, and runs closed-loop automatic compensation & layout advice.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

from engine.calc_afe import DEFAULT_PARTS_PATH, PROJECT_ROOT, load_parts_catalog
from engine.netlist_gen import DEFAULT_MODELS_PATH, generate_netlist_text
from engine.run_sim import ERROR_PATTERNS, resolve_ngspice, run_spice_simulation

DEFAULT_PCB_META_PATH = PROJECT_ROOT / "outputs" / "afe_mcp6002_5v_g50_fc1k" / "visual" / "pcb_layout_meta.json"
DEFAULT_PARAMS_PATH = PROJECT_ROOT / "outputs" / "circuit_params.json"
DEFAULT_OUT_JSON = PROJECT_ROOT / "outputs" / "post_layout_parasitic_report.json"
DEFAULT_OUT_PNG = PROJECT_ROOT / "outputs" / "post_layout_parasitic_bode.png"

EPS0_PF_PER_MM = 8.854187817e-3  # vacuum permittivity in pF/mm
C0_M_PER_S = 2.99792458e8

# Standard fine C0G/NP0 0805/0603 compensation capacitance series (1 pF .. 100 pF)
STANDARD_C0G_COMP_PF = [
    1.0, 1.2, 1.5, 1.8, 2.2, 2.7, 3.3, 3.9, 4.7, 5.6, 6.8, 8.2,
    10.0, 12.0, 15.0, 18.0, 22.0, 27.0, 33.0, 39.0, 47.0, 56.0, 68.0, 82.0, 100.0,
]


@dataclass(frozen=True)
class StackupConfig:
    """Physical PCB stackup parameters for transparent parasitic capacitance estimation."""

    name: str = "jlcpcb_2layer_1p6mm"
    er: float = 4.4
    dielectric_h_mm: float = 1.60
    trace_w_mm: float = 0.254  # 10 mil standard signal trace
    bottom_gnd_pour: bool = True
    top_gnd_pour: bool = False
    routing_detour_factor: float = 1.0
    via_cap_pf: float = 0.45


STACKUP_PRESETS: dict[str, StackupConfig] = {
    "jlcpcb_2layer_1p6mm": StackupConfig(
        name="jlcpcb_2layer_1p6mm",
        er=4.4,
        dielectric_h_mm=1.60,
        trace_w_mm=0.254,
        bottom_gnd_pour=True,
        top_gnd_pour=False,
        routing_detour_factor=1.0,
        via_cap_pf=0.45,
    ),
    "jlcpcb_4layer_7628": StackupConfig(
        name="jlcpcb_4layer_7628",
        er=4.4,
        dielectric_h_mm=0.21,
        trace_w_mm=0.254,
        bottom_gnd_pour=True,
        top_gnd_pour=True,
        routing_detour_factor=1.15,
        via_cap_pf=0.65,
    ),
}


def compute_microstrip_c_pf_per_mm(stackup: StackupConfig) -> dict[str, float]:
    """Compute microstrip trace-to-GND capacitance per mm using IPC-2141 / Hammerstad formulas."""
    w = max(stackup.trace_w_mm, 0.05)
    h = max(stackup.dielectric_h_mm, 0.05)
    er = stackup.er
    ratio = w / h

    eps_eff = 0.5 * (er + 1.0) + 0.5 * (er - 1.0) * ((1.0 + 12.0 * h / w) ** -0.5)
    if ratio <= 1.0:
        z0 = (60.0 / math.sqrt(eps_eff)) * math.log(8.0 * h / w + 0.25 * ratio)
    else:
        z0 = (120.0 * math.pi / math.sqrt(eps_eff)) / (
            ratio + 1.393 + 0.667 * math.log(ratio + 1.444)
        )
    # C' = sqrt(eps_eff) / (c0 * Z0) [F/m] -> * 1e9 [pF/mm]
    c_microstrip_pf_per_mm = (math.sqrt(eps_eff) / (C0_M_PER_S * z0)) * 1e9
    if not stackup.bottom_gnd_pour:
        c_microstrip_pf_per_mm *= 0.35

    # Coplanar top-layer ground pour edge coupling (assuming standard 10 mil / 0.254 mm clearance)
    c_cpw_pf_per_mm = 0.048 * (er / 4.4) if stackup.top_gnd_pour else 0.0
    total_pf_per_mm = c_microstrip_pf_per_mm + c_cpw_pf_per_mm
    return {
        "eps_eff": round(eps_eff, 4),
        "z0_ohm": round(z0, 2),
        "c_microstrip_pf_per_mm": round(c_microstrip_pf_per_mm, 5),
        "c_cpw_pf_per_mm": round(c_cpw_pf_per_mm, 5),
        "c_total_pf_per_mm": round(total_pf_per_mm, 5),
    }


def _estimate_pad_cap_pf(footprint: str, layer: int, stackup: StackupConfig) -> float:
    """Estimate single pad-to-GND capacitance (parallel-plate + 1.35x fringing, or TH barrel)."""
    fp = str(footprint or "").upper()
    h = max(stackup.dielectric_h_mm, 0.05)
    fringe = 1.35 if stackup.bottom_gnd_pour else 0.45

    if "HDR" in fp or "TH" in fp or layer == 12:
        # Through-hole pad + plated barrel capacitance
        return round(0.85 if h >= 1.0 else 1.45, 4)
    if "0805" in fp:
        area_mm2 = 1.2 * 1.4
    elif "0603" in fp:
        area_mm2 = 0.9 * 1.0
    elif "SOIC" in fp or "SOP" in fp:
        area_mm2 = 0.6 * 1.6
    elif "SOT" in fp:
        area_mm2 = 0.6 * 1.1
    elif "TP" in fp or "5015" in fp:
        area_mm2 = 2.0 * 3.0
    else:
        area_mm2 = 1.1 * 1.2

    c_pp = EPS0_PF_PER_MM * stackup.er * area_mm2 / h * fringe
    return round(c_pp, 4)


def _prim_mst_lengths(points: list[tuple[float, float]]) -> tuple[float, float]:
    """Compute Prim Minimum Spanning Tree total Euclidean and Manhattan trace lengths (mm)."""
    n = len(points)
    if n <= 1:
        return 0.0, 0.0
    visited = [False] * n
    visited[0] = True
    total_euclid = 0.0
    total_manhattan = 0.0
    for _ in range(n - 1):
        best_d = float("inf")
        best_m = 0.0
        best_j = -1
        for i in range(n):
            if not visited[i]:
                continue
            xi, yi = points[i]
            for j in range(n):
                if visited[j]:
                    continue
                xj, yj = points[j]
                d = math.hypot(xi - xj, yi - yj)
                if d < best_d:
                    best_d = d
                    best_m = abs(xi - xj) + abs(yi - yj)
                    best_j = j
        visited[best_j] = True
        total_euclid += best_d
        total_manhattan += best_m
    return total_euclid, total_manhattan


def extract_net_parasitics(
    pcb_meta: dict[str, Any],
    *,
    target_nets: list[str] | None = None,
    stackup: StackupConfig | None = None,
    extra_stubs_pf: dict[str, float] | None = None,
    via_counts: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Extract trace lengths, pad counts, and ground parasitic capacitances from `pcb_layout_meta`."""
    board = pcb_meta.get("board") or {}
    if stackup is None:
        layers = int(board.get("layers", 2))
        st = STACKUP_PRESETS["jlcpcb_4layer_7628"] if layers >= 4 else STACKUP_PRESETS["jlcpcb_2layer_1p6mm"]
        if "bottom_gnd_pour" in board:
            st = StackupConfig(
                name=st.name,
                er=st.er,
                dielectric_h_mm=st.dielectric_h_mm,
                trace_w_mm=st.trace_w_mm,
                bottom_gnd_pour=bool(board["bottom_gnd_pour"]),
                top_gnd_pour=st.top_gnd_pour,
                routing_detour_factor=st.routing_detour_factor,
                via_cap_pf=st.via_cap_pf,
            )
    else:
        st = stackup

    trace_phys = compute_microstrip_c_pf_per_mm(st)
    c_per_mm = trace_phys["c_total_pf_per_mm"]

    # Collect pads grouped by uppercase net name
    net_pads: dict[str, list[dict[str, Any]]] = {}
    for comp in pcb_meta.get("components") or []:
        des = str(comp.get("designator", ""))
        fp = str(comp.get("footprint", ""))
        for pad in comp.get("pads") or []:
            net = str(pad.get("net") or "").strip().upper()
            if not net:
                continue
            net_pads.setdefault(net, []).append(
                {
                    "designator": des,
                    "pad_number": str(pad.get("pad_number", "")),
                    "footprint": fp,
                    "layer": int(pad.get("layer", comp.get("layer", 1))),
                    "x_mm": float(pad.get("x_mm", comp.get("x_mm", 0.0))),
                    "y_mm": float(pad.get("y_mm", comp.get("y_mm", 0.0))),
                }
            )

    selected = [n.upper() for n in target_nets] if target_nets else sorted(net_pads.keys())
    stubs = {k.upper(): float(v) for k, v in (extra_stubs_pf or {}).items()}
    vias = {k.upper(): int(v) for k, v in (via_counts or {}).items()}

    nodes_out: dict[str, dict[str, Any]] = {}
    for net in selected:
        pads = net_pads.get(net) or []
        if not pads:
            continue
        pts = [(p["x_mm"], p["y_mm"]) for p in pads]
        l_euc, l_man = _prim_mst_lengths(pts)
        l_eff = l_man * st.routing_detour_factor
        c_trace = l_eff * c_per_mm
        c_pads = sum(_estimate_pad_cap_pf(p["footprint"], p["layer"], st) for p in pads)
        n_v = vias.get(net, 0)
        c_vias = n_v * st.via_cap_pf
        c_stub = stubs.get(net, 0.0)
        c_total = c_trace + c_pads + c_vias + c_stub
        nodes_out[net] = {
            "net": net,
            "pad_count": len(pads),
            "connected_pins": [f"{p['designator']}.{p['pad_number']}" for p in pads],
            "mst_euclidean_mm": round(l_euc, 3),
            "mst_manhattan_mm": round(l_man, 3),
            "effective_trace_mm": round(l_eff, 3),
            "via_count": n_v,
            "c_trace_pf": round(c_trace, 4),
            "c_pads_pf": round(c_pads, 4),
            "c_vias_pf": round(c_vias, 4),
            "c_stub_pf": round(c_stub, 4),
            "c_par_total_pf": round(c_total, 4),
        }

    return {
        "stackup": asdict(st),
        "physics_assumptions": {
            "model": "IPC-2141 / Hammerstad microstrip + parallel-plate fringing pad capacitance",
            **trace_phys,
        },
        "nodes": nodes_out,
    }


def _inject_standard_afe_parasitics(cir_text: str, c_par_map_pf: dict[str, float]) -> str:
    """Inject grounded parasitic capacitors into a standard_afe SPICE netlist before .options."""
    net_to_spice_node = {
        "S1_INN": "s1_inn",
        "S1_INP": "s1_inp",
        "SK_MID": "sk_mid",
        "S2_INP": "s2_inp",
        "S1_OUT": "s1_out",
        "VOUT": "out",
    }
    inj_lines = ["* --- Back-Annotated PCB High-Z Node Ground Parasitic Capacitances ---"]
    for net, cpf in c_par_map_pf.items():
        node = net_to_spice_node.get(net.upper())
        if node and cpf > 0.0:
            inj_lines.append(f"C_par_{node} {node} 0 {cpf:.6g}p")
    block = "\n".join(inj_lines) + "\n\n"
    anchor = "* --- Simulation Options ---"
    if anchor in cir_text:
        return cir_text.replace(anchor, block + anchor, 1)
    return cir_text.replace(".control", block + ".control", 1)


def _compute_ac_peaking_db_from_db(freqs: np.ndarray, mag_db: np.ndarray, f_ref_hz: float) -> tuple[float, float]:
    idx_ref = int(np.argmin(np.abs(freqs - f_ref_hz)))
    ref_db = float(mag_db[idx_ref])
    mask = freqs >= f_ref_hz * 0.5
    f_m, m_m = freqs[mask], mag_db[mask]
    idx_max = int(np.argmax(m_m))
    peaking_db = float(m_m[idx_max] - ref_db)
    return round(max(0.0, peaking_db), 4), round(float(f_m[idx_max]), 2)


def run_standard_afe_post_layout(
    pcb_meta: dict[str, Any],
    params: dict[str, Any],
    *,
    stackup: StackupConfig | None = None,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Run Pre-Layout vs Post-Layout real ngspice-47 verification on `standard_afe`."""
    sensitive_nets = ["S1_INN", "S1_INP", "SK_MID", "S2_INP"]
    extraction = extract_net_parasitics(pcb_meta, target_nets=sensitive_nets, stackup=stackup)
    c_map = {net: info["c_par_total_pf"] for net, info in extraction["nodes"].items()}

    f_test = float(params["spec"]["f_test_hz"])
    pre_cir = generate_netlist_text(params, models_lib_path=DEFAULT_MODELS_PATH, include_noise=False)
    post_cir = _inject_standard_afe_parasitics(pre_cir, c_map)

    tmp_ctx = tempfile.TemporaryDirectory(prefix="afe_par_std_") if work_dir is None else None
    wdir = Path(tmp_ctx.name) if tmp_ctx is not None else Path(work_dir)
    wdir.mkdir(parents=True, exist_ok=True)
    try:
        pre_dir = wdir / "pre_layout"
        post_dir = wdir / "post_layout"
        pre_dir.mkdir(parents=True, exist_ok=True)
        post_dir.mkdir(parents=True, exist_ok=True)

        pre_path = pre_dir / "pre_layout.cir"
        post_path = post_dir / "post_layout.cir"
        pre_path.write_text(pre_cir, encoding="utf-8")
        post_path.write_text(post_cir, encoding="utf-8")

        sim_pre = run_spice_simulation(pre_path, f_ref_hz=f_test, f_test_hz=f_test)
        sim_post = run_spice_simulation(post_path, f_ref_hz=f_test, f_test_hz=f_test)

        pk_pre_db, fpk_pre = _compute_ac_peaking_db_from_db(sim_pre.ac_wave["freq_hz"], sim_pre.ac_wave["mag_out_db"], f_test)
        pk_post_db, fpk_post = _compute_ac_peaking_db_from_db(sim_post.ac_wave["freq_hz"], sim_post.ac_wave["mag_out_db"], f_test)

        fc_pre = float(sim_pre.ac.get("f_3db_interp_hz") or sim_pre.ac.get("f_3db_hz") or 0.0)
        fc_post = float(sim_post.ac.get("f_3db_interp_hz") or sim_post.ac.get("f_3db_hz") or 0.0)
        delta_fc_pct = (fc_post - fc_pre) / max(fc_pre, 1e-9) * 100.0
        gain_pre = float(sim_pre.ac.get("gain_out_pb_db_dat") or sim_pre.ac.get("gain_out_pb_db") or 0.0)
        gain_post = float(sim_post.ac.get("gain_out_pb_db_dat") or sim_post.ac.get("gain_out_pb_db") or 0.0)
        vpp_pre = float(sim_pre.tran.get("vout_pp_dat") or sim_pre.tran.get("vout_pp") or 0.0)
        vpp_post = float(sim_post.tran.get("vout_pp_dat") or sim_post.tran.get("vout_pp") or 0.0)

        alert = (abs(delta_fc_pct) > 2.0) or (pk_post_db > 1.5)
        return {
            "topology": "standard_afe",
            "extraction": extraction,
            "pre_layout": {
                "gain_pb_db": round(gain_pre, 4),
                "fc_hz": round(fc_pre, 3),
                "peaking_db": pk_pre_db,
                "f_peak_hz": fpk_pre,
                "vout_pp_v": round(vpp_pre, 4),
            },
            "post_layout": {
                "gain_pb_db": round(gain_post, 4),
                "fc_hz": round(fc_post, 3),
                "peaking_db": pk_post_db,
                "f_peak_hz": fpk_post,
                "vout_pp_v": round(vpp_post, 4),
            },
            "deltas": {
                "delta_gain_db": round(gain_post - gain_pre, 4),
                "delta_fc_hz": round(fc_post - fc_pre, 3),
                "delta_fc_pct": round(delta_fc_pct, 4),
                "delta_peaking_db": round(pk_post_db - pk_pre_db, 4),
            },
            "post_layout_alert": alert,
            "status": "PASS" if not alert else "ALERT_NEEDS_COMPENSATION",
            "verdict_note": (
                f"Real 50x40mm 2-layer board parasitics (S1_INN={c_map.get('S1_INN', 0):.2f}pF, "
                f"S2_INP={c_map.get('S2_INP', 0):.2f}pF) shift fc by {delta_fc_pct:+.3f}% "
                f"({fc_pre:.2f} -> {fc_post:.2f} Hz), peaking={pk_post_db:.3f} dB."
            ),
        }
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


def build_default_tia_unoptimized_pcb_meta() -> dict[str, Any]:
    """Build a realistic unoptimized TIA PCB layout where photodiode header sits far from op-amp U1."""
    return {
        "board": {"width_mm": 60, "height_mm": 40, "layers": 4, "bottom_gnd_pour": True},
        "components": [
            {
                "designator": "J_PD",
                "footprint": "HDR-TH_2P-P2.54-V-M",
                "layer": 1,
                "x_mm": 5.0,
                "y_mm": 32.0,
                "pads": [
                    {"pad_number": "1", "net": "SUM_N", "layer": 12, "x_mm": 5.0, "y_mm": 32.0},
                    {"pad_number": "2", "net": "GND", "layer": 12, "x_mm": 5.0, "y_mm": 29.46},
                ],
            },
            {
                "designator": "R_F",
                "footprint": "R0805",
                "layer": 1,
                "x_mm": 44.0,
                "y_mm": 12.0,
                "pads": [
                    {"pad_number": "1", "net": "SUM_N", "layer": 1, "x_mm": 43.0, "y_mm": 12.0},
                    {"pad_number": "2", "net": "VOUT", "layer": 1, "x_mm": 45.0, "y_mm": 12.0},
                ],
            },
            {
                "designator": "C_F",
                "footprint": "C0805",
                "layer": 1,
                "x_mm": 44.0,
                "y_mm": 6.0,
                "pads": [
                    {"pad_number": "1", "net": "SUM_N", "layer": 1, "x_mm": 43.0, "y_mm": 6.0},
                    {"pad_number": "2", "net": "VOUT", "layer": 1, "x_mm": 45.0, "y_mm": 6.0},
                ],
            },
            {
                "designator": "U1",
                "footprint": "SOIC-8_L4.9-W3.9-P1.27-LS6.0-BL",
                "layer": 1,
                "x_mm": 38.0,
                "y_mm": 20.0,
                "pads": [
                    {"pad_number": "2", "net": "SUM_N", "layer": 1, "x_mm": 37.365, "y_mm": 17.4},
                    {"pad_number": "1", "net": "VOUT", "layer": 1, "x_mm": 36.095, "y_mm": 17.4},
                ],
            },
        ],
    }


def _run_tia_ngspice_single(
    *,
    opamp_subckt: str,
    vcc_v: float,
    vbias_v: float,
    rf_ohm: float,
    cf_f: float,
    c_pd_f: float,
    c_amp_in_f: float,
    c_par_f: float,
    iin_max_a: float,
    work_dir: Path,
    tag: str,
) -> dict[str, Any]:
    """Run a single real ngspice-47 .ac + step .tran simulation for a TIA configuration."""
    work_dir.mkdir(parents=True, exist_ok=True)
    lib_posix = DEFAULT_MODELS_PATH.resolve().as_posix()
    ac_name = f"ac_{tag}.dat"
    tr_name = f"tran_{tag}.dat"
    cir_path = work_dir / f"tia_{tag}.cir"

    c_par_line = f"C_par_pcb sum_n 0 {c_par_f:.6e}" if c_par_f > 0.0 else "* No PCB parasitic"
    # Step input (1uA -> 10uA, 50ns rise) to expose real time-domain ringing/overshoot
    i_base = max(1e-6, 0.1 * iin_max_a)
    i_hi = max(5e-6, 0.6 * iin_max_a)
    cir_text = "\n".join(
        [
            f"* Phase 7A TIA Post-Layout Sim ({tag})",
            f'.include "{lib_posix}"',
            f"VCC vcc 0 DC {vcc_v}",
            f"Vbias vbias 0 DC {vbias_v}",
            f"I_pd sum_n 0 DC {i_base:.6g} AC 1 PULSE({i_base:.6g} {i_hi:.6g} 10u 50n 50n 30u 60u)",
            f"C_pd sum_n 0 {c_pd_f:.6e}",
            f"C_amp_in sum_n 0 {c_amp_in_f:.6e}",
            c_par_line,
            "R_shunt sum_n vbias 100Meg",
            f"XTIA vbias sum_n vcc 0 out {opamp_subckt}",
            f"R_f out sum_n {rf_ohm:.6g}",
            f"C_f out sum_n {cf_f:.6e}",
            "R_load out vbias 100k",
            ".control",
            "set noaskquit",
            "set wr_vecnames",
            "set wr_singlescale",
            "ac dec 80 100 20Meg",
            f"wrdata {ac_name} vm(out) vp(out)",
            "tran 50n 35u 8u",
            f"wrdata {tr_name} v(out)",
            "quit 0",
            ".endc",
            ".end",
            "",
        ]
    )
    cir_path.write_text(cir_text, encoding="utf-8")

    proc = subprocess.run(
        [resolve_ngspice(), "-b", cir_path.name],
        cwd=str(work_dir),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30.0,
    )
    combined = proc.stdout + "\n" + proc.stderr
    if proc.returncode != 0:
        raise RuntimeError(f"ngspice failed for TIA {tag}: rc={proc.returncode}\n{combined[-800:]}")
    for pat in ERROR_PATTERNS:
        if pat.search(combined):
            raise RuntimeError(f"ngspice error signature {pat.pattern} in TIA {tag}:\n{combined[-800:]}")

    ac_arr = np.loadtxt(work_dir / ac_name, skiprows=1)
    freqs = ac_arr[:, 0]
    zt_ohm = ac_arr[:, 1]
    zt_low = float(zt_ohm[0])
    zt_db = 20.0 * np.log10(np.maximum(zt_ohm, 1e-12))
    zt_low_db = float(zt_db[0])
    idx_pk = int(np.argmax(zt_ohm))
    peaking_db = max(0.0, float(zt_db[idx_pk] - zt_low_db))
    f_peak_hz = float(freqs[idx_pk])

    target_3db = zt_low / math.sqrt(2.0)
    below = np.where(zt_ohm <= target_3db)[0]
    if len(below) > 0 and below[0] > 0:
        i1 = int(below[0])
        f0, f1 = float(freqs[i1 - 1]), float(freqs[i1])
        m0, m1 = float(zt_ohm[i1 - 1]), float(zt_ohm[i1])
        frac = (m0 - target_3db) / max(m0 - m1, 1e-12)
        fc_hz = f0 * ((f1 / f0) ** frac)
    else:
        fc_hz = float(freqs[-1])

    tr_arr = np.loadtxt(work_dir / tr_name, skiprows=1)
    t_s = tr_arr[:, 0]
    vout_t = tr_arr[:, 1]
    v_init = float(np.median(vout_t[t_s < 9.8e-6]))
    v_steady = float(np.median(vout_t[t_s > 28e-6]))
    step_amp = max(abs(v_steady - v_init), 1e-6)
    overshoot_pct = max(0.0, (float(np.max(vout_t)) - v_steady) / step_amp * 100.0)

    return {
        "cf_pf": round(cf_f * 1e12, 3),
        "c_par_pf": round(c_par_f * 1e12, 3),
        "zt_low_ohm": round(zt_low, 2),
        "zt_low_db_ohm": round(zt_low_db, 3),
        "peaking_db": round(peaking_db, 3),
        "f_peak_hz": round(f_peak_hz, 2),
        "fc_3db_hz": round(fc_hz, 2),
        "step_overshoot_pct": round(overshoot_pct, 2),
        "ac_curve": {"freq_hz": freqs.tolist(), "zt_db_ohm": zt_db.tolist()},
    }


def _snap_c0g_pf_up(target_pf: float) -> float:
    for val in STANDARD_C0G_COMP_PF:
        if val >= target_pf - 1e-9:
            return val
    return round(target_pf, 1)


def run_tia_post_layout_self_heal(
    *,
    pcb_meta: dict[str, Any] | None = None,
    stackup: StackupConfig | None = None,
    opamp_name: str = "OPA2376",
    rf_ohm: float = 100_000.0,
    c_pd_pf: float = 15.0,
    vcc_v: float = 5.0,
    vbias_v: float = 0.25,
    iin_max_a: float = 20e-6,
    peaking_alert_db: float = 1.5,
    extra_stub_pf: float = 12.0,
    via_count: int = 4,
    auto_compensate: bool = True,
    work_dir: Path | None = None,
    parts_path: Path = DEFAULT_PARTS_PATH,
) -> dict[str, Any]:
    """Run Pre-Layout -> Post-Layout Peaking Detection -> Auto-Compensated TIA closed loop in ngspice-47."""
    catalog = load_parts_catalog(parts_path)
    op_cfg = catalog["opamps"][opamp_name]
    gbw_hz = float(op_cfg["gbw_hz"])
    subckt = op_cfg["spice_subckt"]
    c_amp_pf = 5.0

    meta = pcb_meta if pcb_meta is not None else build_default_tia_unoptimized_pcb_meta()
    st = stackup if stackup is not None else STACKUP_PRESETS["jlcpcb_4layer_7628"]
    extraction = extract_net_parasitics(
        meta,
        target_nets=["SUM_N"],
        stackup=st,
        extra_stubs_pf={"SUM_N": extra_stub_pf},
        via_counts={"SUM_N": via_count},
    )
    sum_node = extraction["nodes"]["SUM_N"]
    c_par_pf = float(sum_node["c_par_total_pf"])

    # Stage 1: Tight pre-layout Butterworth compensation for C_in_pre = C_pd + C_amp
    c_in_pre_f = (c_pd_pf + c_amp_pf) * 1e-12
    cf_pre_th_f = (1.0 + math.sqrt(1.0 + 8.0 * math.pi * rf_ohm * c_in_pre_f * gbw_hz)) / (
        4.0 * math.pi * rf_ohm * gbw_hz
    )
    cf_pre_pf = _snap_c0g_pf_up(cf_pre_th_f * 1e12)

    tmp_ctx = tempfile.TemporaryDirectory(prefix="afe_par_tia_") if work_dir is None else None
    wdir = Path(tmp_ctx.name) if tmp_ctx is not None else Path(work_dir)
    wdir.mkdir(parents=True, exist_ok=True)
    try:
        pre_res = _run_tia_ngspice_single(
            opamp_subckt=subckt,
            vcc_v=vcc_v,
            vbias_v=vbias_v,
            rf_ohm=rf_ohm,
            cf_f=cf_pre_pf * 1e-12,
            c_pd_f=c_pd_pf * 1e-12,
            c_amp_in_f=c_amp_pf * 1e-12,
            c_par_f=0.0,
            iin_max_a=iin_max_a,
            work_dir=wdir,
            tag="pre",
        )
        post_res = _run_tia_ngspice_single(
            opamp_subckt=subckt,
            vcc_v=vcc_v,
            vbias_v=vbias_v,
            rf_ohm=rf_ohm,
            cf_f=cf_pre_pf * 1e-12,
            c_pd_f=c_pd_pf * 1e-12,
            c_amp_in_f=c_amp_pf * 1e-12,
            c_par_f=c_par_pf * 1e-12,
            iin_max_a=iin_max_a,
            work_dir=wdir,
            tag="post",
        )

        peaking_alert = post_res["peaking_db"] > peaking_alert_db

        # Layout-level allowable parasitic & max trace length back-calculation
        # At damping zeta_min = 0.65 (peaking ~0.5 dB): C_in_max = 2*pi*GBW*Rf*Cf^2 / (4*0.65^2) - Cf
        cf_pre_f = cf_pre_pf * 1e-12
        c_in_max_f = (2.0 * math.pi * gbw_hz * rf_ohm * (cf_pre_f ** 2)) / (4.0 * 0.65 * 0.65) - cf_pre_f
        c_par_budget_pf = max(1.0, c_in_max_f * 1e12 - (c_pd_pf + c_amp_pf))
        c_per_mm = float(extraction["physics_assumptions"]["c_total_pf_per_mm"])
        max_trace_mm = max(2.0, (c_par_budget_pf - float(sum_node["c_pads_pf"])) / max(c_per_mm, 1e-4))

        comp_res: dict[str, Any] | None = None
        cf_comp_pf: float | None = None
        healed = not peaking_alert

        if auto_compensate and peaking_alert:
            c_in_post_f = (c_pd_pf + c_amp_pf + c_par_pf) * 1e-12
            # Add 15% safety margin on Butterworth Cf to account for secondary pole phase lag
            cf_comp_th_f = 1.15 * (
                (1.0 + math.sqrt(1.0 + 8.0 * math.pi * rf_ohm * c_in_post_f * gbw_hz))
                / (4.0 * math.pi * rf_ohm * gbw_hz)
            )
            cf_comp_pf = _snap_c0g_pf_up(cf_comp_th_f * 1e12)
            # Iterate upward along standard C0G series if peaking still exceeds threshold
            for idx_step in range(5):
                comp_res = _run_tia_ngspice_single(
                    opamp_subckt=subckt,
                    vcc_v=vcc_v,
                    vbias_v=vbias_v,
                    rf_ohm=rf_ohm,
                    cf_f=cf_comp_pf * 1e-12,
                    c_pd_f=c_pd_pf * 1e-12,
                    c_amp_in_f=c_amp_pf * 1e-12,
                    c_par_f=c_par_pf * 1e-12,
                    iin_max_a=iin_max_a,
                    work_dir=wdir,
                    tag=f"comp_{idx_step}",
                )
                if comp_res["peaking_db"] <= peaking_alert_db:
                    healed = True
                    break
                # Pick next larger standard C0G value
                nxt = [v for v in STANDARD_C0G_COMP_PF if v > cf_comp_pf + 1e-9]
                if not nxt:
                    break
                cf_comp_pf = nxt[0]

        return {
            "topology": "tia_afe",
            "opamp": opamp_name,
            "rf_ohm": rf_ohm,
            "c_pd_pf": c_pd_pf,
            "c_amp_in_pf": c_amp_pf,
            "peaking_alert_threshold_db": peaking_alert_db,
            "extraction": extraction,
            "pre_layout": pre_res,
            "post_layout": post_res,
            "compensated": comp_res,
            "peaking_alert_triggered": peaking_alert,
            "self_heal_status": "HEALED" if (peaking_alert and healed) else ("PASS_NO_HEAL_NEEDED" if not peaking_alert else "UNHEALED"),
            "mitigation_recommendations": {
                "circuit_compensation": (
                    f"Upgrade feedback compensation C_f from {cf_pre_pf:g} pF to {cf_comp_pf:g} pF (0805 C0G/NP0) "
                    f"to absorb {c_par_pf:.2f} pF PCB parasitic on SUM_N; peaking drops from "
                    f"{post_res['peaking_db']:.2f} dB -> {comp_res['peaking_db']:.2f} dB."
                    if comp_res is not None
                    else "Pre-layout C_f already keeps post-layout peaking within limit."
                ),
                "layout_optimization": (
                    f"Alternatively keep C_f={cf_pre_pf:g} pF and shorten SUM_N trace from "
                    f"{sum_node['effective_trace_mm']:.1f} mm to <= {max_trace_mm:.1f} mm "
                    f"(total C_par <= {c_par_budget_pf:.1f} pF) with GND plane void beneath SUM_N pads."
                ),
                "max_allowed_c_par_pf": round(c_par_budget_pf, 2),
                "max_recommended_trace_mm": round(max_trace_mm, 1),
            },
        }
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


def plot_post_layout_parasitic_bode(
    report: dict[str, Any],
    *,
    out_png: Path = DEFAULT_OUT_PNG,
) -> Path:
    """Render clean, overlap-free dual-panel Post-Layout Parasitic Bode & Node Extraction chart."""
    tia = report["tia_post_layout"]
    std = report.get("standard_afe_post_layout")

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(13.6, 5.4), dpi=200)
    fig.patch.set_facecolor("#F8FAFC")

    # Left Panel: TIA 3-curve Bode comparison (Pre-Layout vs Post-Layout Alert vs Auto-Compensated)
    pre = tia["pre_layout"]
    post = tia["post_layout"]
    comp = tia.get("compensated")

    f_pre = np.array(pre["ac_curve"]["freq_hz"])
    m_pre = np.array(pre["ac_curve"]["zt_db_ohm"])
    f_post = np.array(post["ac_curve"]["freq_hz"])
    m_post = np.array(post["ac_curve"]["zt_db_ohm"])

    ax1.set_facecolor("#FFFFFF")
    ax1.semilogx(
        f_pre, m_pre, color="#2563EB", lw=2.1, linestyle="--",
        label=f"Pre-Layout Ideal (Cf={pre['cf_pf']:g}pF, Peak={pre['peaking_db']:.2f} dB)",
    )
    ax1.semilogx(
        f_post, m_post, color="#DC2626", lw=2.3,
        label=f"Post-Layout +C_par={post['c_par_pf']:.1f}pF (ALERT: Peak={post['peaking_db']:.2f} dB)",
    )
    if comp is not None:
        f_cmp = np.array(comp["ac_curve"]["freq_hz"])
        m_cmp = np.array(comp["ac_curve"]["zt_db_ohm"])
        ax1.semilogx(
            f_cmp, m_cmp, color="#059669", lw=2.4,
            label=f"Auto-Compensated (Cf={comp['cf_pf']:g}pF, Peak={comp['peaking_db']:.2f} dB)",
        )

    # Annotate post-layout peaking spike cleanly without colliding with legend
    pk_y = post["zt_low_db_ohm"] + post["peaking_db"]
    ax1.scatter([post["f_peak_hz"]], [pk_y], color="#DC2626", s=65, zorder=6, edgecolor="#111827")
    ax1.annotate(
        f"PCB Parasitic Peaking\n+{post['peaking_db']:.2f} dB @ {post['f_peak_hz']/1e3:.0f} kHz\n"
        f"(Overshoot={post['step_overshoot_pct']:.1f}%)",
        xy=(post["f_peak_hz"], pk_y),
        xytext=(post["f_peak_hz"] * 0.035, pk_y + 2.8),
        fontsize=8.4,
        fontweight="bold",
        color="#B91C1C",
        bbox=dict(boxstyle="round,pad=0.3", facecolor="#FEF2F2", edgecolor="#DC2626", alpha=0.95),
        arrowprops=dict(arrowstyle="->", color="#DC2626", lw=1.2, connectionstyle="arc3,rad=-0.12"),
        zorder=7,
    )
    if comp is not None:
        ax1.annotate(
            f"Healed: Cf={comp['cf_pf']:g}pF C0G\nPeak={comp['peaking_db']:.2f} dB, fc={comp['fc_3db_hz']/1e3:.0f} kHz",
            xy=(comp["fc_3db_hz"], comp["zt_low_db_ohm"] - 3.0),
            xytext=(comp["fc_3db_hz"] * 0.025, comp["zt_low_db_ohm"] - 14.0),
            fontsize=8.4,
            fontweight="bold",
            color="#047857",
            bbox=dict(boxstyle="round,pad=0.3", facecolor="#ECFDF5", edgecolor="#059669", alpha=0.95),
            arrowprops=dict(arrowstyle="->", color="#059669", lw=1.2, connectionstyle="arc3,rad=0.12"),
            zorder=7,
        )

    ax1.set_title("TIA High-Z SUM_N Post-Layout Bode & Auto-Healing (ngspice-47)", fontsize=11, fontweight="bold", pad=10)
    ax1.set_xlabel("Frequency (Hz)", fontsize=9.8)
    ax1.set_ylabel("Transimpedance Gain |Zt| (dBΩ)", fontsize=9.8)
    ax1.set_xlim(1e3, 1e7)
    ax1.set_ylim(post["zt_low_db_ohm"] - 28.0, pk_y + 10.5)
    ax1.grid(True, which="both", linestyle="--", alpha=0.35)
    ax1.legend(loc="lower left", fontsize=8.0, framealpha=0.94)

    # Right Panel: Standard AFE Real 50x40mm PCB High-Z Node Extracted Parasitics
    ax2.set_facecolor("#FFFFFF")
    if std is not None and std["extraction"]["nodes"]:
        nodes = std["extraction"]["nodes"]
        names = list(nodes.keys())
        c_tr = [nodes[k]["c_trace_pf"] for k in names]
        c_pd = [nodes[k]["c_pads_pf"] for k in names]
        lens = [nodes[k]["effective_trace_mm"] for k in names]
        x = np.arange(len(names))
        ax2.bar(x, c_tr, width=0.52, color="#3B82F6", label="Microstrip Trace C_trace (pF)")
        ax2.bar(x, c_pd, width=0.52, bottom=c_tr, color="#F59E0B", label="SMD Pad Fringe C_pads (pF)")
        max_h = max((a + b for a, b in zip(c_tr, c_pd)), default=1.0)
        for i, (ct, cp, lm) in enumerate(zip(c_tr, c_pd, lens)):
            tot = ct + cp
            ax2.text(
                i, tot + max_h * 0.04,
                f"{tot:.2f} pF\n({lm:.1f} mm)",
                ha="center", va="bottom", fontsize=8.5, fontweight="bold", color="#1E293B",
            )
        ax2.set_xticks(x)
        ax2.set_xticklabels(names, fontsize=9.5, fontweight="bold")
        ax2.set_ylim(0, max_h * 1.62)
        ax2.set_ylabel("Extracted Ground Parasitic C_par (pF)", fontsize=9.8)
        ax2.set_title("Real 50x40mm AFE PCB High-Z Nodes (pcb_layout_meta.json)", fontsize=11, fontweight="bold", pad=10)
        ax2.grid(True, axis="y", linestyle="--", alpha=0.35)
        ax2.legend(loc="upper left", fontsize=8.3, framealpha=0.92)
        summary_txt = (
            f"Real Board Post-Layout Verification (2L 1.6mm FR4):\n"
            f"Pre-Layout fc  = {std['pre_layout']['fc_hz']:.2f} Hz\n"
            f"Post-Layout fc = {std['post_layout']['fc_hz']:.2f} Hz  "
            f"(Δfc = {std['deltas']['delta_fc_pct']:+.3f}%)\n"
            f"Post Peaking   = {std['post_layout']['peaking_db']:.3f} dB  [{std['status']}]"
        )
        ax2.text(
            0.98, 0.96, summary_txt,
            transform=ax2.transAxes, ha="right", va="top", fontsize=8.1,
            family="monospace", color="#0F172A",
            bbox=dict(boxstyle="round,pad=0.35", facecolor="#F1F5F9", edgecolor="#64748B", alpha=0.94),
        )
    else:
        ax2.text(0.5, 0.5, "Standard AFE PCB metadata not supplied", ha="center", va="center")

    fig.suptitle(
        "AFE-Pilot v2.0 Phase 7A — PCB High-Z Parasitic Back-Annotation & Closed-Loop Compensation",
        fontsize=12.0, fontweight="bold", y=0.98,
    )
    plt.tight_layout(rect=[0, 0, 1, 0.94])
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=200)
    plt.close(fig)
    return out_png


def run_full_parasitic_backannotation(
    *,
    topology: str = "both",
    pcb_meta_path: Path = DEFAULT_PCB_META_PATH,
    params_path: Path = DEFAULT_PARAMS_PATH,
    stackup_name: str = "jlcpcb_2layer_1p6mm",
    auto_compensate: bool = True,
    out_json: Path = DEFAULT_OUT_JSON,
    out_png: Path = DEFAULT_OUT_PNG,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Run full Phase 7A PCB parasitic extraction + ngspice-47 post-layout verification & plot export."""
    topo = str(topology or "both").strip().lower()
    if topo not in ("standard_afe", "tia_afe", "both"):
        raise ValueError(f"Unsupported topology {topology!r}; expected 'standard_afe', 'tia_afe', or 'both'.")
    if stackup_name not in STACKUP_PRESETS:
        raise ValueError(f"Unknown stackup {stackup_name!r}; expected one of {list(STACKUP_PRESETS.keys())}.")

    std_res: dict[str, Any] | None = None
    tia_res: dict[str, Any] | None = None

    if topo in ("standard_afe", "both"):
        pcb_meta = json.loads(pcb_meta_path.read_text(encoding="utf-8"))
        params = json.loads(params_path.read_text(encoding="utf-8"))
        std_res = run_standard_afe_post_layout(
            pcb_meta,
            params,
            stackup=STACKUP_PRESETS[stackup_name],
            work_dir=(work_dir / "std") if work_dir is not None else None,
        )

    if topo in ("tia_afe", "both"):
        tia_res = run_tia_post_layout_self_heal(
            stackup=STACKUP_PRESETS["jlcpcb_4layer_7628"],
            auto_compensate=auto_compensate,
            work_dir=(work_dir / "tia") if work_dir is not None else None,
        )

    # Strip dense AC curve arrays from JSON summary so report remains compact & clean
    def _strip_curves(d: dict[str, Any] | None) -> dict[str, Any] | None:
        if d is None:
            return None
        out = json.loads(json.dumps(d))
        for k in ("pre_layout", "post_layout", "compensated"):
            if isinstance(out.get(k), dict):
                out[k].pop("ac_curve", None)
        return out

    full_for_plot = {
        "tia_post_layout": tia_res,
        "standard_afe_post_layout": std_res,
    }
    png_written: str | None = None
    if tia_res is not None:
        plot_post_layout_parasitic_bode(full_for_plot, out_png=out_png)
        png_written = out_png.name

    report = {
        "schema_version": "1.0.0",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "topology_mode": topo,
        "standard_afe_post_layout": std_res,
        "tia_post_layout": _strip_curves(tia_res),
        "artifacts": {
            "report_json": out_json.name,
            "bode_png": png_written,
        },
    }
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="AFE-Pilot PCB High-Z Parasitic Back-Annotation Engine.")
    parser.add_argument("--topology", choices=["both", "standard_afe", "tia_afe"], default="both")
    parser.add_argument("--pcb-meta", type=Path, default=DEFAULT_PCB_META_PATH)
    parser.add_argument("--params", type=Path, default=DEFAULT_PARAMS_PATH)
    parser.add_argument("--stackup", choices=list(STACKUP_PRESETS.keys()), default="jlcpcb_2layer_1p6mm")
    parser.add_argument("--out-json", type=Path, default=DEFAULT_OUT_JSON)
    parser.add_argument("--out-png", type=Path, default=DEFAULT_OUT_PNG)
    args = parser.parse_args()

    rep = run_full_parasitic_backannotation(
        topology=args.topology,
        pcb_meta_path=args.pcb_meta,
        params_path=args.params,
        stackup_name=args.stackup,
        out_json=args.out_json,
        out_png=args.out_png,
    )
    print(json.dumps(rep, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
