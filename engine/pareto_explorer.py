"""Parallel 3-branch AFE hardware exploration & Pareto frontier decision engine (v2.0).

Given a single AFE specification, this engine:
  1. Applies hard supply-rail filtering (`vcc_min_v <= Vcc <= vcc_max_v`) across the
     Phase 1 tiered op-amp catalog (e.g., excluding NE5532 with vcc_min=10V on 5V/3.3V).
  2. Constructs 3 differentiated hardware branches:
       - Branch 1 (`low_cost`)            : Economy op-amp (LM358) + 5% R + 10% X7R C
       - Branch 2 (`balanced`)            : Mainstream R2R (MCP6002) + selective 1% R/C + C0G filter
       - Branch 3 (`precision_low_noise`) : Precision low-noise R2R (OPA2376/OPA2333) + all 1% R + 1% C0G + REF3025
  3. Runs REAL `ngspice-47` `.op/.ac/.tran/.noise` AND Monte Carlo tolerance simulations
     (N=50 default, configurable up to 100) on ALL 3 branches.
  4. Quantifies Total BOM Cost (CNY), Noise/SNR, THD/Clipping, and Production Yield (%),
     computes the true Pareto frontier, recommends the optimal branch, and writes:
       - `outputs/pareto_report.json`
       - `outputs/pareto_summary.md`
       - `outputs/pareto_frontier.png`
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

from engine.calc_afe import AFESpec, DEFAULT_PARTS_PATH, PROJECT_ROOT, design_afe, load_parts_catalog
from engine.monte_carlo import (
    build_tolerance_map,
    estimate_bom_cost_cny,
    extract_nominal_passives,
    optimize_production_yield,
    run_monte_carlo,
)
from engine.netlist_gen import DEFAULT_MODELS_PATH, generate_netlist_text
from engine.run_sim import run_spice_simulation
from engine.verify_sim import VerificationThresholds, verify_simulation

DEFAULT_PARETO_JSON = PROJECT_ROOT / "outputs" / "pareto_report.json"
DEFAULT_PARETO_MD = PROJECT_ROOT / "outputs" / "pareto_summary.md"
DEFAULT_PARETO_PNG = PROJECT_ROOT / "outputs" / "pareto_frontier.png"


def filter_eligible_opamps(
    vcc_v: float,
    catalog: dict[str, Any],
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Filter op-amps strictly by supply-rail hard constraints [vcc_min_v, vcc_max_v]."""
    eligible: dict[str, dict[str, Any]] = {}
    excluded: list[dict[str, Any]] = []
    for name, cfg in catalog["opamps"].items():
        vmin = float(cfg["vcc_min_v"])
        vmax = float(cfg["vcc_max_v"])
        if vmin <= vcc_v <= vmax:
            eligible[name] = cfg
        else:
            reason = (
                f"Supply Vcc={vcc_v}V < vcc_min_v={vmin}V"
                if vcc_v < vmin
                else f"Supply Vcc={vcc_v}V > vcc_max_v={vmax}V"
            )
            excluded.append(
                {
                    "part_name": name,
                    "tier": cfg.get("tier", "unknown"),
                    "vcc_range_v": [vmin, vmax],
                    "reason": reason,
                }
            )
    return eligible, excluded


def compute_smt_setup_cost(
    *,
    opamp_name: str,
    passives: dict[str, dict[str, Any]],
    tol_map: dict[str, float],
    use_ref3025: bool,
    unit_bom_cny: float,
    catalog: dict[str, Any],
    batch_qty: int = 100,
) -> dict[str, Any]:
    """Compute JLCPCB/JLCEDA SMT Extended-Part feeder setup fee amortization across batch quantities."""
    smt_cfg = catalog.get("smt_cost_model") or {}
    ext_fee = float(smt_cfg.get("extended_part_setup_fee_cny", 20.0))
    basic_fee = float(smt_cfg.get("basic_part_setup_fee_cny", 0.0))

    basic_lines: set[str] = set()
    ext_lines: set[str] = set()

    op_cfg = catalog["opamps"].get(opamp_name) or {}
    op_type = str(op_cfg.get("jlc_part_type") or "extended").lower()
    (basic_lines if op_type == "basic" else ext_lines).add(f"OPAMP:{opamp_name}")

    for ref, info in passives.items():
        kind = info["kind"]
        val = round(float(info["value"]), 12)
        tol = float(tol_map.get(ref, 5.0 if kind == "R" else 10.0))
        if kind == "R":
            # 0805 1% resistors are JLCPCB Basic Parts; 5% / 0.1% are Extended Parts
            line_key = f"R:{val}:{tol}%"
            (basic_lines if abs(tol - 1.0) < 0.2 else ext_lines).add(line_key)
        else:
            # 0805 10% X7R decoupling/coupling caps are Basic; C0G filter caps (<=5%) are Extended
            line_key = f"C:{val}:{tol}%"
            (basic_lines if tol >= 9.0 else ext_lines).add(line_key)

    if use_ref3025:
        ext_lines.add("VREF:REF3025")

    n_basic = len(basic_lines)
    n_ext = len(ext_lines)
    setup_total = round(n_basic * basic_fee + n_ext * ext_fee, 2)
    q = max(1, int(batch_qty))
    return {
        "batch_qty": q,
        "setup_fee_per_extended_cny": ext_fee,
        "unique_basic_parts": n_basic,
        "unique_extended_parts": n_ext,
        "extended_setup_fee_total_cny": setup_total,
        "effective_cost_qty5_cny": round(unit_bom_cny + setup_total / 5.0, 4),
        "effective_cost_qty100_cny": round(unit_bom_cny + setup_total / 100.0, 4),
        "effective_cost_batch_cny": round(unit_bom_cny + setup_total / q, 4),
    }


