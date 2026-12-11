"""Deterministic two-stage single-supply AFE calculator and E24/0805 standard-part matcher.

Topology (V1):
  Stage 0: Single-supply virtual ground divider + bypass capacitor (Vbias)
  Stage 1: AC-coupled non-inverting amplifier (gain G = 1 + Rf/Rg, DC gain = 1)
  Stage 2: Unity-gain 2nd-order Sallen-Key Butterworth LPF (fc, Q = 1/sqrt(2))
"""

from __future__ import annotations

import argparse
import json
import math
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PARTS_PATH = PROJECT_ROOT / "configs" / "jlc_basic_parts.json"
Q_BUTTERWORTH = 1.0 / math.sqrt(2.0)


@dataclass(frozen=True)
class AFESpec:
    """Structured AFE design requirements."""

    vin_pp_v: float
    f_sig_min_hz: float
    f_sig_max_hz: float
    target_gain_vv: float
    target_fc_hz: float
    vcc_v: float
    target_vbias_v: float
    f_test_hz: float | None = None
    opamp: str = "auto"  # "auto" | "LM358" | "MCP6002"
    r_load_ohm: float = 100_000.0

    def validate(self) -> None:
        if self.vin_pp_v <= 0:
            raise ValueError("vin_pp_v must be > 0")
        if self.f_sig_min_hz <= 0 or self.f_sig_max_hz < self.f_sig_min_hz:
            raise ValueError("Signal frequency range must satisfy 0 < f_sig_min_hz <= f_sig_max_hz")
        if self.target_gain_vv < 1.0:
            raise ValueError("target_gain_vv must be >= 1.0 for non-inverting amplifier")
        if self.target_fc_hz <= 0:
            raise ValueError("target_fc_hz must be > 0")
        if self.vcc_v <= 0:
            raise ValueError("vcc_v must be > 0")
        if not (0.0 < self.target_vbias_v < self.vcc_v):
            raise ValueError("target_vbias_v must lie strictly between 0 and vcc_v")
        if self.r_load_ohm <= 0:
            raise ValueError("r_load_ohm must be > 0")


def load_parts_catalog(parts_path: Path = DEFAULT_PARTS_PATH) -> dict[str, Any]:
    with parts_path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def build_e24_resistor_table(catalog: dict[str, Any]) -> list[float]:
    res_cfg = catalog["resistors"]
    mantissas = [float(m) for m in res_cfg["e24_mantissas"]]
    decades = [float(d) for d in res_cfg["decades_ohm"]]
    values = {round(m * d, 6) for d in decades for m in mantissas}
    for extra in res_cfg.get("extra_values_ohm", []):
        values.add(float(extra))
    return sorted(values)


def snap_resistor(target_ohm: float, e24_values: list[float]) -> float:
    return min(e24_values, key=lambda v: abs(math.log(v / target_ohm)))


def snap_capacitor_up(target_f: float, cap_items: list[dict[str, Any]], max_f: float = 2.2e-5) -> dict[str, Any]:
    eligible = [c for c in cap_items if float(c["value_f"]) <= max_f]
    above = [c for c in eligible if float(c["value_f"]) >= target_f]
    if above:
        return min(above, key=lambda c: float(c["value_f"]))
    return max(eligible, key=lambda c: float(c["value_f"]))


def format_spice_value(value: float, unit: str = "") -> str:
    """Format a positive physical value into compact SPICE notation (e.g. 6.8k, 22n, 10u)."""
    prefixes = [
        (1e6, "Meg"),
        (1e3, "k"),
        (1.0, ""),
        (1e-3, "m"),
        (1e-6, "u"),
        (1e-9, "n"),
        (1e-12, "p"),
    ]
    abs_v = abs(value)
    for scale, prefix in prefixes:
        if abs_v >= scale * 0.999999:
            scaled = value / scale
            if abs(scaled - round(scaled)) < 1e-6:
                num_str = str(int(round(scaled)))
            else:
                num_str = f"{scaled:.4g}"
            return f"{num_str}{prefix}{unit}"
    return f"{value:.4g}{unit}"


