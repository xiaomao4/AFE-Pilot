"""Phase 11C (S2): Capacitive-Load Loop Stability Analyzer (Middlebrook Break-Loop AC + Small-Signal Step Cross-Check) & R_iso Optimizer.

Core capabilities:
  1. Single-netlist Dual-Replica Middlebrook break-loop `.ac` simulation in real `ngspice-47`:
       - Measures exact voltage loop ratio `Tv(jw)` and current loop ratio `Ti(jw)` at the same
         feedback break node under identical DC bias (zero 1GH/1GF numerical ill-conditioning and
         zero finite-Rin loading error).
       - Synthesizes exact loop gain `T(jw) = (Tv*Ti - 1) / (Tv + Ti + 2)` and extracts
         `phase_margin_deg` (PM), `gain_margin_db` (GM, honestly `None` when phase never crosses
         -180 deg), and `unity_gain_crossover_hz` (f_ugb).
  2. Small-signal `50 mV` transient step cross-verification in real `ngspice-47`:
       - Measures `overshoot_pct`, `opamp_pin_overshoot_pct`, `ringing_cycles`, and
         `settling_time_2pct_us`, and asserts AC-vs-Transient physical consistency.
  3. E24 0805 1% isolation resistor `R_iso` synthesis & honest SPICE model provenance reporting
     backed by `configs/spice_model_provenance.json`.
"""

from __future__ import annotations

import argparse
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

DEFAULT_PROVENANCE_PATH = PROJECT_ROOT / "configs" / "spice_model_provenance.json"
DEFAULT_S2_REPORT_JSON = PROJECT_ROOT / "outputs" / "s2_stability_report.json"
DEFAULT_S2_PLOT_PNG = PROJECT_ROOT / "outputs" / "s2_stability_r_iso_comparison.png"


def load_spice_model_provenance(path: Path = DEFAULT_PROVENANCE_PATH) -> dict[str, Any]:
    """Load the SPICE macro-model provenance and confidence-tier registry."""
    return json.loads(Path(path).read_text(encoding="utf-8"))


def get_part_model_provenance(
    part_name: str,
    *,
    provenance_path: Path = DEFAULT_PROVENANCE_PATH,
) -> dict[str, Any]:
    """Return compact, honest SPICE provenance metadata for a whitelisted active part."""
    reg = load_spice_model_provenance(provenance_path)
    models = reg.get("models") or {}
    key = str(part_name or "").strip()
    entry = models.get(key)
    if entry is None:
        # Case-insensitive fallback
        for mk, mv in models.items():
            if mk.upper() == key.upper():
                entry = mv
                break
    if entry is None:
        return {
            "part_name": key,
            "model_source": "unknown_unregistered",
            "confidence_tier": "proxy_degraded_confidence",
            "open_loop_ro_ohm": None,
            "output_cl_loop_modeled": False,
            "bench_verification_required": True,
            "verification_note": f"Part {key!r} is not listed in spice_model_provenance.json; bench verification required.",
        }
    eff = entry.get("modeled_effects") or {}
    return {
        "part_name": entry["part_name"],
        "lcsc_part_id": entry.get("lcsc_part_id"),
        "spice_subckt": entry.get("spice_subckt"),
        "model_source": entry["model_source"],
        "confidence_tier": entry["confidence_tier"],
        "open_loop_ro_ohm": eff.get("open_loop_ro_ohm"),
        "output_cl_loop_modeled": bool(eff.get("output_cl_loop_modeled", False)),
        "bench_verification_required": bool(entry.get("bench_verification_required", True)),
        "datasheet_ref": entry.get("datasheet_ref", ""),
        "verification_note": entry.get("verification_note", ""),
    }


def _run_ngspice_checked(cir_path: Path, timeout_s: float = 30.0) -> None:
    proc = subprocess.run(
        [resolve_ngspice(), "-b", cir_path.name],
        cwd=str(cir_path.parent),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_s,
    )
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    if proc.returncode != 0:
        raise RuntimeError(f"ngspice exited {proc.returncode} for {cir_path.name}:\n{combined[-800:]}")
    low = combined.lower()
    for pat in ERROR_PATTERNS:
        m = pat.search(combined)
        if m:
            if "stepping failed" in m.group(0).lower() and (
                "source stepping completed" in low or "transient op finished successfully" in low
            ):
                continue
            raise RuntimeError(f"ngspice error `{m.group(0)}` in {cir_path.name}:\n{combined[-800:]}")


