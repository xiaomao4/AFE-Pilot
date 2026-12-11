"""Bench-to-SPICE Physical Probe Fault Inversion Engine (Phase 7A).

Closes the hardware bring-up loop: takes real multimeter / oscilloscope measurements
collected on `TP_VBIAS`, `TP_S1`, and `TP_VOUT`, simulates a 9-hypothesis physical
fault library (1 healthy baseline + 8 real-world assembly/component faults) directly
in `ngspice-47` under the exact bench stimulus, and ranks the Top-3 root causes with
confidence scores, next probe checks, and concrete SMD rework actions.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import copy
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any

import numpy as np

from engine.calc_afe import DEFAULT_PARTS_PATH, PROJECT_ROOT, format_spice_value, load_parts_catalog
from engine.netlist_gen import DEFAULT_MODELS_PATH
from engine.run_sim import ERROR_PATTERNS, resolve_ngspice

DEFAULT_PARAMS_PATH = PROJECT_ROOT / "outputs" / "circuit_params.json"
DEFAULT_DEMO_REPORT_PATH = PROJECT_ROOT / "outputs" / "bench_diagnosis_demo_report.json"


def _sp(val: float) -> str:
    return format_spice_value(val, unit="")


def _build_fault_library(
    base_params: dict[str, Any],
    catalog: dict[str, Any],
) -> list[dict[str, Any]]:
    """Build 9 physical circuit hypotheses (1 healthy + 8 high-frequency bench faults)."""
    p_nom = copy.deepcopy(base_params)
    vcc_nom = float(p_nom["spec"]["vcc_v"])

    # 1. Wrong non-R2R op-amp (LM358) -> positive rail clipping around Vcc - 1.5V
    p_lm358 = copy.deepcopy(base_params)
    p_lm358["opamp"] = copy.deepcopy(catalog["opamps"]["LM358"])

    # 2. VBIAS divider low (R_bias1 10x too large -> VBIAS collapses to ~0.45V)
    p_vb_low = copy.deepcopy(base_params)
    p_vb_low["stages"]["bias_network"]["r_bias1_ohm"] = float(p_vb_low["stages"]["bias_network"]["r_bias1_ohm"]) * 10.0

    # 3. VBIAS divider high (R_bias2 10x too large / cold solder -> VBIAS rises to ~4.55V)
    p_vb_hi = copy.deepcopy(base_params)
    p_vb_hi["stages"]["bias_network"]["r_bias2_ohm"] = float(p_vb_hi["stages"]["bias_network"]["r_bias2_ohm"]) * 10.0

    # 4. Gain resistor wrong decade HIGH (R_f 10x too large -> Stage-1 & VOUT rail-to-rail saturated)
    p_gain_hi = copy.deepcopy(base_params)
    p_gain_hi["stages"]["stage1_noninv_amp"]["rf_ohm"] = float(p_gain_hi["stages"]["stage1_noninv_amp"]["rf_ohm"]) * 10.0

    # 5. Gain resistor wrong decade LOW (R_f 10x too small -> Stage-1 & VOUT ~1/10 amplitude)
    p_gain_lo = copy.deepcopy(base_params)
    p_gain_lo["stages"]["stage1_noninv_amp"]["rf_ohm"] = float(p_gain_lo["stages"]["stage1_noninv_amp"]["rf_ohm"]) / 10.0

    # 6. X7R filter capacitor DC bias derating (~40% effective C -> fc shifts right ~2.5x)
    p_x7r = copy.deepcopy(base_params)
    p_x7r["stages"]["stage2_sallen_key_lpf"]["c_sk1_f"] = float(p_x7r["stages"]["stage2_sallen_key_lpf"]["c_sk1_f"]) * 0.40
    p_x7r["stages"]["stage2_sallen_key_lpf"]["c_sk2_f"] = float(p_x7r["stages"]["stage2_sallen_key_lpf"]["c_sk2_f"]) * 0.40

    # 7. Stage-2 open/short (R_sk1 open 100Meg -> TP_S1 normal, TP_VOUT AC/DC dead)
    p_s2_open = copy.deepcopy(base_params)
    p_s2_open["stages"]["stage2_sallen_key_lpf"]["r_sk1_ohm"] = 1.0e8

    # 8. Power rail sag (VCC sags to 60% nominal due to current limit / LDO dropout)
    p_sag = copy.deepcopy(base_params)
    p_sag["spec"]["vcc_v"] = round(vcc_nom * 0.60, 3)

    return [
        {
            "hypothesis_id": "NOMINAL_HEALTHY",
            "title_cn": "电路工作正常（无明显硬件故障）",
            "prior_penalty": 0.0,
            "symptom_tags": ["normal", "healthy", "clean_sine"],
            "params": p_nom,
            "next_probe_verification": "在 0.1*fc 与 1.0*fc 两个频点核对 TP_VOUT 衰减是否恰好为 -3 dB，确认通过验收。",
            "rework_action": "无需返修；可直接写入校准系数进入 ADS1115 联调。",
        },
        {
            "hypothesis_id": "WRONG_OPAMP_NON_R2R_CLIPPING",
            "title_cn": "运放错贴非轨到轨型号（如 LM358）导致正半周顶轨削波",
            "prior_penalty": 0.03,
            "symptom_tags": ["flat_top_clipping", "top_clipping", "asymmetric_clipping"],
            "params": p_lm358,
            "next_probe_verification": "放大检查 U1 丝印型号并降低输入幅值至一半：若削波消失且峰值上限卡死在 Vcc-1.5V，即可 100% 实锤。",
            "rework_action": "热风枪拆除 U1，更换白名单轨到轨双运放 MCP6002（C116706）或国产平替 TP5552（C139523）。",
        },
        {
            "hypothesis_id": "VBIAS_DIVIDER_FAULT_LOW",
            "title_cn": "虚地偏置分压网络异常偏低（R_BIAS1 阻值偏大/虚焊 或 R_BIAS2 偏小）",
            "prior_penalty": 0.03,
            "symptom_tags": ["bottom_clipping", "vbias_low", "dc_offset_low"],
            "params": p_vb_low,
            "next_probe_verification": "断电用万用表在板核查 R_BIAS1（VCC-VBIAS）与 R_BIAS2（VBIAS-GND）阻值，检查 C_BIAS 是否漏电。",
            "rework_action": "补焊或更换 R_BIAS1 / R_BIAS2 为匹配标称值（1% 0805 电阻），确保 TP_VBIAS 恢复至 Vcc/2 ± 50mV。",
        },
        {
            "hypothesis_id": "VBIAS_DIVIDER_FAULT_HIGH",
            "title_cn": "虚地偏置分压网络异常偏高（R_BIAS2 虚焊开路或阻值偏大）",
            "prior_penalty": 0.03,
            "symptom_tags": ["top_clipping", "vbias_high", "dc_offset_high"],
            "params": p_vb_hi,
            "next_probe_verification": "断电测 TP_VBIAS 对 TP_GND 阻值，确认 R_BIAS2 是否开路或错贴大阻值。",
            "rework_action": "补焊或更换 R_BIAS2 至标称值，复测 TP_VBIAS 直流回到 Vcc/2。",
        },
        {
            "hypothesis_id": "GAIN_RESISTOR_WRONG_DECADE_HIGH",
            "title_cn": "第一级增益电阻错贴数量级（R_F 偏大 10× 或 R_G 偏小 10× 导致双边饱和削波）",
            "prior_penalty": 0.03,
            "symptom_tags": ["symmetric_clipping", "both_rail_clipping", "gain_too_high", "square_wave"],
            "params": p_gain_hi,
            "next_probe_verification": "将信号源输入幅值缩小 10 倍，若 TP_S1 恢复不削波正弦且增益为目标值约 10 倍，即可确认 R_F/R_G 贴错。",
            "rework_action": "核对丝印并更换 R_F / R_G 至正确 1% 0805 标称阻值。",
        },
        {
            "hypothesis_id": "GAIN_RESISTOR_WRONG_DECADE_LOW",
            "title_cn": "第一级增益电阻错贴数量级（R_F 偏小 10× 或 R_G 偏大 10× 导致增益暴跌）",
            "prior_penalty": 0.03,
            "symptom_tags": ["gain_too_low", "weak_signal", "attenuated"],
            "params": p_gain_lo,
            "next_probe_verification": "测量 TP_S1 交流峰峰值与输入比值，并断电核查 R_F 与 R_G 丝印/实测阻值及 C_G 焊接。",
            "rework_action": "更换错贴的 R_F 或 R_G（或补焊虚焊的 C_G），恢复第一级预期增益。",
        },
        {
            "hypothesis_id": "FILTER_CAP_X7R_DC_BIAS_DERATING",
            "title_cn": "二级滤波电容误贴 X7R 材质（直流偏置降额导致截止频率严重右移）",
            "prior_penalty": 0.03,
            "symptom_tags": ["fc_shifted_high", "x7r_derating", "insufficient_attenuation"],
            "params": p_x7r,
            "next_probe_verification": "在 1.0*fc 与 2.0*fc 频点扫频测 TP_VOUT 衰减：若 -3dB 点右移超过 50% 且 TP_S1 正常，即为滤波电容容值跌落。",
            "rework_action": "将 C_SK1、C_SK2 替换为白名单 C0G/NP0 材质贴片电容，消除直流偏置容值漂移。",
        },
        {
            "hypothesis_id": "STAGE2_FEEDBACK_OPEN_OR_SHORT",
            "title_cn": "二级 Sallen-Key 滤波通道开路或短路（R_SK1/R_SK2 虚焊或 C_SK2 对地短路）",
            "prior_penalty": 0.03,
            "symptom_tags": ["stage2_dead", "no_output", "vout_zero", "open_filter"],
            "params": p_s2_open,
            "next_probe_verification": "用示波器沿信号链依次探测 TP_S1 -> R_SK1/R_SK2 中点 -> U1 Pin5 -> TP_VOUT，定位断点或短路点。",
            "rework_action": "补焊虚焊的 R_SK1/R_SK2 或清除 C_SK2 焊盘锡珠短路，复测 TP_VOUT 恢复与 TP_S1 同幅通带输出。",
        },
        {
            "hypothesis_id": "POWER_RAIL_SAG",
            "title_cn": "供电轨跌压或限流触发（VCC 远低于额定电压导致偏置与动态范围同步塌缩）",
            "prior_penalty": 0.03,
            "symptom_tags": ["power_sag", "vcc_low", "current_limit"],
            "params": p_sag,
            "next_probe_verification": "直接用万用表测量 U1 Pin8（VCC）对 TP_GND 真实电压，并检查稳压源电流表是否进入限流状态。",
            "rework_action": "排查供电通路短路/LDO 压差不足问题，将板载 VCC 恢复至额定供电电压后复测。",
        },
    ]


def _simulate_hypothesis_probes(
    hyp: dict[str, Any],
    *,
    vin_pp_v: float,
    freq_hz: float,
    work_dir: Path,
) -> dict[str, Any]:
    """Run fast real ngspice-47 .op + .tran simulation to extract exact TP_VBIAS / TP_S1 / TP_VOUT fingerprint."""
    params = hyp["params"]
    opamp = params["opamp"]
    bias = params["stages"]["bias_network"]
    s1 = params["stages"]["stage1_noninv_amp"]
    s2 = params["stages"]["stage2_sallen_key_lpf"]
    load = params["stages"]["output_load"]

    vcc_v = float(params["spec"]["vcc_v"])
    vin_amp = 0.5 * vin_pp_v
    subckt = opamp["spice_subckt"]
    voh_lim = vcc_v - float(opamp["voh_drop_v"])
    vol_lim = float(opamp["vol_offset_v"])

    period = 1.0 / max(freq_hz, 1.0)
    t_step = period / 80.0
    t_start = 2.0 * period
    t_stop = 5.0 * period

    work_dir.mkdir(parents=True, exist_ok=True)
    tr_name = f"tr_{hyp['hypothesis_id']}.dat"
    cir_path = work_dir / f"hyp_{hyp['hypothesis_id']}.cir"
    lib_posix = DEFAULT_MODELS_PATH.resolve().as_posix()

    if s1.get("rg_ohm") is not None and s1.get("c_g_f") is not None:
        s1_fb = [
            f"R_f s1_out s1_inn {_sp(float(s1['rf_ohm']))}",
            f"R_g s1_inn s1_cg {_sp(float(s1['rg_ohm']))}",
            f"C_g s1_cg 0 {_sp(float(s1['c_g_f']))}",
        ]
    else:
        s1_fb = ["R_f s1_out s1_inn 0"]

    cir_text = "\n".join(
        [
            f"* Bench Fault Hypothesis: {hyp['hypothesis_id']}",
            f'.include "{lib_posix}"',
            f"VCC vcc 0 DC {vcc_v}",
            f"R_bias1 vcc vbias {_sp(float(bias['r_bias1_ohm']))}",
            f"R_bias2 vbias 0 {_sp(float(bias['r_bias2_ohm']))}",
            f"C_bias vbias 0 {_sp(float(bias['c_bias_f']))}",
            f"Vin in 0 DC 0 SIN(0 {vin_amp:.6g} {freq_hz:.6g})",
            f"C_in in s1_inp {_sp(float(s1['c_in_f']))}",
            f"R_in_bias s1_inp vbias {_sp(float(s1['r_in_bias_ohm']))}",
            f"XU1 s1_inp s1_inn vcc 0 s1_out {subckt}",
            *s1_fb,
            f"R_sk1 s1_out sk_mid {_sp(float(s2['r_sk1_ohm']))}",
            f"R_sk2 sk_mid s2_inp {_sp(float(s2['r_sk2_ohm']))}",
            f"C_sk1 sk_mid out {_sp(float(s2['c_sk1_f']))}",
            f"C_sk2 s2_inp 0 {_sp(float(s2['c_sk2_f']))}",
            f"XU2 s2_inp out vcc 0 out {subckt}",
            f"R_load out 0 {_sp(float(load['r_load_ohm']))}",
            ".options reltol=5e-4 abstol=1e-11 vntol=1e-5",
            ".control",
            "set noaskquit",
            "set wr_singlescale",
            "set wr_vecnames",
            "op",
            'echo "OP_VBIAS=" $&v(vbias)',
            'echo "OP_S1=" $&v(s1_out)',
            'echo "OP_VOUT=" $&v(out)',
            f"tran {t_step:.6g} {t_stop:.6g} {t_start:.6g}",
            f"wrdata {tr_name} v(vbias) v(s1_out) v(out)",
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
        timeout=25.0,
    )
    combined = proc.stdout + "\n" + proc.stderr
    if proc.returncode != 0:
        raise RuntimeError(f"ngspice failed for hypothesis {hyp['hypothesis_id']}: {combined[-500:]}")
    for pat in ERROR_PATTERNS:
        if pat.search(combined):
            raise RuntimeError(f"ngspice error {pat.pattern} in {hyp['hypothesis_id']}: {combined[-500:]}")

    def _kv(key: str) -> float:
        m = re.search(rf"{re.escape(key)}\s*=\s*([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)", combined)
        return float(m.group(1)) if m else float("nan")

    arr = np.loadtxt(work_dir / tr_name, skiprows=1)
    vb_w = arr[:, 1]
    s1_w = arr[:, 2]
    vo_w = arr[:, 3]

    def _probe_stats(w: np.ndarray, dc_op: float) -> dict[str, Any]:
        vmax = float(np.max(w))
        vmin = float(np.min(w))
        vpp = vmax - vmin
        vavg = float(np.mean(w))
        # Detect top/bottom rail saturation / flat clipping
        clip_top = (vpp > 0.2) and (vmax >= voh_lim - 0.08) and (
            float(np.mean(w >= vmax - 0.04)) > 0.14 or vmax >= voh_lim - 0.03
        )
        clip_bot = (vpp > 0.2) and (vmin <= vol_lim + 0.08) and (
            float(np.mean(w <= vmin + 0.04)) > 0.14 or vmin <= vol_lim + 0.03
        )
        return {
            "dc_v": round(dc_op if math.isfinite(dc_op) else vavg, 4),
            "avg_v": round(vavg, 4),
            "vpp_v": round(vpp, 4),
            "vmax_v": round(vmax, 4),
            "vmin_v": round(vmin, 4),
            "clipping_top": bool(clip_top),
            "clipping_bottom": bool(clip_bot),
        }

    return {
        "TP_VBIAS": {
            "dc_v": round(_kv("OP_VBIAS"), 4),
            "vpp_v": round(float(np.max(vb_w) - np.min(vb_w)), 4),
        },
        "TP_S1": _probe_stats(s1_w, _kv("OP_S1")),
        "TP_VOUT": _probe_stats(vo_w, _kv("OP_VOUT")),
        "vcc_effective_v": vcc_v,
        "opamp_used": opamp["part_name"],
    }


def _score_hypothesis(
    observed_probes: dict[str, dict[str, Any]],
    observed_symptoms: list[str],
    sim_fingerprint: dict[str, Any],
    hyp: dict[str, Any],
    vcc_scale: float,
) -> tuple[float, dict[str, Any]]:
    """Compute weighted normalized residual between observed bench probes and simulated SPICE fingerprint."""
    sq_sum = 0.0
    w_sum = 0.0
    comparisons: dict[str, dict[str, Any]] = {}

    field_weights = {
        "dc_v": 1.6,
        "vpp_v": 1.4,
        "vmax_v": 1.5,
        "vmin_v": 1.5,
    }
    norm_v = max(vcc_scale, 1.0)

    for tp_name in ("TP_VBIAS", "TP_S1", "TP_VOUT"):
        obs = observed_probes.get(tp_name)
        sim = sim_fingerprint.get(tp_name)
        if not isinstance(obs, dict) or not isinstance(sim, dict):
            continue
        tp_cmp: dict[str, Any] = {}
        for fld, w in field_weights.items():
            if fld in obs and obs[fld] is not None and fld in sim:
                ov = float(obs[fld])
                sv = float(sim[fld])
                # For DC comparison under clipping, compare against average or op DC (closest physical meaning)
                if fld == "dc_v" and "avg_v" in sim:
                    err = min(abs(ov - sv), abs(ov - float(sim["avg_v"])))
                else:
                    err = abs(ov - sv)
                rel = err / norm_v
                sq_sum += w * (rel ** 2)
                w_sum += w
                tp_cmp[fld] = {"observed": round(ov, 4), "simulated": round(sv, 4), "abs_err_v": round(err, 4)}
        for b_fld in ("clipping_top", "clipping_bottom"):
            if b_fld in obs and obs[b_fld] is not None and b_fld in sim:
                ob = bool(obs[b_fld])
                sb = bool(sim[b_fld])
                mismatch = 0.0 if ob == sb else 0.35
                sq_sum += 1.2 * (mismatch ** 2)
                w_sum += 1.2
                tp_cmp[b_fld] = {"observed": ob, "simulated": sb, "match": ob == sb}
        if tp_cmp:
            comparisons[tp_name] = tp_cmp

    rmse = math.sqrt(sq_sum / max(w_sum, 1e-9))

    # Optional qualitative symptom tag bonus / penalty
    sym_set = {str(s).strip().lower() for s in observed_symptoms if str(s).strip()}
    hyp_tags = {str(t).lower() for t in hyp.get("symptom_tags") or []}
    sym_bonus = -0.025 if (sym_set and (sym_set & hyp_tags)) else 0.0

    total_cost = max(0.0, rmse + float(hyp.get("prior_penalty", 0.0)) + sym_bonus)
    return round(total_cost, 5), comparisons


def diagnose_bench_measurements(
    measurements: dict[str, Any],
    *,
    params: dict[str, Any] | None = None,
    params_path: Path = DEFAULT_PARAMS_PATH,
    parts_path: Path = DEFAULT_PARTS_PATH,
    top_k: int = 3,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Invert real bench probe measurements against ngspice-47 fault simulations and return Top-K root causes."""
    if not isinstance(measurements, dict):
        raise ValueError("measurements must be a JSON object.")
    probes_raw = measurements.get("probes")
    if not isinstance(probes_raw, dict) or not probes_raw:
        raise ValueError("measurements.probes must be a non-empty object (keys: TP_VBIAS, TP_S1, TP_VOUT).")

    # Normalize probe keys to uppercase
    probes = {str(k).strip().upper(): v for k, v in probes_raw.items() if isinstance(v, dict)}
    if not any(k in probes for k in ("TP_VBIAS", "TP_S1", "TP_VOUT")):
        raise ValueError("measurements.probes must contain at least one of TP_VBIAS, TP_S1, TP_VOUT.")

    base_params = copy.deepcopy(params) if params is not None else json.loads(params_path.read_text(encoding="utf-8"))
    catalog = load_parts_catalog(parts_path)

    stim = measurements.get("stimulus") or {}
    vcc_v = float(stim.get("vcc_v", base_params["spec"]["vcc_v"]))
    vin_pp_v = float(stim.get("vin_pp_v", base_params["spec"]["vin_pp_v"]))
    freq_hz = float(stim.get("freq_hz", base_params["spec"]["f_test_hz"]))
    base_params["spec"]["vcc_v"] = vcc_v
    base_params["spec"]["vin_pp_v"] = vin_pp_v
    base_params["spec"]["f_test_hz"] = freq_hz

    symptoms = list(measurements.get("symptoms") or [])
    hypotheses = _build_fault_library(base_params, catalog)

    tmp_ctx = tempfile.TemporaryDirectory(prefix="afe_bench_dbg_") if work_dir is None else None
    wdir = Path(tmp_ctx.name) if tmp_ctx is not None else Path(work_dir)
    wdir.mkdir(parents=True, exist_ok=True)
    try:
        def _eval_one(h: dict[str, Any]) -> dict[str, Any]:
            fp = _simulate_hypothesis_probes(
                h,
                vin_pp_v=vin_pp_v,
                freq_hz=freq_hz,
                work_dir=wdir / h["hypothesis_id"],
            )
            cost, cmp_detail = _score_hypothesis(probes, symptoms, fp, h, vcc_v)
            return {
                "hypothesis_id": h["hypothesis_id"],
                "title_cn": h["title_cn"],
                "residual_score": cost,
                "simulated_fingerprint": fp,
                "probe_comparison": cmp_detail,
                "next_probe_verification": h["next_probe_verification"],
                "rework_action": h["rework_action"],
            }

        with ThreadPoolExecutor(max_workers=4) as pool:
            scored = list(pool.map(_eval_one, hypotheses))
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()

    scored.sort(key=lambda r: r["residual_score"])

    # Convert residual scores to calibrated softmax confidence percentages (temperature = 0.08)
    temp = 0.08
    min_c = scored[0]["residual_score"]
    weights = [math.exp(-(r["residual_score"] - min_c) / temp) for r in scored]
    total_w = sum(weights) or 1.0
    for r, wt in zip(scored, weights):
        r["confidence_pct"] = round(wt / total_w * 100.0, 2)

    k = max(1, min(int(top_k), len(scored)))
    top_ranked = scored[:k]
    top1 = top_ranked[0]

    return {
        "schema_version": "1.0.0",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "stimulus": {"vcc_v": vcc_v, "vin_pp_v": vin_pp_v, "freq_hz": freq_hz},
        "observed_probes": probes,
        "observed_symptoms": symptoms,
        "hypotheses_evaluated": len(scored),
        "simulator": "ngspice-47",
        "top_diagnosis": {
            "hypothesis_id": top1["hypothesis_id"],
            "title_cn": top1["title_cn"],
            "confidence_pct": top1["confidence_pct"],
            "residual_score": top1["residual_score"],
            "is_healthy": top1["hypothesis_id"] == "NOMINAL_HEALTHY",
            "next_probe_verification": top1["next_probe_verification"],
            "rework_action": top1["rework_action"],
        },
        "ranked_candidates": top_ranked,
    }