def select_bias_divider(vcc_v: float, target_vbias_v: float, e24_values: list[float]) -> dict[str, Any]:
    ratio_target = target_vbias_v / vcc_v
    candidates = [r for r in e24_values if 1_000.0 <= r <= 100_000.0]

    # Fast exact path for mid-supply virtual ground
    if abs(ratio_target - 0.5) < 1e-6 and 10_000.0 in candidates:
        rb1 = rb2 = 10_000.0
    else:
        best_cost = float("inf")
        rb1 = rb2 = 10_000.0
        for r1 in candidates:
            r2_ideal = r1 * ratio_target / (1.0 - ratio_target)
            r2 = snap_resistor(r2_ideal, candidates)
            actual_v = vcc_v * r2 / (r1 + r2)
            rel_err = abs(actual_v - target_vbias_v) / target_vbias_v
            # Mild preference for total divider impedance near 20k ohm
            imp_pen = 0.002 * abs(math.log10((r1 + r2) / 20_000.0))
            cost = rel_err + imp_pen
            if cost < best_cost:
                best_cost = cost
                rb1, rb2 = r1, r2

    actual_vbias_v = vcc_v * rb2 / (rb1 + rb2)
    r_th_ohm = (rb1 * rb2) / (rb1 + rb2)
    return {
        "r_bias1_ohm": rb1,
        "r_bias2_ohm": rb2,
        "r_thevenin_ohm": round(r_th_ohm, 3),
        "vbias_actual_v": round(actual_vbias_v, 6),
        "vbias_error_pct": round((actual_vbias_v - target_vbias_v) / target_vbias_v * 100.0, 4),
    }


def select_stage1_gain_resistors(target_gain_vv: float, e24_values: list[float]) -> dict[str, Any]:
    """Globally search E24 pairs (Rf, Rg) minimizing |1 + Rf/Rg - target_gain_vv|."""
    if abs(target_gain_vv - 1.0) < 1e-6:
        return {
            "rg_ohm": None,
            "rf_ohm": 0.0,
            "rf_theoretical_ohm": 0.0,
            "gain_actual_vv": 1.0,
            "gain_actual_db": 0.0,
            "gain_error_pct": 0.0,
        }

    rg_pool = [r for r in e24_values if 1_000.0 <= r <= 10_000.0]
    rf_pool = [r for r in e24_values if 1_000.0 <= r <= 510_000.0]

    best_cost = float("inf")
    best_pair = (rg_pool[0], rf_pool[0])
    for rg in rg_pool:
        rf_ideal = rg * (target_gain_vv - 1.0)
        if rf_ideal < rf_pool[0] * 0.5 or rf_ideal > rf_pool[-1] * 2.0:
            continue
        rf = snap_resistor(rf_ideal, rf_pool)
        gain_act = 1.0 + rf / rg
        rel_err = abs(gain_act - target_gain_vv) / target_gain_vv
        # Tiny tie-breaker favoring Rg near 2k-6.8k (balanced noise vs op-amp load)
        tie_break = 0.0005 * abs(math.log10(rg / 3_300.0))
        cost = rel_err + tie_break
        if cost < best_cost:
            best_cost = cost
            best_pair = (rg, rf)

    rg_sel, rf_sel = best_pair
    gain_actual = 1.0 + rf_sel / rg_sel
    return {
        "rg_ohm": rg_sel,
        "rf_ohm": rf_sel,
        "rf_theoretical_ohm": round(rg_sel * (target_gain_vv - 1.0), 3),
        "gain_actual_vv": round(gain_actual, 6),
        "gain_actual_db": round(20.0 * math.log10(gain_actual), 4),
        "gain_error_pct": round((gain_actual - target_gain_vv) / target_gain_vv * 100.0, 4),
    }