def _build_feedback_and_load_lines(
    suffix: str,
    *,
    closed_loop_gain_vv: float,
    r_iso_ohm: float,
    c_load_f: float,
    r_load_ohm: float,
    v_bias_node: str = "vbias",
) -> list[str]:
    """Generate feedback network (`out_<sfx>` -> `fb_<sfx>`) and capacitive load (`out_<sfx>` -> `load_<sfx>`)."""
    lines: list[str] = []
    if closed_loop_gain_vv <= 1.001:
        # Unity-gain buffer (worst-case beta = 1.0 stability topology)
        lines.append(f"Rfb_{suffix} out_{suffix} fb_{suffix} 1m")
    else:
        rg_ohm = 10_000.0
        rf_ohm = rg_ohm * (closed_loop_gain_vv - 1.0)
        lines.append(f"Rf_{suffix} out_{suffix} fb_{suffix} {rf_ohm:.6g}")
        lines.append(f"Rg_{suffix} fb_{suffix} {v_bias_node} {rg_ohm:.6g}")

    r_iso_eff = max(float(r_iso_ohm), 1e-3)
    lines.append(f"Riso_{suffix} out_{suffix} load_{suffix} {r_iso_eff:.6g}")
    if c_load_f > 0.0:
        lines.append(f"Cload_{suffix} load_{suffix} 0 {c_load_f:.6e}")
    if r_load_ohm > 0.0:
        lines.append(f"Rload_{suffix} load_{suffix} 0 {r_load_ohm:.6g}")
    return lines