def run_bench_diagnosis_demo(
    *,
    params_path: Path = DEFAULT_PARAMS_PATH,
    out_json: Path = DEFAULT_DEMO_REPORT_PATH,
) -> dict[str, Any]:
    """Run 3 representative real-world hardware fault inversion cases and save structured demo report."""
    cases = [
        {
            "case_id": "case_1_wrong_opamp_lm358_clipping",
            "description": "5V 单电源误贴 LM358：TP_VBIAS=2.50V 正常，但 TP_S1 与 TP_VOUT 顶部被削平在 ~3.48V",
            "measurements": {
                "stimulus": {"vcc_v": 5.0, "vin_pp_v": 0.084, "freq_hz": 100.0},
                "probes": {
                    "TP_VBIAS": {"dc_v": 2.50},
                    "TP_S1": {"dc_v": 2.50, "vpp_v": 3.05, "vmax_v": 3.49, "vmin_v": 0.44, "clipping_top": True, "clipping_bottom": False},
                    "TP_VOUT": {"dc_v": 2.50, "vpp_v": 3.04, "vmax_v": 3.49, "vmin_v": 0.45, "clipping_top": True, "clipping_bottom": False},
                },
                "symptoms": ["flat_top_clipping"],
            },
        },
        {
            "case_id": "case_2_vbias_divider_low",
            "description": "R_BIAS1 虚焊/错贴大阻值：TP_VBIAS 跌落至 0.46V，TP_S1 与 TP_VOUT 严重削底",
            "measurements": {
                "stimulus": {"vcc_v": 5.0, "vin_pp_v": 0.084, "freq_hz": 100.0},
                "probes": {
                    "TP_VBIAS": {"dc_v": 0.46},
                    "TP_S1": {"dc_v": 0.46, "vpp_v": 2.45, "vmax_v": 2.48, "vmin_v": 0.03, "clipping_top": False, "clipping_bottom": True},
                    "TP_VOUT": {"dc_v": 0.46, "vpp_v": 2.42, "vmax_v": 2.45, "vmin_v": 0.03, "clipping_top": False, "clipping_bottom": True},
                },
                "symptoms": ["bottom_clipping", "vbias_low"],
            },
        },
        {
            "case_id": "case_3_gain_resistor_wrong_decade_low",
            "description": "R_F 贴错小了一个数量级：TP_VBIAS=2.50V 正常，但 TP_S1 与 TP_VOUT 输出仅 ~0.48 Vpp（正常应 ~4.15 Vpp）",
            "measurements": {
                "stimulus": {"vcc_v": 5.0, "vin_pp_v": 0.084, "freq_hz": 100.0},
                "probes": {
                    "TP_VBIAS": {"dc_v": 2.50},
                    "TP_S1": {"dc_v": 2.50, "vpp_v": 0.49, "vmax_v": 2.75, "vmin_v": 2.25, "clipping_top": False, "clipping_bottom": False},
                    "TP_VOUT": {"dc_v": 2.50, "vpp_v": 0.49, "vmax_v": 2.75, "vmin_v": 2.25, "clipping_top": False, "clipping_bottom": False},
                },
                "symptoms": ["gain_too_low"],
            },
        },
    ]

    results = []
    for c in cases:
        diag = diagnose_bench_measurements(c["measurements"], params_path=params_path, top_k=3)
        results.append(
            {
                "case_id": c["case_id"],
                "description": c["description"],
                "diagnosis": diag,
            }
        )

    bundle = {
        "schema_version": "1.0.0",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "case_count": len(results),
        "cases": results,
    }
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(bundle, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return bundle


def main() -> int:
    parser = argparse.ArgumentParser(description="AFE-Pilot Bench-to-SPICE Physical Fault Inversion Engine.")
    parser.add_argument("--measurements-json", type=Path, default=None, help="Optional JSON file with bench measurements.")
    parser.add_argument("--params", type=Path, default=DEFAULT_PARAMS_PATH)
    parser.add_argument("--out-json", type=Path, default=DEFAULT_DEMO_REPORT_PATH)
    args = parser.parse_args()

    if args.measurements_json is not None:
        meas = json.loads(args.measurements_json.read_text(encoding="utf-8"))
        res = diagnose_bench_measurements(meas, params_path=args.params)
        args.out_json.parent.mkdir(parents=True, exist_ok=True)
        args.out_json.write_text(json.dumps(res, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(json.dumps(res, indent=2, ensure_ascii=False))
    else:
        bundle = run_bench_diagnosis_demo(params_path=args.params, out_json=args.out_json)
        print(json.dumps(bundle, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