def select_sallen_key_butterworth(
    target_fc_hz: float,
    e24_values: list[float],
    cap_items: list[dict[str, Any]],
) -> dict[str, Any]:
    """Jointly match standard 0805 capacitors and E24 resistors for unity-gain 2nd-order Butterworth LPF.

    For K = 1 Sallen-Key LPF:
      fc = 1 / (2*pi*sqrt(R1*R2*C1*C2))
      Q  = sqrt(R1*R2*C1*C2) / (C2*(R1 + R2))
    Exact Butterworth (Q = 1/sqrt(2)) requires m = C1/C2 >= 2.0, giving:
      R1 + R2 = sqrt(2) / (2*pi*fc*C2),   R1*R2 = 1 / ((2*pi*fc)^2 * C1 * C2)
    """
    w0 = 2.0 * math.pi * target_fc_hz
    r_pool = [r for r in e24_values if 1_000.0 <= r <= 200_000.0]
    c_pool = [c for c in cap_items if 1.0e-9 <= float(c["value_f"]) <= 2.2e-7]

    best_cost = float("inf")
    best: dict[str, Any] | None = None

    for c2_item in c_pool:
        c2 = float(c2_item["value_f"])
        for c1_item in c_pool:
            c1 = float(c1_item["value_f"])
            ratio_m = c1 / c2
            if ratio_m < 2.0 - 1e-9 or ratio_m > 5.0:
                continue

            # Exact real roots for R1, R2 at Butterworth Q = 1/sqrt(2)
            r_sum = math.sqrt(2.0) / (w0 * c2)
            r_prod = 1.0 / (w0 * w0 * c1 * c2)
            disc = max(0.0, r_sum * r_sum - 4.0 * r_prod)
            r1_th = 0.5 * (r_sum + math.sqrt(disc))
            r2_th = 0.5 * (r_sum - math.sqrt(disc))
            if r2_th < 500.0 or r1_th > 400_000.0:
                continue

            # Check immediate E24 neighbors around (r1_th, r2_th)
            idx1 = min(range(len(r_pool)), key=lambda i: abs(math.log(r_pool[i] / r1_th)))
            idx2 = min(range(len(r_pool)), key=lambda i: abs(math.log(r_pool[i] / r2_th)))
            cand_r1 = [r_pool[i] for i in range(max(0, idx1 - 1), min(len(r_pool), idx1 + 2))]
            cand_r2 = [r_pool[i] for i in range(max(0, idx2 - 1), min(len(r_pool), idx2 + 2))]

            for r1 in cand_r1:
                for r2 in cand_r2:
                    fc_act = 1.0 / (2.0 * math.pi * math.sqrt(r1 * r2 * c1 * c2))
                    q_act = math.sqrt(r1 * r2 * c1 * c2) / (c2 * (r1 + r2))
                    fc_err = abs(fc_act - target_fc_hz) / target_fc_hz
                    q_err = abs(q_act - Q_BUTTERWORTH) / Q_BUTTERWORTH
                    # Slight preference for C0G caps and resistors in 2k-50k range
                    c0g_bonus = 0.0 if (c1_item["dielectric"] == "C0G" and c2_item["dielectric"] == "C0G") else 0.004
                    r_pen = 0.002 * (abs(math.log10(r1 / 10_000.0)) + abs(math.log10(r2 / 10_000.0)))
                    cost = fc_err + 1.5 * q_err + c0g_bonus + r_pen
                    if cost < best_cost:
                        best_cost = cost
                        best = {
                            "r_sk1_ohm": r1,
                            "r_sk2_ohm": r2,
                            "c_sk1_f": c1,
                            "c_sk2_f": c2,
                            "c_sk1_label": c1_item["label"],
                            "c_sk2_label": c2_item["label"],
                            "c_sk1_dielectric": c1_item["dielectric"],
                            "c_sk2_dielectric": c2_item["dielectric"],
                            "theoretical_equal_r_ohm": round(1.0 / (w0 * math.sqrt(2.0) * c2), 3),
                            "theoretical_r_sk1_ohm": round(r1_th, 3),
                            "theoretical_r_sk2_ohm": round(r2_th, 3),
                            "fc_actual_hz": round(fc_act, 4),
                            "fc_error_pct": round((fc_act - target_fc_hz) / target_fc_hz * 100.0, 4),
                            "q_target": round(Q_BUTTERWORTH, 6),
                            "q_actual": round(q_act, 6),
                            "q_error_pct": round((q_act - Q_BUTTERWORTH) / Q_BUTTERWORTH * 100.0, 4),
                        }

    if best is None:
        raise RuntimeError(f"Could not find standard 0805/E24 Sallen-Key solution for fc={target_fc_hz} Hz")
    return best