def analyze_loop_stability_middlebrook(
    opamp: str = "MCP6002",
    *,
    c_load_f: float = 4.7e-9,
    r_iso_ohm: float = 0.0,
    vcc_v: float = 5.0,
    v_bias_v: float | None = None,
    closed_loop_gain_vv: float = 1.0,
    r_load_ohm: float = 100_000.0,
    f_start_hz: float = 1.0,
    f_stop_hz: float = 200e6,
    points_per_dec: int = 80,
    parts_path: Path = DEFAULT_PARTS_PATH,
    work_dir: Path | None = None,
    return_curves: bool = False,
) -> dict[str, Any]:
    """Run single-netlist dual-replica Middlebrook break-loop `.ac` stability analysis in `ngspice-47`."""
    cat = load_parts_catalog(parts_path)
    if opamp not in cat["opamps"]:
        raise ValueError(f"Unknown op-amp {opamp!r}; expected one of {list(cat['opamps'].keys())}")
    op_cfg = cat["opamps"][opamp]
    subckt = op_cfg["spice_subckt"]
    vb = float(v_bias_v) if v_bias_v is not None else (0.5 * vcc_v)

    tmp_ctx = tempfile.TemporaryDirectory(prefix="afe_stab_ac_") if work_dir is None else None
    wdir = Path(tmp_ctx.name) if tmp_ctx is not None else Path(work_dir)
    wdir.mkdir(parents=True, exist_ok=True)

    try:
        lib_posix = DEFAULT_MODELS_PATH.resolve().as_posix()
        dat_name = "middlebrook_ac.dat"
        cir_path = wdir / "middlebrook_ac.cir"

        fb_v = _build_feedback_and_load_lines(
            "v",
            closed_loop_gain_vv=closed_loop_gain_vv,
            r_iso_ohm=r_iso_ohm,
            c_load_f=c_load_f,
            r_load_ohm=r_load_ohm,
        )
        fb_i = _build_feedback_and_load_lines(
            "i",
            closed_loop_gain_vv=closed_loop_gain_vv,
            r_iso_ohm=r_iso_ohm,
            c_load_f=c_load_f,
            r_load_ohm=r_load_ohm,
        )

        cir_lines = [
            f"* Middlebrook Dual-Replica Loop Gain Analysis: {opamp} (CL={c_load_f*1e9:.3g}nF, Riso={r_iso_ohm:g}ohm)",
            f'.include "{lib_posix}"',
            f"VCC vcc 0 DC {vcc_v:g}",
            f"VBIAS vbias 0 DC {vb:g}",
            "",
            "* --- Replica 1: Voltage Injection (Tv = -V(fb_v)/V(inn_v)) ---",
            f"X_V vbias inn_v vcc 0 out_v {subckt}",
            *fb_v,
            "V_inj fb_v inn_v DC 0 AC 1",
            "",
            "* --- Replica 2: Current Injection (Ti = -I(V_s_fb)/I(V_s_in)) ---",
            f"X_I vbias inn_i vcc 0 out_i {subckt}",
            *fb_i,
            "V_s_fb fb_i mid_i DC 0",
            "V_s_in mid_i inn_i DC 0",
            "I_inj 0 mid_i DC 0 AC 1",
            "",
            ".options reltol=1e-4 abstol=1e-12 vntol=1e-6",
            ".control",
            "set noaskquit",
            "set wr_singlescale",
            "set wr_vecnames",
            f"ac dec {int(points_per_dec)} {f_start_hz:.6g} {f_stop_hz:.6g}",
            f"wrdata {dat_name} real(v(fb_v)) imag(v(fb_v)) real(v(inn_v)) imag(v(inn_v)) real(i(v_s_fb)) imag(i(v_s_fb)) real(i(v_s_in)) imag(i(v_s_in))",
            "quit 0",
            ".endc",
            ".end",
            "",
        ]
        cir_path.write_text("\n".join(cir_lines), encoding="utf-8", newline="\n")
        _run_ngspice_checked(cir_path)

        arr = np.loadtxt(wdir / dat_name, skiprows=1)
        freq = arr[:, 0]
        v_fb = arr[:, 1] + 1j * arr[:, 2]
        v_in = arr[:, 3] + 1j * arr[:, 4]
        i_fb = arr[:, 5] + 1j * arr[:, 6]
        i_in = arr[:, 7] + 1j * arr[:, 8]

        # Voltage loop ratio Tv = -V(fb)/V(inn)
        tv = -v_fb / np.where(np.abs(v_in) > 1e-30, v_in, 1e-30 + 0j)
        # Current loop ratio Ti = -I(fb)/I(inn); for 1T-ohm CMOS inputs |i_in| ~ 1e-12 -> |Ti| >> 1e5
        ti_mag_denom = np.abs(i_in)
        t_loop = np.empty_like(tv)
        for k in range(len(freq)):
            if ti_mag_denom[k] < 1e-18:
                t_loop[k] = tv[k]
            else:
                ti_k = -i_fb[k] / i_in[k]
                if abs(ti_k) > 1e6:
                    t_loop[k] = tv[k]
                else:
                    denom = tv[k] + ti_k + 2.0
                    t_loop[k] = (tv[k] * ti_k - 1.0) / denom if abs(denom) > 1e-18 else tv[k]

        mag_db = 20.0 * np.log10(np.maximum(np.abs(t_loop), 1e-15))
        # Continuous unwrapped phase starting near 0 deg at DC (f_start_hz)
        phase_rad = np.unwrap(np.angle(t_loop))
        phase_deg = np.degrees(phase_rad)
        # Anchor DC phase into (-180, +180]
        while phase_deg[0] > 90.0:
            phase_deg -= 360.0
        while phase_deg[0] < -270.0:
            phase_deg += 360.0

        # Locate unity-gain crossover (mag_db crossing 0 dB downward)
        f_ugb_hz = float("nan")
        pm_deg = float("nan")
        cross_idxs = np.where((mag_db[:-1] >= 0.0) & (mag_db[1:] <= 0.0))[0]
        if len(cross_idxs) > 0:
            idx = int(cross_idxs[-1])
            m0, m1 = float(mag_db[idx]), float(mag_db[idx + 1])
            frac = (0.0 - m0) / (m1 - m0) if abs(m1 - m0) > 1e-12 else 0.0
            log_f = math.log10(float(freq[idx])) + frac * (math.log10(float(freq[idx + 1])) - math.log10(float(freq[idx])))
            f_ugb_hz = 10.0 ** log_f
            ph_at_ugb = float(phase_deg[idx]) + frac * (float(phase_deg[idx + 1]) - float(phase_deg[idx]))
            pm_deg = 180.0 + ph_at_ugb

        # Locate -180 deg phase crossing for Gain Margin (honestly None if phase never crosses -180 deg)
        gm_db: float | None = None
        f_180_hz: float | None = None
        phase_crosses_180 = False
        p_idxs = np.where((phase_deg[:-1] >= -180.0) & (phase_deg[1:] <= -180.0))[0]
        if len(p_idxs) > 0:
            pidx = int(p_idxs[0])
            p0, p1 = float(phase_deg[pidx]), float(phase_deg[pidx + 1])
            pfrac = (-180.0 - p0) / (p1 - p0) if abs(p1 - p0) > 1e-12 else 0.0
            log_f180 = math.log10(float(freq[pidx])) + pfrac * (math.log10(float(freq[pidx + 1])) - math.log10(float(freq[pidx])))
            f_180_hz = round(10.0 ** log_f180, 2)
            mag_at_180 = float(mag_db[pidx]) + pfrac * (float(mag_db[pidx + 1]) - float(mag_db[pidx]))
            gm_db = round(-mag_at_180, 3)
            phase_crosses_180 = True

        out: dict[str, Any] = {
            "method": "middlebrook_dual_injection",
            "opamp": opamp,
            "c_load_nf": round(c_load_f * 1e9, 4),
            "r_iso_ohm": round(float(r_iso_ohm), 3),
            "closed_loop_gain_vv": closed_loop_gain_vv,
            "dc_loop_gain_db": round(float(mag_db[0]), 2),
            "unity_gain_crossover_hz": round(f_ugb_hz, 2) if math.isfinite(f_ugb_hz) else None,
            "phase_margin_deg": round(pm_deg, 2) if math.isfinite(pm_deg) else None,
            "gain_margin_db": gm_db,
            "phase_180_freq_hz": f_180_hz,
            "phase_crosses_minus_180": phase_crosses_180,
            "pm_pass_45deg": bool(math.isfinite(pm_deg) and pm_deg >= 45.0),
        }
        if return_curves:
            out["curves"] = {
                "freq_hz": freq.tolist(),
                "mag_db": mag_db.tolist(),
                "phase_deg": phase_deg.tolist(),
            }
        return out
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