def _select_branch_opamps(
    spec: AFESpec,
    eligible: dict[str, dict[str, Any]],
    *,
    domestic_opamp: str | None = None,
) -> dict[str, str]:
    """Pick differentiated op-amps from supply-eligible parts (including optional domestic RRIO alternative)."""
    if not eligible:
        raise ValueError(f"No op-amps in catalog support supply Vcc={spec.vcc_v}V")

    # Branch 1: cheapest economy op-amp (prefer LM358 when eligible)
    if "LM358" in eligible:
        b1_op = "LM358"
    else:
        b1_op = min(eligible.keys(), key=lambda k: float(eligible[k].get("unit_price_cny", 999.0)))

    # Branch 2: mainstream R2R balanced op-amp (prefer MCP6002 when eligible)
    if "MCP6002" in eligible:
        b2_op = "MCP6002"
    else:
        r2r = [k for k, v in eligible.items() if v.get("rail_to_rail_out")]
        b2_op = min(r2r, key=lambda k: float(eligible[k].get("unit_price_cny", 999.0))) if r2r else b1_op

    # Branch 2B: domestic cost-effective RRIO alternative (prefer TP5552 -> GS8552 -> COS722)
    if domestic_opamp and domestic_opamp in eligible:
        b2b_op = domestic_opamp
    else:
        b2b_op = next((c for c in ("TP5552", "GS8552", "COS722") if c in eligible), b2_op)

    # Branch 3: precision / low-noise R2R op-amp (prefer OPA2376 for low noise & wideband, else OPA2333)
    if "OPA2376" in eligible:
        b3_op = "OPA2376"
    elif "OPA2333" in eligible:
        b3_op = "OPA2333"
    else:
        b3_op = min(eligible.keys(), key=lambda k: float(eligible[k].get("noise_nv_rt_hz", 999.0)))

    return {
        "branch_1_low_cost": b1_op,
        "branch_2_balanced": b2_op,
        "branch_2b_domestic_alt": b2b_op,
        "branch_3_precision_low_noise": b3_op,
    }