def evaluate_opamp_prechecks(
    spec: AFESpec,
    opamp_cfg: dict[str, Any],
    gain_actual_vv: float,
    vbias_actual_v: float,
) -> dict[str, Any]:
    warnings: list[str] = []
    errors: list[str] = []

    vcc_min = float(opamp_cfg["vcc_min_v"])
    vcc_max = float(opamp_cfg["vcc_max_v"])
    supply_ok = vcc_min <= spec.vcc_v <= vcc_max
    if not supply_ok:
        errors.append(
            f"Supply Vcc={spec.vcc_v}V out of {opamp_cfg['part_name']} range [{vcc_min}V, {vcc_max}V]."
        )

    gbw_hz = float(opamp_cfg["gbw_hz"])
    f_ref_hz = max(spec.target_fc_hz, spec.f_sig_max_hz)
    stage1_fcl_hz = gbw_hz / gain_actual_vv
    stage1_gbw_margin = stage1_fcl_hz / f_ref_hz
    stage2_gbw_margin = gbw_hz / spec.target_fc_hz
    gbw_ok = stage1_gbw_margin >= 10.0 and stage2_gbw_margin >= 20.0
    if stage1_gbw_margin < 5.0:
        errors.append(
            f"Insufficient GBW: Stage-1 closed-loop BW={stage1_fcl_hz:.1f} Hz (<5x target {f_ref_hz:.1f} Hz)."
        )
    elif not gbw_ok:
        warnings.append(
            f"Tight GBW margin: Stage-1 f_cl={stage1_fcl_hz:.1f} Hz ({stage1_gbw_margin:.1f}x target {f_ref_hz:.1f} Hz; >=10x recommended)."
        )

    voh_v = spec.vcc_v - float(opamp_cfg["voh_drop_v"])
    vol_v = float(opamp_cfg["vol_offset_v"])
    vout_pp_expected_v = spec.vin_pp_v * gain_actual_vv
    vout_peak_high_v = vbias_actual_v + 0.5 * vout_pp_expected_v
    vout_peak_low_v = vbias_actual_v - 0.5 * vout_pp_expected_v
    high_headroom_v = voh_v - vout_peak_high_v
    low_headroom_v = vout_peak_low_v - vol_v
    swing_ok = high_headroom_v >= 0.05 and low_headroom_v >= 0.05
    clipping_risk = high_headroom_v < 0.0 or low_headroom_v < 0.0
    if clipping_risk:
        errors.append(
            f"Output clipping predicted for {opamp_cfg['part_name']}: expected [{vout_peak_low_v:.3f}V, {vout_peak_high_v:.3f}V] exceeds swing [{vol_v:.3f}V, {voh_v:.3f}V]."
        )
    elif not swing_ok:
        warnings.append(
            f"Low rail headroom (<50 mV): high={high_headroom_v*1e3:.1f} mV, low={low_headroom_v*1e3:.1f} mV."
        )

    vicm_max_v = spec.vcc_v - float(opamp_cfg["vicm_max_drop_v"])
    vicm_min_v = float(opamp_cfg["vicm_min_offset_v"])
    vin_cm_high_v = vbias_actual_v + 0.5 * spec.vin_pp_v
    vin_cm_low_v = vbias_actual_v - 0.5 * spec.vin_pp_v
    # Stage 2 input sees full amplified swing around Vbias
    s2_cm_high_v = vout_peak_high_v
    s2_cm_low_v = vout_peak_low_v
    input_cm_ok = (
        vicm_min_v <= vin_cm_low_v <= vin_cm_high_v <= vicm_max_v
        and vicm_min_v <= s2_cm_low_v <= s2_cm_high_v <= vicm_max_v
    )
    if not input_cm_ok:
        errors.append(
            f"Input common-mode violation on {opamp_cfg['part_name']}: Stage-2 input [{s2_cm_low_v:.3f}V, {s2_cm_high_v:.3f}V] outside [{vicm_min_v:.3f}V, {vicm_max_v:.3f}V]."
        )

    sr_required_v_per_us = math.pi * f_ref_hz * vout_pp_expected_v * 1e-6
    sr_limit_v_per_us = float(opamp_cfg["slew_rate_v_per_us"])
    slew_ok = sr_required_v_per_us <= 0.5 * sr_limit_v_per_us
    if sr_required_v_per_us > sr_limit_v_per_us:
        errors.append(
            f"Slew-rate violation: required {sr_required_v_per_us:.4f} V/us > limit {sr_limit_v_per_us:.3f} V/us."
        )
    elif not slew_ok:
        warnings.append(
            f"Tight slew-rate margin: required {sr_required_v_per_us:.4f} V/us vs limit {sr_limit_v_per_us:.3f} V/us."
        )

    return {
        "opamp_evaluated": opamp_cfg["part_name"],
        "overall_pass": len(errors) == 0,
        "supply": {"ok": supply_ok, "vcc_v": spec.vcc_v, "range_v": [vcc_min, vcc_max]},
        "gbw": {
            "ok": gbw_ok,
            "gbw_hz": gbw_hz,
            "stage1_fcl_hz": round(stage1_fcl_hz, 2),
            "stage1_margin_ratio": round(stage1_gbw_margin, 2),
            "stage2_margin_ratio": round(stage2_gbw_margin, 2),
        },
        "swing": {
            "ok": swing_ok,
            "clipping_risk": clipping_risk,
            "vout_pp_expected_v": round(vout_pp_expected_v, 6),
            "vout_range_expected_v": [round(vout_peak_low_v, 4), round(vout_peak_high_v, 4)],
            "opamp_swing_limit_v": [round(vol_v, 4), round(voh_v, 4)],
            "headroom_low_v": round(low_headroom_v, 4),
            "headroom_high_v": round(high_headroom_v, 4),
        },
        "input_cm": {
            "ok": input_cm_ok,
            "stage2_cm_range_v": [round(s2_cm_low_v, 4), round(s2_cm_high_v, 4)],
            "opamp_vicm_limit_v": [round(vicm_min_v, 4), round(vicm_max_v, 4)],
        },
        "slew_rate": {
            "ok": slew_ok,
            "required_v_per_us": round(sr_required_v_per_us, 6),
            "limit_v_per_us": sr_limit_v_per_us,
        },
        "warnings": warnings,
        "errors": errors,
    }