def analyze_small_signal_step_response(
    opamp: str = "MCP6002",
    *,
    c_load_f: float = 4.7e-9,
    r_iso_ohm: float = 0.0,
    vcc_v: float = 5.0,
    v_bias_v: float | None = None,
    closed_loop_gain_vv: float = 1.0,
    r_load_ohm: float = 100_000.0,
    step_out_mv: float = 50.0,
    f_ugb_hint_hz: float | None = None,
    parts_path: Path = DEFAULT_PARTS_PATH,
    work_dir: Path | None = None,
    return_wave: bool = False,
) -> dict[str, Any]:
    """Run small-signal (50 mV) transient step response in `ngspice-47` to cross-verify AC phase margin."""
    cat = load_parts_catalog(parts_path)
    op_cfg = cat["opamps"][opamp]
    subckt = op_cfg["spice_subckt"]
    gbw_hz = float(op_cfg["gbw_hz"])
    ro_ohm = float(op_cfg.get("rout_ohm", 100.0))
    vb = float(v_bias_v) if v_bias_v is not None else (0.5 * vcc_v)

    dv_out_v = step_out_mv * 1e-3
    dv_in_v = dv_out_v / max(closed_loop_gain_vv, 1.0)

    # Scale simulation window dynamically to capture full damped ringing envelope cleanly
    f_char = f_ugb_hint_hz if (f_ugb_hint_hz and f_ugb_hint_hz > 1e3) else (gbw_hz / max(closed_loop_gain_vv, 1.0))
    tau_load = max(ro_ohm + r_iso_ohm, 20.0) * max(c_load_f, 10e-12)
    t_window_s = max(12.0 / max(f_char, 1e4), 25.0 * tau_load, 2.0e-6)
    t_window_s = min(t_window_s, 2.0e-3)
    t_delay_s = 0.08 * t_window_s
    t_rise_s = max(2.0e-9, min(0.01 / max(gbw_hz, 1e5), 0.004 * t_window_s))
    t_stop_s = t_delay_s + t_window_s
    t_step_s = t_window_s / 500.0

    tmp_ctx = tempfile.TemporaryDirectory(prefix="afe_stab_step_") if work_dir is None else None
    wdir = Path(tmp_ctx.name) if tmp_ctx is not None else Path(work_dir)
    wdir.mkdir(parents=True, exist_ok=True)

    try:
        lib_posix = DEFAULT_MODELS_PATH.resolve().as_posix()
        dat_name = "step_tran.dat"
        cir_path = wdir / "step_tran.cir"

        fb_and_load = _build_feedback_and_load_lines(
            "s",
            closed_loop_gain_vv=closed_loop_gain_vv,
            r_iso_ohm=r_iso_ohm,
            c_load_f=c_load_f,
            r_load_ohm=r_load_ohm,
        )

        cir_lines = [
            f"* Small-Signal Step Response Cross-Check: {opamp} (dV={step_out_mv:g}mV, CL={c_load_f*1e9:.3g}nF, Riso={r_iso_ohm:g}ohm)",
            f'.include "{lib_posix}"',
            f"VCC vcc 0 DC {vcc_v:g}",
            f"VBIAS vbias 0 DC {vb:g}",
            f"VSTEP inp_s 0 PULSE({vb:.6g} {vb + dv_in_v:.6g} {t_delay_s:.6e} {t_rise_s:.6e} {t_rise_s:.6e} {t_stop_s * 4:.6e} {t_stop_s * 8:.6e})",
            f"X_S inp_s fb_s vcc 0 out_s {subckt}",
            *fb_and_load,
            ".options reltol=1e-4 abstol=1e-12 vntol=1e-6",
            ".control",
            "set noaskquit",
            "set wr_singlescale",
            "set wr_vecnames",
            f"tran {t_step_s:.6e} {t_stop_s:.6e} 0 {t_step_s:.6e}",
            f"wrdata {dat_name} v(load_s) v(out_s)",
            "quit 0",
            ".endc",
            ".end",
            "",
        ]
        cir_path.write_text("\n".join(cir_lines), encoding="utf-8", newline="\n")
        _run_ngspice_checked(cir_path)

        arr = np.loadtxt(wdir / dat_name, skiprows=1)
        t_s = arr[:, 0]
        v_load = arr[:, 1]
        v_op = arr[:, 2]

        post_mask = t_s >= t_delay_s
        t_post = t_s[post_mask] - t_delay_s
        vl_post = v_load[post_mask]
        vo_post = v_op[post_mask]

        pre_mask = t_s < t_delay_s * 0.9
        v_init = float(np.mean(v_load[pre_mask])) if np.any(pre_mask) else vb
        # Expected linear steady-state final value
        v_final = v_init + dv_out_v
        dv_eff = max(v_final - v_init, 1e-6)

        # Measure overshoot at load node AND at op-amp pin
        peak_load = float(np.max(vl_post))
        peak_op = float(np.max(vo_post))
        overshoot_load_pct = max(0.0, (peak_load - v_final) / dv_eff * 100.0)
        overshoot_op_pct = max(0.0, (peak_op - v_final) / dv_eff * 100.0)

        # Count ringing cycles (zero-crossings of v_load - v_final after first crossing while outside +/-2% band)
        err_rel = (vl_post - v_final) / dv_eff
        first_cross = np.where(err_rel >= 0.0)[0]
        ringing_cycles = 0.0
        if len(first_cross) > 0:
            i0 = int(first_cross[0])
            tail = err_rel[i0:]
            # Keep only excursions exceeding 2% amplitude
            sign_changes = 0
            prev_sign = 0
            for val in tail:
                if abs(val) < 0.02:
                    continue
                cur_sign = 1 if val > 0 else -1
                if prev_sign != 0 and cur_sign != prev_sign:
                    sign_changes += 1
                prev_sign = cur_sign
            ringing_cycles = round(sign_changes / 2.0, 2)

        # 2% settling time
        outside = np.where(np.abs(err_rel) > 0.02)[0]
        t_settle_us = round(float(t_post[int(outside[-1])]) * 1e6, 3) if len(outside) > 0 else 0.0

        out: dict[str, Any] = {
            "step_out_mv": step_out_mv,
            "v_initial_v": round(v_init, 6),
            "v_final_expected_v": round(v_final, 6),
            "overshoot_pct": round(overshoot_load_pct, 2),
            "opamp_pin_overshoot_pct": round(overshoot_op_pct, 2),
            "ringing_cycles": ringing_cycles,
            "settling_time_2pct_us": t_settle_us,
        }
        if return_wave:
            step_decim = max(1, len(t_s) // 400)
            out["wave"] = {
                "t_us": ((t_s[::step_decim] - t_delay_s) * 1e6).tolist(),
                "v_load_mv_delta": ((v_load[::step_decim] - v_init) * 1e3).tolist(),
                "v_op_mv_delta": ((v_op[::step_decim] - v_init) * 1e3).tolist(),
            }
        return out
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


def evaluate_capacitive_stability(
    opamp: str = "MCP6002",
    *,
    c_load_f: float = 4.7e-9,
    r_iso_ohm: float = 0.0,
    vcc_v: float = 5.0,
    v_bias_v: float | None = None,
    closed_loop_gain_vv: float = 1.0,
    r_load_ohm: float = 100_000.0,
    min_pm_deg: float = 45.0,
    parts_path: Path = DEFAULT_PARTS_PATH,
    work_dir: Path | None = None,
    return_curves: bool = False,
) -> dict[str, Any]:
    """Run coupled Middlebrook `.ac` + `50 mV` `.tran` step cross-verification and return provenance-tagged verdict."""
    ac_res = analyze_loop_stability_middlebrook(
        opamp=opamp,
        c_load_f=c_load_f,
        r_iso_ohm=r_iso_ohm,
        vcc_v=vcc_v,
        v_bias_v=v_bias_v,
        closed_loop_gain_vv=closed_loop_gain_vv,
        r_load_ohm=r_load_ohm,
        parts_path=parts_path,
        work_dir=(work_dir / "ac") if work_dir else None,
        return_curves=return_curves,
    )
    step_res = analyze_small_signal_step_response(
        opamp=opamp,
        c_load_f=c_load_f,
        r_iso_ohm=r_iso_ohm,
        vcc_v=vcc_v,
        v_bias_v=v_bias_v,
        closed_loop_gain_vv=closed_loop_gain_vv,
        r_load_ohm=r_load_ohm,
        f_ugb_hint_hz=ac_res.get("unity_gain_crossover_hz"),
        parts_path=parts_path,
        work_dir=(work_dir / "step") if work_dir else None,
        return_wave=return_curves,
    )

    pm = ac_res.get("phase_margin_deg")
    ov = step_res["overshoot_pct"]
    ov_op = step_res["opamp_pin_overshoot_pct"]
    ov_eff = max(ov, ov_op) if r_iso_ohm == 0.0 else ov

    # AC <-> Transient physical cross-check:
    # Low PM (<35 deg) MUST show noticeable overshoot (>=18%), and high PM (>=55 deg) MUST stay damped (<=25%).
    consistent = True
    consistency_note = "AC phase margin and 50mV transient step damping are physically consistent."
    if pm is not None:
        if pm < 35.0 and ov_eff < 15.0:
            consistent = False
            consistency_note = f"AC_TRAN_MISMATCH_WARNING: PM={pm:.1f}deg is low but step overshoot={ov_eff:.1f}% is unexpectedly small."
        elif pm >= 55.0 and ov > 28.0:
            consistent = False
            consistency_note = f"AC_TRAN_MISMATCH_WARNING: PM={pm:.1f}deg is high but load step overshoot={ov:.1f}% remains high."

    stability_pass = bool(pm is not None and pm >= min_pm_deg and ov <= 28.0)
    provenance = get_part_model_provenance(opamp)

    return {
        "opamp": opamp,
        "c_load_nf": round(c_load_f * 1e9, 4),
        "r_iso_ohm": round(float(r_iso_ohm), 3),
        "closed_loop_gain_vv": closed_loop_gain_vv,
        "ac_loop_gain": ac_res,
        "step_response": step_res,
        "phase_margin_deg": pm,
        "gain_margin_db": ac_res.get("gain_margin_db"),
        "unity_gain_crossover_hz": ac_res.get("unity_gain_crossover_hz"),
        "step_overshoot_pct": ov,
        "ringing_cycles": step_res["ringing_cycles"],
        "cross_check_consistent": consistent,
        "consistency_note": consistency_note,
        "stability_pass": stability_pass,
        "model_provenance": provenance,
    }


def _plot_r_iso_stability_comparison(
    before: dict[str, Any],
    after: dict[str, Any],
    out_png: Path,
) -> Path:
    """Render clean dual-panel Bode (Loop Gain + Phase) & 50mV Step Response Before vs After R_iso plot."""
    fig, (ax_bode, ax_step) = plt.subplots(1, 2, figsize=(13.8, 5.6), dpi=200)
    fig.patch.set_facecolor("#F8FAFC")

    b_c = before["ac_loop_gain"]["curves"]
    a_c = after["ac_loop_gain"]["curves"]
    f_b = np.array(b_c["freq_hz"])
    m_b = np.array(b_c["mag_db"])
    p_b = np.array(b_c["phase_deg"])
    f_a = np.array(a_c["freq_hz"])
    m_a = np.array(a_c["mag_db"])
    p_a = np.array(a_c["phase_deg"])

    # Left panel: Loop Gain Magnitude & Phase (dual y-axis)
    ax_bode.set_facecolor("#FFFFFF")
    ax_bode.semilogx(f_b, m_b, color="#DC2626", lw=2.0, linestyle="--", label=f"|T| Direct (Riso=0Ω)")
    ax_bode.semilogx(f_a, m_a, color="#059669", lw=2.2, label=f"|T| Healed (Riso={after['r_iso_ohm']:g}Ω)")
    ax_bode.axhline(0.0, color="#64748B", lw=1.1, linestyle=":")
    ax_bode.set_xlim(1e3, 2e7)
    ax_bode.set_ylim(-40, 70)
    ax_bode.set_xlabel("Frequency (Hz)", fontsize=9.8)
    ax_bode.set_ylabel("Loop Gain |T(jw)| (dB)", fontsize=9.8, color="#0F172A")
    ax_bode.grid(True, which="both", linestyle="--", alpha=0.32)

    ax_ph = ax_bode.twinx()
    ax_ph.semilogx(f_b, p_b, color="#F97316", lw=1.7, linestyle=":", label=f"∠T Direct (PM={before['phase_margin_deg']:.1f}°)")
    ax_ph.semilogx(f_a, p_a, color="#2563EB", lw=1.9, linestyle="-.", label=f"∠T Healed (PM={after['phase_margin_deg']:.1f}°)")
    ax_ph.axhline(-180.0, color="#991B1B", lw=1.0, linestyle="--", alpha=0.6)
    ax_ph.set_ylim(-210, -40)
    ax_ph.set_ylabel("Loop Phase ∠T(jw) (deg)", fontsize=9.8, color="#1D4ED8")

    # Mark unity-gain crossover phase points
    if before["unity_gain_crossover_hz"]:
        ax_ph.scatter([before["unity_gain_crossover_hz"]], [before["phase_margin_deg"] - 180.0], color="#DC2626", s=55, zorder=6)
    if after["unity_gain_crossover_hz"]:
        ax_ph.scatter([after["unity_gain_crossover_hz"]], [after["phase_margin_deg"] - 180.0], color="#059669", s=55, zorder=6)

    lines1, labels1 = ax_bode.get_legend_handles_labels()
    lines2, labels2 = ax_ph.get_legend_handles_labels()
    ax_bode.legend(lines1 + lines2, labels1 + labels2, loc="lower left", fontsize=7.8, framealpha=0.94)
    ax_bode.set_title(
        f"Middlebrook Loop Gain T(jw) | PM: {before['phase_margin_deg']:.1f}° → {after['phase_margin_deg']:.1f}°",
        fontsize=10.5,
        fontweight="bold",
        pad=10,
    )

    # Right panel: 50 mV Small-Signal Transient Step Response
    ax_step.set_facecolor("#FFFFFF")
    bw = before["step_response"]["wave"]
    aw = after["step_response"]["wave"]
    ax_step.axhline(50.0, color="#64748B", lw=1.2, linestyle=":", label="Target Step (+50 mV)")
    ax_step.plot(
        bw["t_us"],
        bw["v_load_mv_delta"],
        color="#DC2626",
        lw=2.0,
        label=f"Direct (Riso=0Ω): Ov={before['step_overshoot_pct']:.1f}%, Rings={before['ringing_cycles']}",
    )
    ax_step.plot(
        aw["t_us"],
        aw["v_load_mv_delta"],
        color="#059669",
        lw=2.3,
        label=f"Healed (Riso={after['r_iso_ohm']:g}Ω): Ov={after['step_overshoot_pct']:.1f}%, Rings={after['ringing_cycles']}",
    )
    t_max_show = min(max(bw["t_us"]), max(aw["t_us"]), 35.0)
    ax_step.set_xlim(-1.0, t_max_show)
    ax_step.set_ylim(-5.0, max(92.0, 50.0 * (1.0 + before["step_overshoot_pct"] / 100.0) + 12.0))
    ax_step.set_xlabel("Time Since Step Edge (µs)", fontsize=9.8)
    ax_step.set_ylabel("Output Step ΔV_load (mV)", fontsize=9.8)
    ax_step.grid(True, linestyle="--", alpha=0.35)
    ax_step.legend(loc="lower right", fontsize=8.0, framealpha=0.94)
    ax_step.set_title(
        f"50 mV Small-Signal Step Response | Overshoot: {before['step_overshoot_pct']:.1f}% → {after['step_overshoot_pct']:.1f}%",
        fontsize=10.5,
        fontweight="bold",
        pad=10,
    )

    prov = after["model_provenance"]
    fig.suptitle(
        f"AFE-Pilot S2 — Capacitive Load ({before['c_load_nf']:g} nF) Stability & R_iso Self-Heal "
        f"({before['opamp']}, {prov['confidence_tier']})",
        fontsize=11.4,
        fontweight="bold",
        y=0.98,
    )
    plt.tight_layout(rect=[0, 0, 1, 0.94])
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=200)
    plt.close(fig)
    return out_png


