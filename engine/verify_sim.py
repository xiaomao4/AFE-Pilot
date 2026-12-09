"""AFE simulation verification gate, structured sim_report.json, and Bode/Transient plotting."""

from __future__ import annotations

import argparse
import json
import math
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

from engine.run_sim import SimulationOutput, run_spice_simulation


@dataclass(frozen=True)
class VerificationThresholds:
    """Strict engineering acceptance thresholds for two-stage AFE verification."""

    gain_err_pct_max: float = 5.0
    fc_err_pct_max: float = 5.0
    peaking_db_max: float = 1.0
    dc_bias_abs_v_max: float = 0.05
    dc_bias_rel_pct_max: float = 2.0
    supply_rail_margin_v_min: float = 0.15
    opamp_limit_margin_v_min: float = 0.05
    vout_pp_err_pct_max: float = 5.0
    thd_pct_max: float = 2.0


def _pick_fc_hz(ac: dict[str, float]) -> float:
    for key in ("f_3db_hz", "f_3db_interp_hz"):
        v = ac.get(key)
        if v is not None and math.isfinite(v) and v > 0:
            return float(v)
    return float("nan")


def verify_simulation(
    params: dict[str, Any],
    sim: SimulationOutput,
    target_spec_override: dict[str, Any] | None = None,
    thresholds: VerificationThresholds = VerificationThresholds(),
) -> dict[str, Any]:
    """Evaluate ngspice output against strict engineering specs and classify failures."""
    spec = target_spec_override if target_spec_override is not None else params["spec"]
    opamp = params["opamp"]
    s1 = params["stages"]["stage1_noninv_amp"]

    vcc_v = float(spec["vcc_v"])
    target_vbias_v = float(spec["target_vbias_v"])
    target_gain_vv = float(spec["target_gain_vv"])
    target_fc_hz = float(spec["target_fc_hz"])
    vin_pp_v = float(spec["vin_pp_v"])

    voh_limit_v = vcc_v - float(opamp["voh_drop_v"])
    vol_limit_v = float(opamp["vol_offset_v"])

    # 1. DC operating point check
    v_out_dc = float(sim.op.get("v(out)", float("nan")))
    v_bias_dc = float(sim.op.get("v(vbias)", float("nan")))
    dc_err_v = abs(v_out_dc - target_vbias_v)
    dc_tol_v = max(thresholds.dc_bias_abs_v_max, target_vbias_v * thresholds.dc_bias_rel_pct_max / 100.0)
    dc_bias_ok = math.isfinite(v_out_dc) and (dc_err_v <= dc_tol_v)

    # 2. Passband AC gain check
    gain_out_db = float(sim.ac.get("gain_out_pb_db", sim.ac.get("gain_out_pb_db_dat", float("nan"))))
    gain_out_vv = float(10.0 ** (gain_out_db / 20.0)) if math.isfinite(gain_out_db) else float("nan")
    gain_err_pct = (gain_out_vv - target_gain_vv) / target_gain_vv * 100.0 if math.isfinite(gain_out_vv) else float("nan")
    gain_ok = math.isfinite(gain_err_pct) and (abs(gain_err_pct) <= thresholds.gain_err_pct_max)

    # 3. -3 dB cutoff frequency & peaking check
    fc_meas_hz = _pick_fc_hz(sim.ac)
    fc_err_pct = (fc_meas_hz - target_fc_hz) / target_fc_hz * 100.0 if math.isfinite(fc_meas_hz) else float("nan")
    peaking_db = float(sim.ac.get("peaking_db", 0.0))
    stage1_f3db_hz = float(sim.ac.get("stage1_f_3db_hz", float("nan")))
    fc_ok = (
        math.isfinite(fc_err_pct)
        and (abs(fc_err_pct) <= thresholds.fc_err_pct_max)
        and (peaking_db <= thresholds.peaking_db_max)
    )

    # 4. Transient swing, rail headroom & clipping distortion check
    vout_max = float(sim.tran.get("vout_max", sim.tran.get("vout_max_dat_v", float("nan"))))
    vout_min = float(sim.tran.get("vout_min", sim.tran.get("vout_min_dat_v", float("nan"))))
    vout_pp = float(sim.tran.get("vout_pp", sim.tran.get("vout_pp_dat_v", float("nan"))))
    vout_avg = float(sim.tran.get("vout_avg", sim.tran.get("vout_avg_dat_v", float("nan"))))
    vin_pp_meas = float(sim.tran.get("vin_pp", sim.tran.get("vin_pp_dat_v", vin_pp_v)))
    thd_pct = float(sim.tran.get("thd_pct", float("nan")))

    expected_vout_pp = vin_pp_meas * float(s1["gain_actual_vv"])
    vout_pp_err_pct = (
        (vout_pp - expected_vout_pp) / expected_vout_pp * 100.0
        if (math.isfinite(vout_pp) and expected_vout_pp > 0)
        else float("nan")
    )

    margin_to_vcc_v = vcc_v - vout_max
    margin_to_gnd_v = vout_min
    margin_to_voh_v = voh_limit_v - vout_max
    margin_to_vol_v = vout_min - vol_limit_v

    high_rail_ok = (margin_to_vcc_v >= thresholds.supply_rail_margin_v_min) and (
        margin_to_voh_v >= thresholds.opamp_limit_margin_v_min
    )
    low_rail_ok = (margin_to_gnd_v >= thresholds.supply_rail_margin_v_min) and (
        margin_to_vol_v >= thresholds.opamp_limit_margin_v_min
    )
    vout_pp_ok = math.isfinite(vout_pp_err_pct) and (abs(vout_pp_err_pct) <= thresholds.vout_pp_err_pct_max)
    thd_ok = math.isfinite(thd_pct) and (thd_pct <= thresholds.thd_pct_max)
    headroom_clipping_ok = high_rail_ok and low_rail_ok and vout_pp_ok and thd_ok

    # Classify structured failure codes & Chinese human-readable diagnosis
    failure_codes: list[str] = []
    failure_reasons: list[str] = []

    if not dc_bias_ok:
        failure_codes.append("DC_BIAS_DRIFT")
        failure_reasons.append(
            f"直流偏置偏差超限：实测 v(out)_DC={v_out_dc:.4f}V，目标 {target_vbias_v:.4f}V（允许误差 ±{dc_tol_v:.4f}V）。"
        )
    if not gain_ok:
        failure_codes.append("GAIN_ERROR_HIGH")
        failure_reasons.append(
            f"通带增益误差超限：实测 {gain_out_vv:.3f}x ({gain_out_db:.2f} dB)，目标 {target_gain_vv:.3f}x（误差 {gain_err_pct:+.2f}%，门槛 ±{thresholds.gain_err_pct_max:.1f}%）。"
        )
    if not fc_ok:
        if math.isfinite(stage1_f3db_hz) and stage1_f3db_hz < target_fc_hz * 2.5 and fc_meas_hz < target_fc_hz:
            failure_codes.append("GBW_INSUFFICIENT")
            failure_reasons.append(
                f"运放 GBW 不足拖低带宽：第一级实测 -3dB 仅 {stage1_f3db_hz:.1f} Hz，导致总截止频率跌至 {fc_meas_hz:.2f} Hz（目标 {target_fc_hz:.1f} Hz）。"
            )
        else:
            failure_codes.append("FC_ERROR_HIGH")
            failure_reasons.append(
                f"截止频率或峰化超限：实测 fc={fc_meas_hz:.2f} Hz（目标 {target_fc_hz:.1f} Hz，误差 {fc_err_pct:+.2f}%），通带峰化 {peaking_db:.2f} dB。"
            )
    if not high_rail_ok:
        failure_codes.append("CLIPPING_HIGH_RAIL")
        failure_reasons.append(
            f"正半周逼近/顶到运放上限发生削波：vout_max={vout_max:.4f}V，{opamp['part_name']} VOH={voh_limit_v:.3f}V（距 VOH 余量 {margin_to_voh_v:+.4f}V，距 Vcc 余量 {margin_to_vcc_v:+.4f}V）。"
        )
    if not low_rail_ok:
        failure_codes.append("CLIPPING_LOW_RAIL")
        failure_reasons.append(
            f"负半周逼近/顶到运放下限发生削波：vout_min={vout_min:.4f}V，{opamp['part_name']} VOL={vol_limit_v:.3f}V（距 VOL 余量 {margin_to_vol_v:+.4f}V，距 GND 余量 {margin_to_gnd_v:+.4f}V）。"
        )
    if not vout_pp_ok:
        failure_codes.append("VOUT_PP_COMPRESSED")
        failure_reasons.append(
            f"瞬态输出峰峰值异常压缩：实测 {vout_pp:.4f} Vpp，理论线性应为 {expected_vout_pp:.4f} Vpp（误差 {vout_pp_err_pct:+.2f}%）。"
        )
    if not thd_ok:
        failure_codes.append("THD_EXCESSIVE")
        failure_reasons.append(
            f"瞬态波形谐波失真超标：实测 THD={thd_pct:.2f}%（门槛 <= {thresholds.thd_pct_max:.1f}%），存在明显非线性削波。"
        )

    passed = len(failure_codes) == 0

    return {
        "status": "PASS" if passed else "FAIL",
        "opamp": opamp["part_name"],
        "spice_subckt": opamp["spice_subckt"],
        "thresholds": asdict(thresholds),
        "metrics": {
            "vcc_v": vcc_v,
            "v_vbias_dc_v": round(v_bias_dc, 6),
            "v_out_dc_v": round(v_out_dc, 6),
            "gain_out_pb_db": round(gain_out_db, 4),
            "gain_out_pb_vv": round(gain_out_vv, 6),
            "gain_error_pct": round(gain_err_pct, 4),
            "fc_measured_hz": round(fc_meas_hz, 4),
            "fc_error_pct": round(fc_err_pct, 4),
            "peaking_db": round(peaking_db, 4),
            "stage1_f3db_hz": round(stage1_f3db_hz, 2) if math.isfinite(stage1_f3db_hz) else None,
            "vin_pp_v": round(vin_pp_meas, 6),
            "vout_pp_v": round(vout_pp, 6),
            "expected_vout_pp_v": round(expected_vout_pp, 6),
            "vout_pp_error_pct": round(vout_pp_err_pct, 4),
            "vout_max_v": round(vout_max, 6),
            "vout_min_v": round(vout_min, 6),
            "vout_avg_v": round(vout_avg, 6),
            "opamp_voh_v": round(voh_limit_v, 4),
            "opamp_vol_v": round(vol_limit_v, 4),
            "margin_to_voh_v": round(margin_to_voh_v, 4),
            "margin_to_vol_v": round(margin_to_vol_v, 4),
            "margin_to_vcc_v": round(margin_to_vcc_v, 4),
            "margin_to_gnd_v": round(margin_to_gnd_v, 4),
            "thd_pct": round(thd_pct, 4) if math.isfinite(thd_pct) else None,
            "v_noise_out_total_rms_uv": (sim.noise or {}).get("v_noise_out_total_rms_uv"),
            "passband_noise_out_rms_uv": (sim.noise or {}).get("passband_noise_out_rms_uv"),
            "snr_total_db": (sim.noise or {}).get("snr_total_db"),
            "snr_passband_db": (sim.noise or {}).get("snr_passband_db"),
        },
        "noise": sim.noise or {},
        "checks": {
            "dc_bias_ok": dc_bias_ok,
            "gain_ok": gain_ok,
            "fc_ok": fc_ok,
            "high_rail_ok": high_rail_ok,
            "low_rail_ok": low_rail_ok,
            "vout_pp_ok": vout_pp_ok,
            "thd_ok": thd_ok,
            "headroom_clipping_ok": headroom_clipping_ok,
        },
        "failure_codes": failure_codes,
        "failure_reasons": failure_reasons,
    }