def select_opamp(
    spec: AFESpec,
    catalog: dict[str, Any],
    gain_actual_vv: float,
    vbias_actual_v: float,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, dict[str, Any]]]:
    opamps = catalog["opamps"]
    all_evals = {
        name: evaluate_opamp_prechecks(spec, cfg, gain_actual_vv, vbias_actual_v)
        for name, cfg in opamps.items()
    }

    if spec.opamp != "auto":
        if spec.opamp not in opamps:
            raise ValueError(f"Unknown op-amp '{spec.opamp}'. Available: {list(opamps.keys())}")
        return opamps[spec.opamp], all_evals[spec.opamp], all_evals

    # Prefer passing op-amp with best rail headroom (keep v1.0 mainstream baseline MCP6002 for <=6V when passing)
    passing = [name for name, ev in all_evals.items() if ev["overall_pass"]]
    if passing:
        if spec.vcc_v <= 6.0 and "MCP6002" in passing:
            return opamps["MCP6002"], all_evals["MCP6002"], all_evals
        best_name = max(
            passing,
            key=lambda n: (
                min(all_evals[n]["swing"]["headroom_low_v"], all_evals[n]["swing"]["headroom_high_v"]),
                all_evals[n]["gbw"]["stage1_margin_ratio"],
            ),
        )
        return opamps[best_name], all_evals[best_name], all_evals

    # Fallback: pick candidate with fewest errors
    best_name = min(all_evals.keys(), key=lambda n: len(all_evals[n]["errors"]))
    return opamps[best_name], all_evals[best_name], all_evals