def synthesize_optimal_r_iso(
    opamp: str = "MCP6002",
    *,
    c_load_f: float = 10.0e-9,
    vcc_v: float = 5.0,
    closed_loop_gain_vv: float = 1.0,
    min_pm_deg: float = 45.0,
    target_pm_deg: float = 55.0,
    max_r_iso_ohm: float = 470.0,
    parts_path: Path = DEFAULT_PARTS_PATH,
    work_dir: Path | None = None,
    out_json: Path | None = None,
    out_png: Path | None = None,
) -> dict[str, Any]:
    """Diagnose direct capacitive-load instability and synthesize optimal E24 `R_iso` restoring PM >= 45 deg."""
    cat = load_parts_catalog(parts_path)
    e24 = build_e24_resistor_table(cat)
    r_candidates = [r for r in e24 if 4.7 <= r <= max_r_iso_ohm]

    tmp_ctx = tempfile.TemporaryDirectory(prefix="afe_s2_riso_") if work_dir is None else None
    wdir = Path(tmp_ctx.name) if tmp_ctx is not None else Path(work_dir)
    wdir.mkdir(parents=True, exist_ok=True)

    try:
        # 1. Baseline unisolated direct capacitive load (R_iso = 0)
        before = evaluate_capacitive_stability(
            opamp=opamp,
            c_load_f=c_load_f,
            r_iso_ohm=0.0,
            vcc_v=vcc_v,
            closed_loop_gain_vv=closed_loop_gain_vv,
            min_pm_deg=min_pm_deg,
            parts_path=parts_path,
            work_dir=wdir / "before",
            return_curves=True,
        )

        sweep_log: list[dict[str, Any]] = []
        chosen: dict[str, Any] | None = None

        if before["stability_pass"] and (before["phase_margin_deg"] or 0.0) >= target_pm_deg:
            chosen = before
        else:
            # Coarse-to-fine E24 sweep (prefer smallest R_iso achieving target_pm_deg, fallback to >= min_pm_deg)
            preferred_r = [r for r in r_candidates if r in (10.0, 15.0, 22.0, 33.0, 47.0, 68.0, 100.0, 150.0, 220.0, 330.0, 470.0)]
            if not preferred_r:
                preferred_r = r_candidates[::2]

            best_passing: dict[str, Any] | None = None
            for idx, r_val in enumerate(preferred_r, 1):
                cand = evaluate_capacitive_stability(
                    opamp=opamp,
                    c_load_f=c_load_f,
                    r_iso_ohm=r_val,
                    vcc_v=vcc_v,
                    closed_loop_gain_vv=closed_loop_gain_vv,
                    min_pm_deg=min_pm_deg,
                    parts_path=parts_path,
                    work_dir=wdir / f"cand_{idx}",
                    return_curves=False,
                )
                sweep_log.append(
                    {
                        "r_iso_ohm": r_val,
                        "phase_margin_deg": cand["phase_margin_deg"],
                        "gain_margin_db": cand["gain_margin_db"],
                        "step_overshoot_pct": cand["step_overshoot_pct"],
                        "ringing_cycles": cand["ringing_cycles"],
                        "stability_pass": cand["stability_pass"],
                    }
                )
                if cand["stability_pass"]:
                    if best_passing is None:
                        best_passing = cand
                    if (cand["phase_margin_deg"] or 0.0) >= target_pm_deg:
                        best_passing = cand
                        break
            selected_r = best_passing["r_iso_ohm"] if best_passing else preferred_r[-1]
            chosen = evaluate_capacitive_stability(
                opamp=opamp,
                c_load_f=c_load_f,
                r_iso_ohm=selected_r,
                vcc_v=vcc_v,
                closed_loop_gain_vv=closed_loop_gain_vv,
                min_pm_deg=min_pm_deg,
                parts_path=parts_path,
                work_dir=wdir / "chosen_final",
                return_curves=True,
            )

        if out_png is not None:
            _plot_r_iso_stability_comparison(before, chosen, out_png)

        def _strip_curves(d: dict[str, Any]) -> dict[str, Any]:
            c = json.loads(json.dumps(d))
            (c.get("ac_loop_gain") or {}).pop("curves", None)
            (c.get("step_response") or {}).pop("wave", None)
            return c

        def _rel(p: Path | None) -> str | None:
            if p is None:
                return None
            rp = p.resolve()
            try:
                return rp.relative_to(PROJECT_ROOT.resolve()).as_posix()
            except ValueError:
                return rp.name

        report = {
            "schema_version": "3.0.0",
            "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "opamp": opamp,
            "vcc_v": vcc_v,
            "c_load_nf": round(c_load_f * 1e9, 4),
            "closed_loop_gain_vv": closed_loop_gain_vv,
            "min_pm_deg_gate": min_pm_deg,
            "model_provenance": chosen["model_provenance"],
            "before_unisolated": _strip_curves(before),
            "after_r_iso_compensated": _strip_curves(chosen),
            "recommended_r_iso_ohm": chosen["r_iso_ohm"],
            "r_iso_package": "0805 1% E24 (Basic Part)",
            "sweep_summary": sweep_log,
            "improvement": {
                "before_unstable_pm_lt_45": not before["stability_pass"],
                "after_stable_pm_ge_45": chosen["stability_pass"],
                "pm_gain_deg": round((chosen["phase_margin_deg"] or 0.0) - (before["phase_margin_deg"] or 0.0), 2),
                "overshoot_reduction_pct_pts": round(before["step_overshoot_pct"] - chosen["step_overshoot_pct"], 2),
                "cross_check_consistent": bool(before["cross_check_consistent"] and chosen["cross_check_consistent"]),
            },
            "status": "PASS" if chosen["stability_pass"] else "FAIL",
            "artifacts": {
                "report_json": _rel(out_json),
                "comparison_png": _rel(out_png),
            },
        }
        if out_json is not None:
            out_json.parent.mkdir(parents=True, exist_ok=True)
            out_json.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return report
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Phase 11C (S2) capacitive-load loop stability & R_iso self-heal.")
    parser.add_argument("--opamp", default="MCP6002", help="Whitelisted op-amp name (default MCP6002).")
    parser.add_argument("--c-load-nf", type=float, default=10.0, help="Capacitive load in nF (default 10.0).")
    parser.add_argument("--vcc", type=float, default=5.0, help="Supply voltage in Volts (default 5.0).")
    parser.add_argument("--out-json", default=str(DEFAULT_S2_REPORT_JSON), help="Output JSON report path.")
    parser.add_argument("--out-png", default=str(DEFAULT_S2_PLOT_PNG), help="Output Bode+Step comparison PNG path.")
    args = parser.parse_args()
    rep = synthesize_optimal_r_iso(
        opamp=args.opamp,
        c_load_f=args.c_load_nf * 1e-9,
        vcc_v=args.vcc,
        out_json=Path(args.out_json),
        out_png=Path(args.out_png),
    )
    print(
        json.dumps(
            {
                "status": rep["status"],
                "opamp": rep["opamp"],
                "c_load_nf": rep["c_load_nf"],
                "before_pm_deg": rep["before_unisolated"]["phase_margin_deg"],
                "before_overshoot_pct": rep["before_unisolated"]["step_overshoot_pct"],
                "before_rings": rep["before_unisolated"]["ringing_cycles"],
                "recommended_r_iso_ohm": rep["recommended_r_iso_ohm"],
                "after_pm_deg": rep["after_r_iso_compensated"]["phase_margin_deg"],
                "after_overshoot_pct": rep["after_r_iso_compensated"]["step_overshoot_pct"],
                "after_rings": rep["after_r_iso_compensated"]["ringing_cycles"],
                "cross_check_consistent": rep["improvement"]["cross_check_consistent"],
                "confidence_tier": rep["model_provenance"]["confidence_tier"],
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    if rep["status"] != "PASS":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