def _evaluate_single_branch(
    *,
    branch_id: str,
    branch_label: str,
    opamp_name: str,
    base_spec: AFESpec,
    catalog: dict[str, Any],
    work_dir: Path,
    mc_trials: int,
    thresholds: VerificationThresholds,
    seed: int,
    strategy: str,
    batch_qty: int = 100,
) -> dict[str, Any]:
    """Design, simulate (.op/.ac/.tran/.noise), run Monte Carlo, and price one hardware branch."""
    branch_spec = AFESpec(
        vin_pp_v=base_spec.vin_pp_v,
        f_sig_min_hz=base_spec.f_sig_min_hz,
        f_sig_max_hz=base_spec.f_sig_max_hz,
        target_gain_vv=base_spec.target_gain_vv,
        target_fc_hz=base_spec.target_fc_hz,
        vcc_v=base_spec.vcc_v,
        target_vbias_v=base_spec.target_vbias_v,
        f_test_hz=base_spec.f_test_hz,
        opamp=opamp_name,
        r_load_ohm=base_spec.r_load_ohm,
    )
    work_dir.mkdir(parents=True, exist_ok=True)
    params = design_afe(branch_spec)
    cir_path = work_dir / f"{branch_id}.cir"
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
    report = verify_simulation(params, sim_out, thresholds=thresholds)

    passives = extract_nominal_passives(params)
    pricing = catalog.get("pricing_cny") or {}
    use_ref3025 = False
    ref_cost_cny = 0.0

    if strategy == "low_cost":
        # All 5% resistors + 10% X7R capacitors
        tol_map = build_tolerance_map(passives, default_r_tol_pct=5.0, default_c_tol_pct=10.0)
        mc_res = run_monte_carlo(
            params,
            n_runs=mc_trials,
            tol_map=tol_map,
            thresholds=thresholds,
            seed=seed,
            parts_cfg=catalog,
        )
        bom = estimate_bom_cost_cny(params, passives, tol_map, catalog)
        passive_tier_desc = "5% R + 10% X7R C (Divider Vbias)"
        upgraded_refs: list[str] = []
    elif strategy in ("balanced", "domestic_alt"):
        # Start with C0G 5% on filter caps (C_sk1, C_sk2) and 5% R / 10% X7R elsewhere;
        # then selectively upgrade highest-sensitivity parts to 1% until Yield >= 95%
        opt = optimize_production_yield(
            params,
            n_runs=mc_trials,
            target_yield_pct=95.0,
            thresholds=thresholds,
            seed=seed,
            hist_png_path=work_dir / "mc_hist.png",
            report_path=work_dir / "mc_report.json",
            parts_path=DEFAULT_PARTS_PATH,
        )
        tol_map = dict(opt["final_tolerances_pct"])
        # Ensure Sallen-Key filter caps use C0G (<=5% if not already upgraded to 1%)
        for c_ref in ("C_sk1", "C_sk2"):
            if c_ref in tol_map and tol_map[c_ref] > 5.0:
                tol_map[c_ref] = 5.0
        mc_res = run_monte_carlo(
            params,
            n_runs=mc_trials,
            tol_map=tol_map,
            thresholds=thresholds,
            seed=seed,
            parts_cfg=catalog,
        )
        bom = estimate_bom_cost_cny(params, passives, tol_map, catalog)
        upgraded_refs = list(bom["upgraded_precision_refs"])
        tag_prefix = "Domestic RRIO + " if strategy == "domestic_alt" else ""
        passive_tier_desc = f"{tag_prefix}Selective 1% ({','.join(upgraded_refs) or 'none'}) + C0G filter"
    elif strategy == "precision_low_noise":
        # All 1% precision resistors + 1% C0G filter caps + 10% X7R decoupling/coupling + REF3025 precision ref
        overrides: dict[str, float] = {}
        for ref, info in passives.items():
            if info["kind"] == "R":
                overrides[ref] = 1.0
            elif ref in ("C_sk1", "C_sk2"):
                overrides[ref] = 1.0  # 1% C0G filter capacitors
            else:
                overrides[ref] = 10.0  # X7R decoupling/coupling
        tol_map = build_tolerance_map(passives, overrides=overrides)
        mc_res = run_monte_carlo(
            params,
            n_runs=mc_trials,
            tol_map=tol_map,
            thresholds=thresholds,
            seed=seed,
            parts_cfg=catalog,
        )
        bom = estimate_bom_cost_cny(params, passives, tol_map, catalog)
        # Add REF3025 precision 2.5V reference when Vcc >= 2.8V and Vbias ~ 2.5V
        if base_spec.vcc_v >= 2.8 and abs(base_spec.target_vbias_v - 2.5) <= 0.15:
            use_ref3025 = True
            ref_cost_cny = float((pricing.get("references_and_protection") or {}).get("REF3025", 3.80))
            bom["ref3025_cny"] = round(ref_cost_cny, 4)
            bom["total_board_cny"] = round(float(bom["total_board_cny"]) + ref_cost_cny, 4)
        upgraded_refs = list(bom["upgraded_precision_refs"])
        passive_tier_desc = "All 1% R + 1% C0G filter" + (" + REF3025" if use_ref3025 else "")
    else:
        raise ValueError(f"Unknown strategy: {strategy}")

    metrics = report["metrics"]
    noise_d = report.get("noise") or {}
    checks = report["checks"]

    sim_pass = report["status"] == "PASS"
    clipping = bool(
        not checks["headroom_clipping_ok"]
        or not checks["high_rail_ok"]
        or not checks["low_rail_ok"]
        or not checks["thd_ok"]
    )
    fail_codes = report.get("failure_codes") or []
    fail_msgs = report.get("failure_reasons") or []
    fail_reasons = [
        f"{c}: {m}" for c, m in zip(fail_codes, fail_msgs)
    ] or list(fail_codes)

    gain_vv = float(metrics.get("gain_out_pb_vv") or 1.0)
    onoise_pb_uv = float(
        metrics.get("passband_noise_out_rms_uv")
        or metrics.get("v_noise_out_total_rms_uv")
        or 0.0
    )
    inoise_uv = float(
        noise_d.get("passband_noise_in_rms_uv")
        or (onoise_pb_uv / max(gain_vv, 1e-6))
    )
    snr_db = float(metrics.get("snr_passband_db") or metrics.get("snr_total_db") or 0.0)
    smt_cost = compute_smt_setup_cost(
        opamp_name=opamp_name,
        passives=passives,
        tol_map=tol_map,
        use_ref3025=use_ref3025,
        unit_bom_cny=float(bom["total_board_cny"]),
        catalog=catalog,
        batch_qty=batch_qty,
    )

    return {
        "branch_id": branch_id,
        "branch_label": branch_label,
        "strategy": strategy,
        "opamp": opamp_name,
        "opamp_tier": catalog["opamps"][opamp_name].get("tier", "unknown"),
        "opamp_lcsc": catalog["opamps"][opamp_name]["jlc_part"]["lcsc_part_id"],
        "opamp_jlc_part_type": catalog["opamps"][opamp_name].get("jlc_part_type", "extended"),
        "use_ref3025": use_ref3025,
        "passive_tier_summary": passive_tier_desc,
        "upgraded_precision_refs": upgraded_refs,
        "bom": {
            "total_board_cny": round(float(bom["total_board_cny"]), 4),
            "opamp_cny": round(float(bom["opamp_cny"]), 4),
            "passive_bom_cny": round(float(bom["passive_bom_cny"]), 4),
            "ref3025_cny": round(ref_cost_cny, 4),
            "headers_cny": round(float(bom["headers_cny"]), 4),
            "smt_cost": smt_cost,
        },
        "sim_status": report["status"],
        "sim_pass": sim_pass,
        "clipping_detected": clipping,
        "fail_reasons": fail_reasons,
        "metrics": {
            "vbias_v": round(float(metrics.get("v_vbias_dc_v") or 0.0), 4),
            "gain_actual_vv": round(gain_vv, 4),
            "gain_err_pct": round(float(metrics.get("gain_error_pct") or 0.0), 3),
            "fc_hz": round(float(metrics.get("fc_measured_hz") or 0.0), 2),
            "fc_err_pct": round(float(metrics.get("fc_error_pct") or 0.0), 3),
            "vout_pp_v": round(float(metrics.get("vout_pp_v") or 0.0), 4),
            "thd_pct": round(float(metrics.get("thd_pct") or 0.0), 4),
            "onoise_rms_uv": round(onoise_pb_uv, 3),
            "inoise_rms_uv": round(inoise_uv, 3),
            "snr_db": round(snr_db, 2),
        },
        "monte_carlo": {
            "n_runs": mc_trials,
            "joint_yield_pct": round(float(mc_res["yield"]["joint_yield_pct"]), 2),
            "gain_yield_pct": round(float(mc_res["yield"]["gain_yield_pct"]), 2),
            "fc_yield_pct": round(float(mc_res["yield"]["fc_yield_pct"]), 2),
        },
    }


