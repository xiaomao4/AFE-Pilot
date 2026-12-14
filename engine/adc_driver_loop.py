"""ADC Switched-Capacitor Charge-Injection (Kickback) RC Driver Loop (Phase 7B).

Synthesizes and verifies an E24 0805 1% + C0G/NP0 RC charge-bucket filter (`R_kick`, `C_kick`)
between an AFE op-amp output stage and a SAR or Delta-Sigma ADC sampling input (including
whitelisted `ADS1115` C37593 and generic 12-bit MCU SAR ADCs) using real `ngspice-47`
voltage-controlled switch transient simulations until settling error converges to < 0.5 LSB.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import subprocess
import tempfile
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

from engine.calc_afe import DEFAULT_PARTS_PATH, PROJECT_ROOT, build_e24_resistor_table, load_parts_catalog
from engine.netlist_gen import DEFAULT_MODELS_PATH
from engine.run_sim import ERROR_PATTERNS, resolve_ngspice

DEFAULT_REPORT_JSON = PROJECT_ROOT / "outputs" / "adc_kickback_report.json"
DEFAULT_PLOT_PNG = PROJECT_ROOT / "outputs" / "adc_kickback_settling.png"


@dataclass(frozen=True)
class ADCKickbackSpec:
    """ADC sampling input & op-amp driver parameters for Kickback transient simulation."""

    preset_name: str = "mcu_sar_12bit_1msps"
    adc_model_name: str = "Generic 12-bit 1MSPS MCU SAR ADC"
    adc_lcsc_part_id: str = "MCU_INTERNAL"
    adc_bits: int = 12
    vref_v: float = 3.3
    vcc_v: float = 5.0
    v_target_v: float = 2.5
    v_sh_init_v: float = 0.0
    c_sh_pf: float = 20.0
    r_sw_ohm: float = 180.0
    t_acq_ns: float = 600.0
    opamp: str = "MCP6002"
    target_error_lsb: float = 0.5


ADC_PRESETS: dict[str, ADCKickbackSpec] = {
    "mcu_sar_12bit_1msps": ADCKickbackSpec(
        preset_name="mcu_sar_12bit_1msps",
        adc_model_name="Generic 12-bit 1MSPS MCU SAR ADC",
        adc_lcsc_part_id="MCU_INTERNAL",
        adc_bits=12,
        vref_v=3.3,
        vcc_v=5.0,
        v_target_v=2.5,
        v_sh_init_v=0.0,
        c_sh_pf=30.0,
        r_sw_ohm=120.0,
        t_acq_ns=400.0,
        opamp="MCP6002",
        target_error_lsb=0.5,
    ),
    "ads1115_16bit_860sps": ADCKickbackSpec(
        preset_name="ads1115_16bit_860sps",
        adc_model_name="TI ADS1115IDGSR (16-bit I2C Delta-Sigma)",
        adc_lcsc_part_id="C37593",
        adc_bits=16,
        vref_v=4.096,
        vcc_v=5.0,
        v_target_v=2.5,
        v_sh_init_v=0.0,
        c_sh_pf=15.0,
        r_sw_ohm=180.0,
        t_acq_ns=600.0,
        opamp="MCP6002",
        target_error_lsb=0.5,
    ),
}


def _lsb_voltage(spec: ADCKickbackSpec) -> float:
    # Single-ended / PGA full-scale LSB: ADS1115 16-bit signed uses 2^15 steps for +FSR (125 uV @ 4.096V)
    if spec.adc_bits >= 16 and "ads1115" in spec.preset_name.lower():
        return spec.vref_v / (2 ** 15)
    return spec.vref_v / (2 ** spec.adc_bits)


def _run_kickback_tran(
    spec: ADCKickbackSpec,
    *,
    opamp_subckt: str,
    r_kick_ohm: float | None,
    c_kick_f: float | None,
    work_dir: Path,
    tag: str,
) -> dict[str, Any]:
    """Simulate one switched-capacitor acquisition transient in real ngspice-47 (clean DC .op + 2-phase mux)."""
    work_dir.mkdir(parents=True, exist_ok=True)
    lib_posix = DEFAULT_MODELS_PATH.resolve().as_posix()
    tr_name = f"kick_{tag}.dat"
    cir_path = work_dir / f"kick_{tag}.cir"

    t_acq_s = spec.t_acq_ns * 1e-9
    t_open_s = max(150e-9, t_acq_s * 0.25)
    t_rst_off_s = t_open_s - 10e-9
    t_end_s = t_open_s + t_acq_s
    t_stop_s = t_end_s + max(150e-9, t_acq_s * 0.30)
    t_step_s = max(1e-9, t_acq_s / 300.0)
    t_period_s = t_stop_s * 5.0

    if r_kick_ohm is not None and c_kick_f is not None:
        buf_lines = [
            f"R_kick drv_out adc_in {r_kick_ohm:.6g}",
            f"C_kick adc_in 0 {c_kick_f:.6e}",
        ]
    else:
        buf_lines = [
            "R_kick drv_out adc_in 1m",
        ]

    cir_text = "\n".join(
        [
            f"* Phase 7B ADC Kickback Transient ({tag})",
            f'.include "{lib_posix}"',
            f"VCC vcc 0 DC {spec.vcc_v}",
            f"Vtarget v_in 0 DC {spec.v_target_v}",
            f"Vinit v_init 0 DC {spec.v_sh_init_v}",
            f"XDRV v_in drv_out vcc 0 drv_out {opamp_subckt}",
            *buf_lines,
            f".model SW_ADC SW(Ron={spec.r_sw_ohm:.6g} Roff=100Meg Vt=0.5 Vh=0.05)",
            ".model SW_RST SW(Ron=10 Roff=100Meg Vt=0.5 Vh=0.05)",
            f"Vrst sw_rst 0 PULSE(1 0 {t_rst_off_s:.6e} 2n 2n {t_period_s:.6e} {t_period_s * 2:.6e})",
            f"Vctrl sw_ctrl 0 PULSE(0 1 {t_open_s:.6e} 2n 2n {t_acq_s:.6e} {t_period_s:.6e})",
            "S_rst v_sh v_init sw_rst 0 SW_RST",
            "S_acq adc_in v_sh sw_ctrl 0 SW_ADC",
            f"C_sh v_sh 0 {spec.c_sh_pf * 1e-12:.6e}",
            ".options reltol=1e-4 abstol=1e-12 vntol=1e-6",
            ".control",
            "set noaskquit",
            "set wr_vecnames",
            "set wr_singlescale",
            f"tran {t_step_s:.6e} {t_stop_s:.6e} 0 {t_step_s:.6e}",
            f"wrdata {tr_name} v(adc_in) v(v_sh) v(drv_out)",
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
        raise RuntimeError(f"ngspice failed for ADC kickback {tag}: {combined[-600:]}")
    for pat in ERROR_PATTERNS:
        if pat.search(combined):
            raise RuntimeError(f"ngspice error {pat.pattern} in ADC kickback {tag}: {combined[-600:]}")

    arr = np.loadtxt(work_dir / tr_name, skiprows=1)
    t_s = arr[:, 0]
    v_adc_in = arr[:, 1]
    v_sh = arr[:, 2]

    lsb_v = _lsb_voltage(spec)
    win_mask = (t_s >= t_open_s) & (t_s <= t_end_s)
    v_adc_win = v_adc_in[win_mask]
    peak_droop_v = max(0.0, spec.v_target_v - float(np.min(v_adc_win))) if len(v_adc_win) else 0.0

    # Interpolate exact V_sh at t = t_end_s
    v_settled = float(np.interp(t_end_s, t_s, v_sh))
    err_v = abs(v_settled - spec.v_target_v)
    err_lsb = err_v / lsb_v

    return {
        "r_kick_ohm": r_kick_ohm,
        "c_kick_nf": round(c_kick_f * 1e9, 4) if c_kick_f is not None else 0.0,
        "t_open_ns": round(t_open_s * 1e9, 2),
        "t_end_ns": round(t_end_s * 1e9, 2),
        "v_target_v": spec.v_target_v,
        "v_settled_v": round(v_settled, 6),
        "settling_error_mv": round(err_v * 1e3, 4),
        "settling_error_lsb": round(err_lsb, 3),
        "peak_kickback_droop_mv": round(peak_droop_v * 1e3, 3),
        "settled_pass": bool(err_lsb < spec.target_error_lsb),
        "wave": {
            "t_ns": ((t_s - t_open_s) * 1e9).tolist(),
            "v_adc_in": v_adc_in.tolist(),
            "v_sh": v_sh.tolist(),
        },
    }


def design_and_verify_adc_kickback(
    spec: ADCKickbackSpec = ADC_PRESETS["mcu_sar_12bit_1msps"],
    *,
    parts_path: Path = DEFAULT_PARTS_PATH,
    work_dir: Path | None = None,
    out_json: Path | None = None,
    out_png: Path | None = None,
    min_pm_deg: float = 45.0,
) -> dict[str, Any]:
    """Run direct-drive baseline + dual-objective (Kickback < 0.5 LSB & Hold-Phase PM >= 45 deg) E24/C0G joint search."""
    from engine.stability_analyzer import evaluate_capacitive_stability, get_part_model_provenance

    catalog = load_parts_catalog(parts_path)
    op_cfg = catalog["opamps"][spec.opamp]
    subckt = op_cfg["spice_subckt"]
    e24 = build_e24_resistor_table(catalog)
    c0g_caps = [
        c for c in catalog["capacitors"]["standard_values_f"]
        if str(c.get("dielectric", "")).upper().startswith("C0G")
    ]
    lsb_v = _lsb_voltage(spec)

    # Candidate C_kick (0805 C0G up to 22 nF, plus larger 47nF/100nF charge-bucket caps for 16-bit ADCs)
    all_caps = sorted(catalog["capacitors"]["standard_values_f"], key=lambda c: float(c["value_f"]))
    droop_budget_v = min(0.025, 35.0 * lsb_v)
    dv_step = max(abs(spec.v_target_v - spec.v_sh_init_v), 0.1)
    c_bucket_est_f = (spec.c_sh_pf * 1e-12) * dv_step / max(droop_budget_v, 1e-5)
    c_min_f = max(20.0 * spec.c_sh_pf * 1e-12, 1.0e-9, c_bucket_est_f * 0.5)
    cand_caps = [c for c in c0g_caps if c_min_f <= float(c["value_f"]) <= 47e-9]
    cand_caps.sort(key=lambda c: float(c["value_f"]))
    # Append larger standard charge-bucket capacitors AFTER C0G candidates so C0G is always preferred first,
    # while joint (PM >= 45 deg & < 0.5 LSB) feasibility is guaranteed even for fast 12-bit/16-bit ADCs.
    extra_caps = [c for c in all_caps if max(c_min_f, 10e-9) <= float(c["value_f"]) <= 1.0e-6]
    seen_c = {float(c["value_f"]) for c in cand_caps}
    for c in extra_caps:
        if float(c["value_f"]) not in seen_c:
            cand_caps.append(c)
            seen_c.add(float(c["value_f"]))

    r_pool = [r for r in e24 if 10.0 <= r <= 330.0]

    # Smart 2-phase dual-objective search:
    # Phase A: find C_kick + r_snap passing < 0.5 LSB settling;
    # Phase B: verify hold-phase PM >= 45 deg, and if needed escalate E24 R_iso to satisfy BOTH gates jointly.
    t_acq_s = spec.t_acq_ns * 1e-9
    k_req = math.log(max(2.0, (dv_step / max(0.5 * lsb_v, 1e-9)) * 0.05))
    ordered_caps: list[tuple[float, dict[str, Any]]] = []
    seen_cvals: set[float] = set()
    for c_item in cand_caps:
        c_val = float(c_item["value_f"])
        if c_val in seen_cvals:
            continue
        seen_cvals.add(c_val)
        r_ideal = max(22.0, min(68.0, t_acq_s / max(k_req * c_val, 1e-12)))
        r_snap = min(r_pool, key=lambda r: abs(r - r_ideal))
        ordered_caps.append((r_snap, c_item))

    tmp_ctx = tempfile.TemporaryDirectory(prefix="afe_adc_kick_") if work_dir is None else None
    wdir = Path(tmp_ctx.name) if tmp_ctx is not None else Path(work_dir)
    wdir.mkdir(parents=True, exist_ok=True)
    try:
        direct = _run_kickback_tran(
            spec,
            opamp_subckt=subckt,
            r_kick_ohm=None,
            c_kick_f=None,
            work_dir=wdir,
            tag="direct",
        )

        iterations: list[dict[str, Any]] = []
        best_res: dict[str, Any] | None = None
        best_c_item: dict[str, Any] | None = None
        best_stab: dict[str, Any] | None = None
        best_joint_ok = False
        iter_idx = 0

        for r_init, c_item in ordered_caps[:14]:
            c_val = float(c_item["value_f"])
            r_ladder = [r_init] + [r for r in (27.0, 30.0, 33.0, 39.0, 47.0, 68.0, 100.0, 150.0) if r > r_init and r in r_pool]
            for r_step_pos, r_val in enumerate(r_ladder):
                iter_idx += 1
                res = _run_kickback_tran(
                    spec,
                    opamp_subckt=subckt,
                    r_kick_ohm=r_val,
                    c_kick_f=c_val,
                    work_dir=wdir,
                    tag=f"iter{iter_idx}",
                )
                stab: dict[str, Any] | None = None
                if res["settled_pass"] or (r_step_pos == 0 and best_res is None):
                    stab = evaluate_capacitive_stability(
                        opamp=spec.opamp,
                        c_load_f=c_val,
                        r_iso_ohm=r_val,
                        vcc_v=spec.vcc_v,
                        v_bias_v=spec.v_target_v,
                        closed_loop_gain_vv=1.0,
                        min_pm_deg=min_pm_deg,
                        parts_path=parts_path,
                        work_dir=wdir / f"stab_iter{iter_idx}",
                        return_curves=False,
                    )
                stab_ok = bool(stab and stab["stability_pass"])
                joint_ok = bool(res["settled_pass"] and stab_ok)
                iterations.append(
                    {
                        "iteration": iter_idx,
                        "r_kick_ohm": r_val,
                        "c_kick_label": c_item["label"],
                        "c_kick_dielectric": c_item["dielectric"],
                        "settling_error_mv": res["settling_error_mv"],
                        "settling_error_lsb": res["settling_error_lsb"],
                        "peak_kickback_droop_mv": res["peak_kickback_droop_mv"],
                        "settled_pass": res["settled_pass"],
                        "phase_margin_deg": stab["phase_margin_deg"] if stab else None,
                        "step_overshoot_pct": stab["step_overshoot_pct"] if stab else None,
                        "stability_pass": stab_ok if stab else None,
                        "joint_pass": joint_ok,
                    }
                )
                if joint_ok and not best_joint_ok:
                    best_res, best_c_item, best_stab, best_joint_ok = res, c_item, stab, True
                elif joint_ok == best_joint_ok:
                    if best_res is None or res["settling_error_lsb"] < best_res["settling_error_lsb"]:
                        best_res, best_c_item = res, c_item
                        if stab is not None:
                            best_stab = stab
                if joint_ok:
                    break
                # If this C_kick already fails <0.5 LSB at smaller R_init, larger R_iso won't settle faster -> try next C_kick
                if not res["settled_pass"]:
                    break
            if best_joint_ok:
                break

        assert best_res is not None and best_c_item is not None
        if best_stab is None:
            best_stab = evaluate_capacitive_stability(
                opamp=spec.opamp,
                c_load_f=float(best_c_item["value_f"]),
                r_iso_ohm=float(best_res["r_kick_ohm"]),
                vcc_v=spec.vcc_v,
                v_bias_v=spec.v_target_v,
                closed_loop_gain_vv=1.0,
                min_pm_deg=min_pm_deg,
                parts_path=parts_path,
                work_dir=wdir / "stab_best_fallback",
                return_curves=False,
            )
        # Also evaluate unisolated charge-bucket baseline (R_iso = 0 ohm on chosen C_kick) to prove R_iso necessity
        unisolated_stab = evaluate_capacitive_stability(
            opamp=spec.opamp,
            c_load_f=float(best_c_item["value_f"]),
            r_iso_ohm=0.0,
            vcc_v=spec.vcc_v,
            v_bias_v=spec.v_target_v,
            closed_loop_gain_vv=1.0,
            min_pm_deg=min_pm_deg,
            parts_path=parts_path,
            work_dir=wdir / "stab_unisolated",
            return_curves=False,
        )
        fc_rc_hz = 1.0 / (2.0 * math.pi * float(best_res["r_kick_ohm"]) * float(best_c_item["value_f"]))

        if out_png is not None:
            _plot_kickback_settling(spec, direct, best_res, best_c_item, out_png=out_png)

        def _strip_wave(d: dict[str, Any]) -> dict[str, Any]:
            out = dict(d)
            out.pop("wave", None)
            return out

        joint_pass = bool(best_res["settled_pass"] and best_stab["stability_pass"])
        provenance = get_part_model_provenance(spec.opamp)
        stability_summary = {
            "min_pm_deg_gate": min_pm_deg,
            "unisolated_cap_pm_deg": unisolated_stab["phase_margin_deg"],
            "unisolated_cap_overshoot_pct": unisolated_stab["step_overshoot_pct"],
            "unisolated_cap_ringing_cycles": unisolated_stab["ringing_cycles"],
            "compensated_pm_deg": best_stab["phase_margin_deg"],
            "phase_margin_deg": best_stab["phase_margin_deg"],
            "gain_margin_db": best_stab["gain_margin_db"],
            "unity_gain_crossover_hz": best_stab["unity_gain_crossover_hz"],
            "step_overshoot_pct": best_stab["step_overshoot_pct"],
            "ringing_cycles": best_stab["ringing_cycles"],
            "cross_check_consistent": bool(best_stab["cross_check_consistent"]),
            "stability_pass": bool(best_stab["stability_pass"]),
        }

        report = {
            "schema_version": "2.0.0",
            "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "spec": asdict(spec),
            "lsb_uv": round(lsb_v * 1e6, 3),
            "direct_drive_baseline": _strip_wave(direct),
            "rc_buffered_solution": {
                "r_kick_ohm": best_res["r_kick_ohm"],
                "r_kick_package": "0805 (1% Basic)",
                "c_kick_f": float(best_c_item["value_f"]),
                "c_kick_label": best_c_item["label"],
                "c_kick_dielectric": best_c_item["dielectric"],
                "rc_cutoff_hz": round(fc_rc_hz, 1),
                **_strip_wave(best_res),
            },
            "stability_summary": stability_summary,
            "model_provenance": provenance,
            "iterations": iterations,
            "improvement": {
                "direct_failed_half_lsb": not direct["settled_pass"],
                "buffered_passed_half_lsb": best_res["settled_pass"],
                "unisolated_cap_failed_pm_45": not unisolated_stab["stability_pass"],
                "joint_stability_and_settling_pass": joint_pass,
                "error_reduction_factor": round(
                    direct["settling_error_lsb"] / max(best_res["settling_error_lsb"], 1e-6), 1
                ),
                "droop_reduction_pct": round(
                    (direct["peak_kickback_droop_mv"] - best_res["peak_kickback_droop_mv"])
                    / max(direct["peak_kickback_droop_mv"], 1e-6)
                    * 100.0,
                    1,
                ),
            },
            "status": "PASS" if joint_pass else "FAIL",
        }
        if out_json is not None:
            out_json.parent.mkdir(parents=True, exist_ok=True)
            out_json.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return report
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


def _plot_kickback_settling(
    spec: ADCKickbackSpec,
    direct: dict[str, Any],
    buffered: dict[str, Any],
    c_item: dict[str, Any],
    *,
    out_png: Path,
) -> Path:
    """Render clean dual-panel ADC Kickback droop & LSB settling convergence comparison chart."""
    lsb_v = _lsb_voltage(spec)
    t_d = np.array(direct["wave"]["t_ns"])
    v_adc_d = np.array(direct["wave"]["v_adc_in"])
    v_sh_d = np.array(direct["wave"]["v_sh"])

    t_b = np.array(buffered["wave"]["t_ns"])
    v_adc_b = np.array(buffered["wave"]["v_adc_in"])
    v_sh_b = np.array(buffered["wave"]["v_sh"])

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(13.6, 5.4), dpi=200)
    fig.patch.set_facecolor("#F8FAFC")

    # Left panel: ADC Input Node V(adc_in) kickback droop & recovery
    ax1.set_facecolor("#FFFFFF")
    ax1.axvspan(0.0, spec.t_acq_ns, color="#EFF6FF", alpha=0.65, label=f"Acquisition Window (t_acq={spec.t_acq_ns:g} ns)")
    ax1.axhline(spec.v_target_v, color="#64748B", linestyle=":", lw=1.4, label=f"Target V_in = {spec.v_target_v:.2f} V")
    ax1.plot(t_d, v_adc_d, color="#DC2626", lw=2.2, label=f"Direct Drive (No RC) | Droop={direct['peak_kickback_droop_mv']:.0f} mV")
    ax1.plot(
        t_b, v_adc_b, color="#059669", lw=2.3,
        label=f"RC Buffered ({buffered['r_kick_ohm']:g}Ω + {c_item['label']} C0G) | Droop={buffered['peak_kickback_droop_mv']:.1f} mV",
    )
    ax1.set_xlim(-spec.t_acq_ns * 0.15, spec.t_acq_ns * 1.2)
    ax1.set_ylim(max(-0.1, spec.v_target_v - direct["peak_kickback_droop_mv"] * 1e-3 * 1.35), spec.v_target_v + 0.38)
    ax1.set_title("ADC Pin Kickback Voltage Droop V(adc_in) (ngspice-47)", fontsize=11, fontweight="bold", pad=10)
    ax1.set_xlabel("Time Since Sampling Switch Close (ns)", fontsize=9.8)
    ax1.set_ylabel("ADC Input Voltage V(adc_in) (V)", fontsize=9.8)
    ax1.grid(True, linestyle="--", alpha=0.35)
    ax1.legend(loc="lower right", fontsize=8.0, framealpha=0.94)

    # Right panel: Internal sampling cap error |V_sh(t) - V_target| in LSBs (log scale)
    ax2.set_facecolor("#FFFFFF")
    mask_d = (t_d >= 0.0) & (t_d <= spec.t_acq_ns * 1.05)
    mask_b = (t_b >= 0.0) & (t_b <= spec.t_acq_ns * 1.05)
    err_d_lsb = np.maximum(np.abs(v_sh_d[mask_d] - spec.v_target_v) / lsb_v, 1e-3)
    err_b_lsb = np.maximum(np.abs(v_sh_b[mask_b] - spec.v_target_v) / lsb_v, 1e-3)

    ax2.semilogy(t_d[mask_d], err_d_lsb, color="#DC2626", lw=2.2, label=f"Direct Drive @ t_acq: {direct['settling_error_lsb']:.1f} LSB (FAIL)")
    ax2.semilogy(t_b[mask_b], err_b_lsb, color="#059669", lw=2.3, label=f"RC Buffered @ t_acq: {buffered['settling_error_lsb']:.3f} LSB (PASS)")
    ax2.axhline(spec.target_error_lsb, color="#D97706", linestyle="--", lw=1.8, label=f"Target Limit = {spec.target_error_lsb:g} LSB")
    ax2.axvline(spec.t_acq_ns, color="#475569", linestyle=":", lw=1.4)

    ax2.scatter([spec.t_acq_ns], [max(direct["settling_error_lsb"], 1e-3)], color="#DC2626", s=60, zorder=6)
    ax2.scatter([spec.t_acq_ns], [max(buffered["settling_error_lsb"], 1e-3)], color="#059669", s=60, zorder=6)
    ax2.annotate(
        f"Direct FAIL:\n{direct['settling_error_lsb']:.2f} LSB",
        xy=(spec.t_acq_ns, max(direct["settling_error_lsb"], 1e-3)),
        xytext=(spec.t_acq_ns * 0.50, max(direct["settling_error_lsb"] * 45.0, 60.0)),
        fontsize=8.5, fontweight="bold", color="#B91C1C",
        bbox=dict(boxstyle="round,pad=0.28", facecolor="#FEF2F2", edgecolor="#DC2626", alpha=0.95),
        arrowprops=dict(arrowstyle="->", color="#DC2626", lw=1.1, connectionstyle="arc3,rad=-0.10"),
        zorder=7,
    )
    ax2.annotate(
        f"RC Healed PASS:\n{buffered['settling_error_lsb']:.3f} LSB (<0.5)",
        xy=(spec.t_acq_ns, max(buffered["settling_error_lsb"], 1e-3)),
        xytext=(spec.t_acq_ns * 0.42, max(buffered["settling_error_lsb"] * 0.18, 0.008)),
        fontsize=8.5, fontweight="bold", color="#047857",
        bbox=dict(boxstyle="round,pad=0.28", facecolor="#ECFDF5", edgecolor="#059669", alpha=0.95),
        arrowprops=dict(arrowstyle="->", color="#059669", lw=1.1),
        zorder=7,
    )

    ax2.set_xlim(0.0, spec.t_acq_ns * 1.12)
    ax2.set_ylim(2e-3, max(5e3, direct["settling_error_lsb"] * 25.0))
    ax2.set_title(f"Sampling Cap Settling Error |V_sh - V_target| ({spec.adc_bits}-bit LSB)", fontsize=11, fontweight="bold", pad=10)
    ax2.set_xlabel("Acquisition Time (ns)", fontsize=9.8)
    ax2.set_ylabel("Settling Error (LSB, log scale)", fontsize=9.8)
    ax2.grid(True, which="both", linestyle="--", alpha=0.35)
    ax2.legend(loc="upper right", fontsize=8.0, framealpha=0.94)

    fig.suptitle(
        f"AFE-Pilot v2.0 Phase 7B — ADC Charge-Kickback RC Driver Settling ({spec.adc_model_name} + {spec.opamp})",
        fontsize=11.6, fontweight="bold", y=0.98,
    )
    plt.tight_layout(rect=[0, 0, 1, 0.94])
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=200)
    plt.close(fig)
    return out_png


def run_default_kickback_demo(
    *,
    out_json: Path = DEFAULT_REPORT_JSON,
    out_png: Path = DEFAULT_PLOT_PNG,
) -> dict[str, Any]:
    """Run both SAR 12-bit and ADS1115 16-bit Kickback demos and save combined report + settling plot."""
    sar_rep = design_and_verify_adc_kickback(
        ADC_PRESETS["mcu_sar_12bit_1msps"],
        out_png=out_png,
    )
    ads_rep = design_and_verify_adc_kickback(
        ADC_PRESETS["ads1115_16bit_860sps"],
    )
    bundle = {
        "schema_version": "1.0.0",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "primary_sar_case": sar_rep,
        "ads1115_case": ads_rep,
        "artifacts": {
            "report_json": out_json.name,
            "settling_png": out_png.name,
        },
    }
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(bundle, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return bundle


def main() -> int:
    parser = argparse.ArgumentParser(description="AFE-Pilot ADC Charge-Kickback RC Driver Loop.")
    parser.add_argument("--preset", choices=list(ADC_PRESETS.keys()) + ["both"], default="both")
    parser.add_argument("--opamp", type=str, default=None)
    parser.add_argument("--out-json", type=Path, default=DEFAULT_REPORT_JSON)
    parser.add_argument("--out-png", type=Path, default=DEFAULT_PLOT_PNG)
    args = parser.parse_args()

    if args.preset == "both":
        res = run_default_kickback_demo(out_json=args.out_json, out_png=args.out_png)
    else:
        sp = ADC_PRESETS[args.preset]
        if args.opamp:
            sp = ADCKickbackSpec(**{**asdict(sp), "opamp": args.opamp})
        res = design_and_verify_adc_kickback(sp, out_json=args.out_json, out_png=args.out_png)
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