def plot_bode(
    params: dict[str, Any],
    sim: SimulationOutput,
    report: dict[str, Any],
    out_png: Path,
    title_suffix: str = "",
) -> Path:
    """Render publication-quality Bode magnitude + phase plot with -3dB annotation."""
    out_png.parent.mkdir(parents=True, exist_ok=True)
    freq = sim.ac_wave["freq_hz"]
    mag_out = sim.ac_wave["mag_out_db"]
    mag_s1 = sim.ac_wave["mag_s1_db"]
    phase_out = sim.ac_wave["phase_out_deg"]

    m = report["metrics"]
    target_fc = float(params["spec"]["target_fc_hz"])
    fc_meas = float(m["fc_measured_hz"])
    pb_db = float(m["gain_out_pb_db"])
    status = report["status"]
    badge_color = "#15803d" if status == "PASS" else "#dc2626"

    fig, (ax1, ax2) = plt.subplots(2, 1, sharex=True, figsize=(9.2, 6.4), gridspec_kw={"height_ratios": [1.35, 1.0]})
    fig.patch.set_facecolor("#ffffff")
    for ax in (ax1, ax2):
        ax.set_facecolor("#f8fafc")
        ax.grid(True, which="major", color="#cbd5e1", linestyle="-", linewidth=0.75, alpha=0.8)
        ax.grid(True, which="minor", color="#e2e8f0", linestyle=":", linewidth=0.5, alpha=0.8)
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)

    ax1.semilogx(freq, mag_s1, color="#94a3b8", linestyle="--", linewidth=1.3, label="Stage 1 Out (Non-Inv Amp)")
    ax1.semilogx(freq, mag_out, color="#0f766e", linewidth=2.3, label="Stage 2 Out (AFE Final)")
    ax1.axhline(pb_db, color="#475569", linestyle=":", linewidth=1.0, alpha=0.85)
    ax1.axhline(pb_db - 3.0103, color="#ea580c", linestyle="--", linewidth=1.1, alpha=0.9, label=f"-3 dB Ref ({pb_db - 3.0103:.2f} dB)")
    ax1.axvline(target_fc, color="#2563eb", linestyle=":", linewidth=1.2, alpha=0.85, label=f"Target fc = {target_fc:.0f} Hz")

    if math.isfinite(fc_meas):
        y_3db = pb_db - 3.0103
        ax1.scatter([fc_meas], [y_3db], color="#dc2626", s=55, zorder=6, edgecolor="white", linewidth=1.2)
        ax1.axvline(fc_meas, color="#dc2626", linestyle="--", linewidth=1.1, alpha=0.85)
        ax1.annotate(
            f"f_-3dB = {fc_meas:.1f} Hz\n(err: {m['fc_error_pct']:+.2f}%)",
            xy=(fc_meas, y_3db),
            xytext=(fc_meas * 2.2, y_3db + 6.0),
            fontsize=9.5,
            fontweight="bold",
            color="#991b1b",
            bbox=dict(boxstyle="round,pad=0.35", facecolor="#fef2f2", edgecolor="#fca5a5", linewidth=1.0),
            arrowprops=dict(arrowstyle="->", color="#dc2626", lw=1.3),
        )

    ax1.set_ylim(pb_db - 55.0, pb_db + 12.0)
    ax1.set_ylabel("Magnitude (dB)", fontsize=10.5, fontweight="bold", color="#1e293b")
    suffix = f" | {title_suffix}" if title_suffix else ""
    ax1.set_title(
        f"AFE Frequency Response (Bode) — {report['opamp']} | Vcc={m['vcc_v']}V{suffix}",
        fontsize=12,
        fontweight="bold",
        color="#0f172a",
        pad=10,
    )
    ax1.legend(loc="lower left", fontsize=8.8, framealpha=0.92, edgecolor="#cbd5e1")

    info_box = (
        f"Status: {status}\n"
        f"Passband Gain: {m['gain_out_pb_vv']:.2f}x ({pb_db:.2f} dB, {m['gain_error_pct']:+.2f}%)\n"
        f"Cutoff f_-3dB: {fc_meas:.1f} Hz ({m['fc_error_pct']:+.2f}%)\n"
        f"Peaking: {m['peaking_db']:.2f} dB"
    )
    ax1.text(
        0.985,
        0.95,
        info_box,
        transform=ax1.transAxes,
        ha="right",
        va="top",
        fontsize=8.8,
        bbox=dict(boxstyle="round,pad=0.45", facecolor="#ffffff", edgecolor=badge_color, linewidth=1.6),
    )

    ax2.semilogx(freq, phase_out, color="#2563eb", linewidth=1.9, label="Phase(Vout)")
    if math.isfinite(fc_meas):
        ax2.axvline(fc_meas, color="#dc2626", linestyle="--", linewidth=1.0, alpha=0.75)
    ax2.set_xlabel("Frequency (Hz)", fontsize=10.5, fontweight="bold", color="#1e293b")
    ax2.set_ylabel("Phase (deg)", fontsize=10.5, fontweight="bold", color="#1e293b")
    ax2.legend(loc="lower left", fontsize=8.8, framealpha=0.92, edgecolor="#cbd5e1")

    fig.tight_layout()
    fig.savefig(out_png, dpi=180)
    plt.close(fig)
    return out_png