def design_afe(spec: AFESpec, parts_path: Path = DEFAULT_PARTS_PATH) -> dict[str, Any]:
    """Run deterministic calculation + E24/0805 matching + op-amp pre-checks."""
    spec.validate()
    catalog = load_parts_catalog(parts_path)
    e24_values = build_e24_resistor_table(catalog)
    cap_items = catalog["capacitors"]["standard_values_f"]

    # 1. Stage 0: Virtual ground divider + bypass cap
    bias = select_bias_divider(spec.vcc_v, spec.target_vbias_v, e24_values)
    f_hp_target_hz = min(spec.f_sig_min_hz / 20.0, spec.target_fc_hz / 100.0)
    f_hp_target_hz = max(0.5, min(f_hp_target_hz, 20.0))

    c_bias_th_f = 1.0 / (2.0 * math.pi * bias["r_thevenin_ohm"] * f_hp_target_hz)
    c_bias_item = snap_capacitor_up(max(c_bias_th_f, 1.0e-5), cap_items)
    f_bias_pole_hz = 1.0 / (2.0 * math.pi * bias["r_thevenin_ohm"] * float(c_bias_item["value_f"]))

    # 2. Stage 1: AC-coupled non-inverting amplifier
    r_in_bias_ohm = snap_resistor(100_000.0, e24_values)
    c_in_th_f = 1.0 / (2.0 * math.pi * r_in_bias_ohm * f_hp_target_hz)
    c_in_item = snap_capacitor_up(c_in_th_f, cap_items)
    f_hp_in_hz = 1.0 / (2.0 * math.pi * r_in_bias_ohm * float(c_in_item["value_f"]))

    s1_gain = select_stage1_gain_resistors(spec.target_gain_vv, e24_values)
    if s1_gain["rg_ohm"] is not None:
        c_g_th_f = 1.0 / (2.0 * math.pi * s1_gain["rg_ohm"] * f_hp_target_hz)
        c_g_item = snap_capacitor_up(c_g_th_f, cap_items)
        f_hp_fb_hz = 1.0 / (2.0 * math.pi * s1_gain["rg_ohm"] * float(c_g_item["value_f"]))
    else:
        c_g_item = None
        f_hp_fb_hz = 0.0

    # 3. Stage 2: Unity-gain 2nd-order Sallen-Key Butterworth LPF
    s2_sk = select_sallen_key_butterworth(spec.target_fc_hz, e24_values, cap_items)

    # 4. Op-amp selection & pre-checks
    opamp_cfg, selected_precheck, all_opamp_evals = select_opamp(
        spec, catalog, s1_gain["gain_actual_vv"], bias["vbias_actual_v"]
    )

    f_test_hz = spec.f_test_hz if spec.f_test_hz is not None else spec.f_sig_min_hz
    r_load_ohm = snap_resistor(spec.r_load_ohm, e24_values)

    return {
        "topology": "single_supply_vbias_noninv_sallen_key_butterworth_2nd",
        "spec": {
            **asdict(spec),
            "f_test_hz": f_test_hz,
        },
        "opamp": {
            "part_name": opamp_cfg["part_name"],
            "spice_subckt": opamp_cfg["spice_subckt"],
            "package": opamp_cfg["package"],
            "channels": opamp_cfg["channels"],
            "gbw_hz": opamp_cfg["gbw_hz"],
            "voh_drop_v": opamp_cfg["voh_drop_v"],
            "vol_offset_v": opamp_cfg["vol_offset_v"],
            "slew_rate_v_per_us": opamp_cfg["slew_rate_v_per_us"],
            "rail_to_rail_out": opamp_cfg["rail_to_rail_out"],
        },
        "stages": {
            "bias_network": {
                **bias,
                "c_bias_f": float(c_bias_item["value_f"]),
                "c_bias_label": c_bias_item["label"],
                "c_bias_dielectric": c_bias_item["dielectric"],
                "f_bias_pole_hz": round(f_bias_pole_hz, 4),
            },
            "stage1_noninv_amp": {
                "r_in_bias_ohm": r_in_bias_ohm,
                "c_in_f": float(c_in_item["value_f"]),
                "c_in_label": c_in_item["label"],
                "c_in_dielectric": c_in_item["dielectric"],
                "f_hp_in_hz": round(f_hp_in_hz, 4),
                **s1_gain,
                "c_g_f": float(c_g_item["value_f"]) if c_g_item else None,
                "c_g_label": c_g_item["label"] if c_g_item else None,
                "c_g_dielectric": c_g_item["dielectric"] if c_g_item else None,
                "f_hp_fb_hz": round(f_hp_fb_hz, 4),
            },
            "stage2_sallen_key_lpf": s2_sk,
            "output_load": {
                "r_load_ohm": r_load_ohm,
            },
        },
        "bom_summary": [
            {"ref": "U1", "part": opamp_cfg["part_name"], "package": opamp_cfg["package"], "note": "Dual op-amp (U1A=Stage1, U1B=Stage2)"},
            {"ref": "R_bias1", "value": format_spice_value(bias["r_bias1_ohm"], "ohm"), "package": "0805", "series": "E24"},
            {"ref": "R_bias2", "value": format_spice_value(bias["r_bias2_ohm"], "ohm"), "package": "0805", "series": "E24"},
            {"ref": "C_bias", "value": c_bias_item["label"], "package": "0805", "dielectric": c_bias_item["dielectric"]},
            {"ref": "C_in", "value": c_in_item["label"], "package": "0805", "dielectric": c_in_item["dielectric"]},
            {"ref": "R_in_bias", "value": format_spice_value(r_in_bias_ohm, "ohm"), "package": "0805", "series": "E24"},
            {"ref": "R_f", "value": format_spice_value(s1_gain["rf_ohm"], "ohm"), "package": "0805", "series": "E24"},
            *(
                [
                    {"ref": "R_g", "value": format_spice_value(s1_gain["rg_ohm"], "ohm"), "package": "0805", "series": "E24"},
                    {"ref": "C_g", "value": c_g_item["label"], "package": "0805", "dielectric": c_g_item["dielectric"]},
                ]
                if s1_gain["rg_ohm"] is not None and c_g_item is not None
                else []
            ),
            {"ref": "R_sk1", "value": format_spice_value(s2_sk["r_sk1_ohm"], "ohm"), "package": "0805", "series": "E24"},
            {"ref": "R_sk2", "value": format_spice_value(s2_sk["r_sk2_ohm"], "ohm"), "package": "0805", "series": "E24"},
            {"ref": "C_sk1", "value": s2_sk["c_sk1_label"], "package": "0805", "dielectric": s2_sk["c_sk1_dielectric"]},
            {"ref": "C_sk2", "value": s2_sk["c_sk2_label"], "package": "0805", "dielectric": s2_sk["c_sk2_dielectric"]},
            {"ref": "R_load", "value": format_spice_value(r_load_ohm, "ohm"), "package": "0805", "series": "E24"},
        ],
        "prechecks": selected_precheck,
        "opamp_comparison": {
            name: {
                "overall_pass": ev["overall_pass"],
                "stage1_fcl_hz": ev["gbw"]["stage1_fcl_hz"],
                "headroom_high_v": ev["swing"]["headroom_high_v"],
                "headroom_low_v": ev["swing"]["headroom_low_v"],
                "clipping_risk": ev["swing"]["clipping_risk"],
                "errors": ev["errors"],
            }
            for name, ev in all_opamp_evals.items()
        },
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Deterministic two-stage AFE calculator")
    parser.add_argument("--vin-pp", type=float, required=True, help="Input signal peak-to-peak voltage (V)")
    parser.add_argument("--f-min", type=float, required=True, help="Minimum signal frequency (Hz)")
    parser.add_argument("--f-max", type=float, required=True, help="Maximum signal frequency (Hz)")
    parser.add_argument("--f-test", type=float, default=None, help="Transient test sine frequency (Hz)")
    parser.add_argument("--gain", type=float, required=True, help="Target passband voltage gain (V/V)")
    parser.add_argument("--fc", type=float, required=True, help="Target -3dB Butterworth cutoff frequency (Hz)")
    parser.add_argument("--vcc", type=float, required=True, help="Single supply voltage (V)")
    parser.add_argument("--vbias", type=float, required=True, help="Target DC bias voltage (V)")
    parser.add_argument("--opamp", type=str, default="auto", help="Op-amp part: auto | LM358 | MCP6002")
    parser.add_argument("--parts", type=Path, default=DEFAULT_PARTS_PATH, help="Path to jlc_basic_parts.json")
    parser.add_argument("--out", type=Path, required=True, help="Output circuit_params.json path")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    spec = AFESpec(
        vin_pp_v=args.vin_pp,
        f_sig_min_hz=args.f_min,
        f_sig_max_hz=args.f_max,
        f_test_hz=args.f_test,
        target_gain_vv=args.gain,
        target_fc_hz=args.fc,
        vcc_v=args.vcc,
        target_vbias_v=args.vbias,
        opamp=args.opamp,
    )
    params = design_afe(spec, parts_path=args.parts)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(params, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Wrote {args.out}")
    print(
        f"OpAmp={params['opamp']['part_name']} | "
        f"Gain={params['stages']['stage1_noninv_amp']['gain_actual_vv']:.3f}x "
        f"({params['stages']['stage1_noninv_amp']['gain_error_pct']:+.2f}%) | "
        f"fc={params['stages']['stage2_sallen_key_lpf']['fc_actual_hz']:.2f} Hz "
        f"(Q={params['stages']['stage2_sallen_key_lpf']['q_actual']:.4f}) | "
        f"Precheck={'PASS' if params['prechecks']['overall_pass'] else 'FAIL'}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