def _classify_pareto(branches: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Classify branches into ELIMINATED / PARETO_OPTIMAL / DOMINATED and pick recommended winner."""
    passing = [b for b in branches if b["sim_pass"] and not b["clipping_detected"]]

    for b in branches:
        if not b["sim_pass"] or b["clipping_detected"]:
            b["pareto_status"] = "ELIMINATED"
            b["decision_note"] = "Eliminated due to hard simulation failure: " + "; ".join(b["fail_reasons"])
        else:
            b["pareto_status"] = "PARETO_OPTIMAL"
            b["decision_note"] = ""

    # Dominance check among passing branches: minimize BOM cost, maximize SNR, maximize Joint Yield
    for b in passing:
        for other in passing:
            if other["branch_id"] == b["branch_id"]:
                continue
            cost_le = other["bom"]["total_board_cny"] <= b["bom"]["total_board_cny"] + 1e-6
            snr_ge = other["metrics"]["snr_db"] >= b["metrics"]["snr_db"] - 0.1
            yld_ge = other["monte_carlo"]["joint_yield_pct"] >= b["monte_carlo"]["joint_yield_pct"] - 1e-6
            strictly_better = (
                other["bom"]["total_board_cny"] < b["bom"]["total_board_cny"] - 1e-6
                or other["metrics"]["snr_db"] > b["metrics"]["snr_db"] + 0.1
                or other["monte_carlo"]["joint_yield_pct"] > b["monte_carlo"]["joint_yield_pct"] + 1e-6
            )
            if cost_le and snr_ge and yld_ge and strictly_better:
                b["pareto_status"] = "DOMINATED"
                b["decision_note"] = f"Dominated by {other['branch_id']} (lower/equal cost with higher SNR & yield)."
                break

    pareto_pts = [b for b in branches if b["pareto_status"] == "PARETO_OPTIMAL"]
    for b in pareto_pts:
        if not b["decision_note"]:
            b["decision_note"] = (
                f"Pareto-optimal frontier point (BOM=¥{b['bom']['total_board_cny']:.2f}, "
                f"SNR={b['metrics']['snr_db']:.1f} dB, Yield={b['monte_carlo']['joint_yield_pct']:.1f}%)."
            )

    # Recommend best production winner: prefer Pareto-optimal branch with Yield >= 95% & lowest BOM cost
    high_yield = [b for b in pareto_pts if b["monte_carlo"]["joint_yield_pct"] >= 95.0]
    if high_yield:
        winner = min(high_yield, key=lambda b: b["bom"]["total_board_cny"])
        reason = (
            f"Best mass-production balance on Pareto frontier: achieves {winner['monte_carlo']['joint_yield_pct']:.1f}% "
            f"yield (>=95%) with 0 clipping and {winner['metrics']['snr_db']:.1f} dB SNR at lowest passing BOM "
            f"(¥{winner['bom']['total_board_cny']:.2f})."
        )
    elif pareto_pts:
        winner = max(pareto_pts, key=lambda b: (b["monte_carlo"]["joint_yield_pct"], b["metrics"]["snr_db"]))
        reason = "Highest-yield passing branch on Pareto frontier."
    else:
        winner = min(branches, key=lambda b: len(b["fail_reasons"]))
        reason = "No branch passed all hard constraints; returning branch with fewest failures."

    recommendation = {
        "recommended_branch_id": winner["branch_id"],
        "recommended_opamp": winner["opamp"],
        "recommended_bom_cny": winner["bom"]["total_board_cny"],
        "recommended_snr_db": winner["metrics"]["snr_db"],
        "recommended_yield_pct": winner["monte_carlo"]["joint_yield_pct"],
        "pareto_optimal_ids": [b["branch_id"] for b in pareto_pts],
        "eliminated_ids": [b["branch_id"] for b in branches if b["pareto_status"] == "ELIMINATED"],
        "rationale": reason,
    }
    return branches, recommendation


def plot_pareto_frontier(
    report: dict[str, Any],
    out_png: Path = DEFAULT_PARETO_PNG,
) -> Path:
    """Render a publication-grade 2-panel Pareto frontier comparison chart (BOM vs SNR & Yield)."""
    branches = report["branches"]
    rec_id = report["recommendation"]["recommended_branch_id"]

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(13.5, 5.8), dpi=200)
    fig.patch.set_facecolor("#F8FAFC")

    colors = {
        "ELIMINATED": "#DC2626",
        "DOMINATED": "#64748B",
        "PARETO_OPTIMAL": "#2563EB",
        "WINNER": "#059669",
    }

    pareto_sorted = sorted(
        [b for b in branches if b["pareto_status"] == "PARETO_OPTIMAL"],
        key=lambda x: x["bom"]["total_board_cny"],
    )

    for ax in (ax1, ax2):
        ax.set_facecolor("#FFFFFF")
        ax.grid(True, linestyle="--", alpha=0.35, color="#94A3B8")
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)

    # Connect Pareto frontier on both panels
    if len(pareto_sorted) >= 2:
        px = [b["bom"]["total_board_cny"] for b in pareto_sorted]
        py_snr = [b["metrics"]["snr_db"] for b in pareto_sorted]
        py_yld = [b["monte_carlo"]["joint_yield_pct"] for b in pareto_sorted]
        ax1.plot(px, py_snr, linestyle="--", linewidth=2.2, color="#0EA5E9", alpha=0.85, label="Pareto Frontier", zorder=2)
        ax2.plot(px, py_yld, linestyle="--", linewidth=2.2, color="#0EA5E9", alpha=0.85, label="Pareto Frontier", zorder=2)

    # Plot each branch on both panels
    max_cost = max(b["bom"]["total_board_cny"] for b in branches)
    for b in branches:
        cost = b["bom"]["total_board_cny"]
        snr = b["metrics"]["snr_db"]
        yld = b["monte_carlo"]["joint_yield_pct"]
        status = b["pareto_status"]
        is_winner = b["branch_id"] == rec_id

        if status == "ELIMINATED":
            c, marker, sz, tag = colors["ELIMINATED"], "X", 170, "ELIMINATED"
        elif is_winner:
            c, marker, sz, tag = colors["WINNER"], "*", 280, "RECOMMENDED"
        elif status == "PARETO_OPTIMAL":
            c, marker, sz, tag = colors["PARETO_OPTIMAL"], "D", 140, "PARETO"
        else:
            c, marker, sz, tag = colors["DOMINATED"], "o", 120, "DOMINATED"

        short_name = f"{b['opamp']} ({b['strategy'].replace('_', ' ')})"
        ax1.scatter([cost], [snr], s=sz, c=c, marker=marker, edgecolors="#0F172A", linewidths=1.0, zorder=4, label=f"{short_name} [{tag}]")
        ax2.scatter([cost], [yld], s=sz, c=c, marker=marker, edgecolors="#0F172A", linewidths=1.0, zorder=4)

        lbl1 = f"{b['opamp']}\n¥{cost:.2f} | {snr:.1f} dB\n[{tag}]"
        if b["clipping_detected"]:
            lbl1 += f"\n(CLIPPED, THD={b['metrics']['thd_pct']:.1f}%)"

        # Quadrant-separated offsets on ax1 so all 3 or 4 branches never overlap
        if status == "ELIMINATED":
            tx1, ty1, ha1, va1 = cost + 0.08 * max_cost, snr - 3.6, "left", "top"
        elif is_winner:
            tx1, ty1, ha1, va1 = cost + 0.14 * max_cost, snr + 3.0, "left", "bottom"
        elif b["strategy"] == "balanced" and not is_winner:
            tx1, ty1, ha1, va1 = cost + 0.22 * max_cost, snr - 2.6, "left", "top"
        elif cost > 0.65 * max_cost:
            tx1, ty1, ha1, va1 = cost - 0.08 * max_cost, snr + 3.0, "right", "bottom"
        else:
            tx1, ty1, ha1, va1 = cost + 0.08 * max_cost, snr + 2.2, "left", "bottom"

        ax1.annotate(
            lbl1,
            xy=(cost, snr),
            xytext=(tx1, ty1),
            fontsize=8.5,
            fontweight="bold" if is_winner else "normal",
            color=c,
            ha=ha1,
            va=va1,
            bbox=dict(boxstyle="round,pad=0.28", facecolor="#FFFFFF", edgecolor=c, alpha=0.94),
            arrowprops=dict(arrowstyle="->", color=c, lw=1.1, connectionstyle="arc3,rad=0.08"),
            zorder=6,
        )

        lbl2 = f"{b['opamp']}\n¥{cost:.2f} | {yld:.0f}%\n[{tag}]"
        rad2 = 0.06
        if status == "ELIMINATED":
            tx2, ty2, ha2, va2 = cost + 0.10 * max_cost, max(18.0, yld - 12.0), "left", "top"
        elif is_winner:
            tx2, ty2, ha2, va2 = cost + 0.24 * max_cost, 84.0, "left", "center"
            rad2 = -0.08
        elif b["strategy"] == "balanced" and not is_winner:
            tx2, ty2, ha2, va2 = cost + 0.16 * max_cost, 60.0, "left", "center"
            rad2 = 0.14
        elif cost > 0.65 * max_cost:
            tx2, ty2, ha2, va2 = cost - 0.08 * max_cost, 76.0, "right", "center"
        else:
            tx2, ty2, ha2, va2 = cost + 0.08 * max_cost, max(20.0, yld - 14.0), "left", "top"

        ax2.annotate(
            lbl2,
            xy=(cost, yld),
            xytext=(tx2, ty2),
            fontsize=8.5,
            fontweight="bold" if is_winner else "normal",
            color=c,
            ha=ha2,
            va=va2,
            bbox=dict(boxstyle="round,pad=0.28", facecolor="#FFFFFF", edgecolor=c, alpha=0.94),
            arrowprops=dict(arrowstyle="->", color=c, lw=1.1, connectionstyle=f"arc3,rad={rad2}"),
            zorder=6,
        )

    ax1.set_title("BOM Cost vs. Passband SNR (Real ngspice .noise)", fontsize=11.5, fontweight="bold", pad=10)
    ax1.set_xlabel("Total Board BOM Cost (CNY)", fontsize=10)
    ax1.set_ylabel("Passband SNR (dB)", fontsize=10)
    ax1.set_xlim(-0.5, max_cost * 1.24)
    snr_vals = [b["metrics"]["snr_db"] for b in branches]
    ax1.set_ylim(min(snr_vals) - 10.5, max(snr_vals) + 9.5)
    ax1.legend(loc="lower right", fontsize=8, framealpha=0.92)

    ax2.axhline(95.0, color="#F59E0B", linestyle=":", linewidth=1.8, label="95% Mass-Prod Target")
    ax2.set_title(
        f"BOM Cost vs. Monte Carlo Joint Yield (N={branches[0]['monte_carlo']['n_runs']})",
        fontsize=11.5,
        fontweight="bold",
        pad=10,
    )
    ax2.set_xlabel("Total Board BOM Cost (CNY)", fontsize=10)
    ax2.set_ylabel("Monte Carlo Joint Yield (%)", fontsize=10)
    ax2.set_xlim(0, max_cost * 1.22)
    ax2.set_ylim(0, 108)
    ax2.legend(loc="lower right", fontsize=8.5, framealpha=0.9)

    spec_d = report["spec"]
    excluded_str = ", ".join(e["part_name"] for e in report["excluded_opamps"]) or "None"
    fig.suptitle(
        f"AFE-Pilot v2.0 Parallel {len(branches)}-Branch Pareto Exploration "
        f"(Vcc={spec_d['vcc_v']}V, Vin={spec_d['vin_pp_v']*1e3:.0f}mVpp, G={spec_d['target_gain_vv']:.0f}x, fc={spec_d['target_fc_hz']:.0f}Hz | Excluded: {excluded_str})",
        fontsize=11.5,
        fontweight="bold",
        y=0.98,
    )
    plt.tight_layout(rect=[0, 0, 1, 0.94])
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=200)
    plt.close(fig)
    return out_png


def format_pareto_markdown(report: dict[str, Any]) -> str:
    """Format a clean Markdown comparison table for reports and terminal display."""
    excluded_md = ", ".join(f"{e['part_name']} ({e['reason']})" for e in report["excluded_opamps"]) or "无"
    lines = [
        "# AFE-Pilot v2.0 平行多方案帕累托博弈报告",
        "",
        f"- **设计目标**：`Vcc={report['spec']['vcc_v']}V`, `Vin={report['spec']['vin_pp_v']*1e3:.1f}mVpp`, "
        f"`G={report['spec']['target_gain_vv']:.0f}x`, `fc={report['spec']['target_fc_hz']:.0f}Hz`, `Vbias={report['spec']['target_vbias_v']}V`",
        f"- **供电硬约束淘汰器件**：{excluded_md}",
        f"- **推荐方案**：`{report['recommendation']['recommended_branch_id']}`（`{report['recommendation']['recommended_opamp']}`）— {report['recommendation']['rationale']}",
        "",
        "| 分支 | 运放（LCSC） | 阻容与基准配置 | 纯 BOM (CNY) | 含SMT换料(Qty=5 / Qty=100) | SNR (dB) | THD (%) | 良率 (%) | 帕累托决策 |",
        "| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :--- |",
    ]
    for b in report["branches"]:
        tag = f"**{b['pareto_status']}**"
        if b["branch_id"] == report["recommendation"]["recommended_branch_id"]:
            tag += " (RECOMMENDED)"
        smt = (b["bom"].get("smt_cost") or {})
        smt_str = (
            f"¥{smt.get('effective_cost_qty5_cny', b['bom']['total_board_cny']):.2f} / "
            f"¥{smt.get('effective_cost_qty100_cny', b['bom']['total_board_cny']):.2f}"
        )
        lines.append(
            f"| {b['branch_label']} | `{b['opamp']}` (`{b['opamp_lcsc']}`) | {b['passive_tier_summary']} "
            f"| ¥{b['bom']['total_board_cny']:.2f} | {smt_str} "
            f"| {b['metrics']['snr_db']:.2f} | {b['metrics']['thd_pct']:.3f} "
            f"| {b['monte_carlo']['joint_yield_pct']:.1f}% | {tag} |"
        )
    lines.append("")
    return "\n".join(lines)


def explore_pareto_branches(
    spec: AFESpec,
    *,
    mc_trials: int = 50,
    work_root: Path | None = None,
    out_json: Path = DEFAULT_PARETO_JSON,
    out_md: Path = DEFAULT_PARETO_MD,
    out_png: Path = DEFAULT_PARETO_PNG,
    parts_path: Path = DEFAULT_PARTS_PATH,
    thresholds: VerificationThresholds = VerificationThresholds(),
    seed: int = 42,
    include_domestic_alt: bool = False,
    domestic_opamp: str | None = None,
    batch_qty: int = 100,
) -> dict[str, Any]:
    """Run multi-branch Pareto exploration with real ngspice, Monte Carlo & JLCPCB SMT setup fee amortization."""
    spec.validate()
    catalog = load_parts_catalog(parts_path)
    eligible, excluded = filter_eligible_opamps(spec.vcc_v, catalog)
    branch_ops = _select_branch_opamps(spec, eligible, domestic_opamp=domestic_opamp)

    wroot = work_root if work_root is not None else (PROJECT_ROOT / "workspace" / "pareto")
    wroot.mkdir(parents=True, exist_ok=True)

    branch_defs = [
        ("branch_1_low_cost", "分支1: 低成本极简", "low_cost", branch_ops["branch_1_low_cost"]),
        ("branch_2_balanced", "分支2: 量产均衡", "balanced", branch_ops["branch_2_balanced"]),
    ]
    if include_domestic_alt and branch_ops["branch_2b_domestic_alt"] != branch_ops["branch_2_balanced"]:
        branch_defs.append(
            ("branch_2b_domestic_alt", "分支2B: 国产平替降本", "domestic_alt", branch_ops["branch_2b_domestic_alt"])
        )
    branch_defs.append(
        ("branch_3_precision_low_noise", "分支3: 精密低噪", "precision_low_noise", branch_ops["branch_3_precision_low_noise"])
    )

    branches = [
        _evaluate_single_branch(
            branch_id=bid,
            branch_label=blabel,
            opamp_name=op_name,
            base_spec=spec,
            catalog=catalog,
            work_dir=wroot / bid,
            mc_trials=mc_trials,
            thresholds=thresholds,
            seed=seed,
            strategy=strat,
            batch_qty=batch_qty,
        )
        for bid, blabel, strat, op_name in branch_defs
    ]

    branches, recommendation = _classify_pareto(branches)

    report = {
        "schema_version": "2.1.0",
        "spec": asdict(spec),
        "smt_cost_model": catalog.get("smt_cost_model") or {},
        "batch_qty": int(batch_qty),
        "include_domestic_alt": bool(include_domestic_alt),
        "eligible_opamps": sorted(eligible.keys()),
        "excluded_opamps": excluded,
        "branches": branches,
        "recommendation": recommendation,
        "artifacts": {
            "report_json": out_json.as_posix(),
            "summary_md": out_md.as_posix(),
            "frontier_png": out_png.as_posix(),
        },
    }

    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    md_text = format_pareto_markdown(report)
    out_md.write_text(md_text, encoding="utf-8")
    plot_pareto_frontier(report, out_png=out_png)

    return report


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Run AFE-Pilot v2.0 Pareto exploration with SMT cost modeling.")
    parser.add_argument("--vcc", type=float, default=5.0)
    parser.add_argument("--vin-pp", type=float, default=0.060, help="Input peak-to-peak voltage (V)")
    parser.add_argument("--gain", type=float, default=50.0)
    parser.add_argument("--fc", type=float, default=1000.0)
    parser.add_argument("--vbias", type=float, default=2.5)
    parser.add_argument("--mc-trials", type=int, default=50)
    parser.add_argument("--batch-qty", type=int, default=100, help="SMT production batch quantity (e.g. 5 or 100)")
    parser.add_argument("--include-domestic-alt", action="store_true", help="Include 4th domestic RRIO branch (TP5552/GS8552)")
    parser.add_argument("--domestic-opamp", type=str, default=None, help="Explicit domestic op-amp key (default TP5552)")
    args = parser.parse_args()

    spec = AFESpec(
        vin_pp_v=args.vin_pp,
        f_sig_min_hz=10.0,
        f_sig_max_hz=args.fc * 0.5,
        target_gain_vv=args.gain,
        target_fc_hz=args.fc,
        vcc_v=args.vcc,
        target_vbias_v=args.vbias,
        f_test_hz=100.0,
    )
    report = explore_pareto_branches(
        spec,
        mc_trials=args.mc_trials,
        include_domestic_alt=args.include_domestic_alt,
        domestic_opamp=args.domestic_opamp,
        batch_qty=args.batch_qty,
    )
    print(format_pareto_markdown(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