def plot_transient(
    params: dict[str, Any],
    sim: SimulationOutput,
    report: dict[str, Any],
    out_png: Path,
    title_suffix: str = "",
) -> Path:
    """Render publication-quality Input vs Output transient plot highlighting rail limits & clipping."""
    out_png.parent.mkdir(parents=True, exist_ok=True)
    time_ms = (sim.tran_wave["time_s"] - float(sim.tran_wave["time_s"][0])) * 1e3
    v_in_mv = sim.tran_wave["v_in"] * 1e3
    v_s1 = sim.tran_wave["v_s1_out"]
    v_out = sim.tran_wave["v_out"]

    m = report["metrics"]
    vcc_v = float(m["vcc_v"])
    voh_v = float(m["opamp_voh_v"])
    vol_v = float(m["opamp_vol_v"])
    vbias_v = float(params["spec"]["target_vbias_v"])
    status = report["status"]
    badge_color = "#15803d" if status == "PASS" else "#dc2626"

    fig, (ax1, ax2) = plt.subplots(2, 1, sharex=True, figsize=(9.2, 6.4), gridspec_kw={"height_ratios": [0.85, 1.45]})
    fig.patch.set_facecolor("#ffffff")
    for ax in (ax1, ax2):
        ax.set_facecolor("#f8fafc")
        ax.grid(True, color="#cbd5e1", linestyle="-", linewidth=0.65, alpha=0.8)
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)

    # Top: Input waveform
    ax1.plot(time_ms, v_in_mv, color="#2563eb", linewidth=1.8, label=f"Input Vin ({m['vin_pp_v']*1e3:.2f} mVpp)")
    ax1.axhline(0.0, color="#64748b", linestyle=":", linewidth=0.9)
    ax1.set_ylabel("Input Vin (mV)", fontsize=10.5, fontweight="bold", color="#1e293b")
    suffix = f" | {title_suffix}" if title_suffix else ""
    ax1.set_title(
        f"AFE Transient Response (Input vs Output) — {report['opamp']} | Vcc={vcc_v}V{suffix}",
        fontsize=12,
        fontweight="bold",
        color="#0f172a",
        pad=10,
    )
    ax1.legend(loc="upper right", fontsize=8.8, framealpha=0.92, edgecolor="#cbd5e1")

    # Bottom: Output waveform + rail swing limits
    ax2.axhspan(voh_v, vcc_v + 0.25, color="#fecaca", alpha=0.45, label=f"{report['opamp']} Clip Zone (>VOH={voh_v:.2f}V)")
    ax2.axhspan(-0.2, vol_v, color="#fecaca", alpha=0.45)
    ax2.axhline(vcc_v, color="#1e293b", linestyle="-.", linewidth=1.0, alpha=0.75, label=f"Vcc = {vcc_v:.2f}V")
    ax2.axhline(voh_v, color="#dc2626", linestyle="--", linewidth=1.3)
    ax2.axhline(vol_v, color="#dc2626", linestyle="--", linewidth=1.1)
    ax2.axhline(vbias_v, color="#64748b", linestyle=":", linewidth=1.0, label=f"Target Vbias = {vbias_v:.2f}V")

    ax2.plot(time_ms, v_s1, color="#94a3b8", linestyle="--", linewidth=1.2, alpha=0.85, label="Stage 1 Out")
    ax2.plot(time_ms, v_out, color="#0f766e" if status == "PASS" else "#b91c1c", linewidth=2.2, label="AFE Output Vout")

    ax2.set_ylim(-0.15, vcc_v + 0.25)
    ax2.set_xlabel("Steady-State Time (ms)", fontsize=10.5, fontweight="bold", color="#1e293b")
    ax2.set_ylabel("Output Voltage (V)", fontsize=10.5, fontweight="bold", color="#1e293b")
    ax2.legend(loc="lower left", fontsize=8.3, ncol=2, framealpha=0.92, edgecolor="#cbd5e1")

    thd_str = f"{m['thd_pct']:.2f}%" if m["thd_pct"] is not None else "N/A"
    codes_str = ", ".join(report["failure_codes"]) if report["failure_codes"] else "NONE"
    info_box = (
        f"Status: {status}\n"
        f"Vout_pp: {m['vout_pp_v']:.3f} V (exp {m['expected_vout_pp_v']:.3f} V)\n"
        f"Vmax / Vmin: {m['vout_max_v']:.3f} V / {m['vout_min_v']:.3f} V\n"
        f"Headroom to VOH/VOL: {m['margin_to_voh_v']:+.3f} V / {m['margin_to_vol_v']:+.3f} V\n"
        f"THD: {thd_str} | Flags: {codes_str}"
    )
    ax2.text(
        0.985,
        0.96,
        info_box,
        transform=ax2.transAxes,
        ha="right",
        va="top",
        fontsize=8.5,
        bbox=dict(boxstyle="round,pad=0.45", facecolor="#ffffff", edgecolor=badge_color, linewidth=1.6),
    )

    fig.tight_layout()
    fig.savefig(out_png, dpi=180)
    plt.close(fig)
    return out_png


def run_verify_and_plot(
    params: dict[str, Any],
    cir_path: Path,
    report_path: Path,
    bode_png_path: Path,
    tran_png_path: Path,
    target_spec_override: dict[str, Any] | None = None,
    thresholds: VerificationThresholds = VerificationThresholds(),
    title_suffix: str = "",
) -> dict[str, Any]:
    """Run ngspice simulation, verify against thresholds, write sim_report.json, and generate plots."""
    f_test_hz = float(params["spec"]["f_test_hz"])
    f_sig_min = float(params["spec"].get("f_sig_min_hz", f_test_hz))
    f_fc_target = float(params["spec"].get("target_fc_hz", 1000.0))
    sim = run_spice_simulation(
        cir_path,
        f_ref_hz=f_test_hz,
        f_test_hz=f_test_hz,
        f_noise_pass_low_hz=max(1.0, min(10.0, f_sig_min * 0.5)),
        f_noise_pass_high_hz=max(f_fc_target, f_test_hz * 2.0),
    )
    report = verify_simulation(params, sim, target_spec_override=target_spec_override, thresholds=thresholds)

    plot_bode(params, sim, report, bode_png_path, title_suffix=title_suffix)
    plot_transient(params, sim, report, tran_png_path, title_suffix=title_suffix)

    report["artifacts"] = {
        "cir_path": str(cir_path.resolve()),
        "bode_plot": str(bode_png_path.resolve()),
        "transient_plot": str(tran_png_path.resolve()),
    }

    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Simulate, verify AFE netlist, and plot Bode/Transient graphs")
    parser.add_argument("--params", type=Path, required=True, help="circuit_params.json path")
    parser.add_argument("--cir", type=Path, required=True, help="Generated .cir netlist path")
    parser.add_argument("--report", type=Path, required=True, help="Output sim_report.json path")
    parser.add_argument("--bode-png", type=Path, required=True, help="Output bode_plot.png path")
    parser.add_argument("--tran-png", type=Path, required=True, help="Output transient_plot.png path")
    args = parser.parse_args()

    params = json.loads(args.params.read_text(encoding="utf-8"))
    report = run_verify_and_plot(
        params=params,
        cir_path=args.cir,
        report_path=args.report,
        bode_png_path=args.bode_png,
        tran_png_path=args.tran_png,
    )
    print(f"STATUS={report['status']} | OpAmp={report['opamp']} | Flags={report['failure_codes']}")
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
