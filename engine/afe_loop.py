"""Automated AFE design -> SPICE simulate -> verify -> diagnose -> self-heal closed loop (<= 5 iters)."""

from __future__ import annotations

import argparse
import json
import math
import shutil
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

from engine.calc_afe import DEFAULT_PARTS_PATH, PROJECT_ROOT, AFESpec, design_afe, load_parts_catalog
from engine.netlist_gen import DEFAULT_MODELS_PATH, generate_netlist_text
from engine.verify_sim import VerificationThresholds, run_verify_and_plot


def plan_next_adjustment(
    design_spec: AFESpec,
    eval_target: dict[str, Any],
    params: dict[str, Any],
    report: dict[str, Any],
    catalog: dict[str, Any],
    thresholds: VerificationThresholds,
) -> tuple[AFESpec, dict[str, Any], str] | None:
    """Deterministic failure-driven self-healing strategy."""
    codes = set(report["failure_codes"])
    metrics = report["metrics"]
    cur_opamp_name = params["opamp"]["part_name"]
    opamps = catalog["opamps"]
    cur_opamp = opamps[cur_opamp_name]

    new_design = design_spec
    new_eval = dict(eval_target)
    actions: list[str] = []

    clipping_codes = {"CLIPPING_HIGH_RAIL", "CLIPPING_LOW_RAIL", "VOUT_PP_COMPRESSED", "THD_EXCESSIVE"}

    # Priority 1: Rail clipping / headroom / distortion failures
    if codes & clipping_codes:
        # 1a) Upgrade non-rail-to-rail op-amp (e.g. LM358) -> MCP6002 if supply allows
        if not cur_opamp["rail_to_rail_out"] and "MCP6002" in opamps:
            r2r = opamps["MCP6002"]
            if float(r2r["vcc_min_v"]) <= design_spec.vcc_v <= float(r2r["vcc_max_v"]):
                new_design = replace(new_design, opamp="MCP6002")
                actions.append(
                    f"检测到 {cur_opamp_name} 非轨到轨削波（VOH={metrics['opamp_voh_v']:.2f}V），且 Vcc={design_spec.vcc_v}V 兼容 MCP6002（1.8–6.0V），自动切换为轨到轨运放 MCP6002。"
                )
                return new_design, new_eval, " ".join(actions)

        # 1b) Re-center DC bias to midpoint of effective op-amp linear swing if asymmetric
        voh = design_spec.vcc_v - float(cur_opamp["voh_drop_v"])
        vol = float(cur_opamp["vol_offset_v"])
        mid_bias = round(0.5 * (voh + vol), 3)
        if abs(design_spec.target_vbias_v - mid_bias) > 0.05:
            new_design = replace(new_design, target_vbias_v=mid_bias)
            new_eval["target_vbias_v"] = mid_bias
            actions.append(
                f"当前偏置 {design_spec.target_vbias_v:.3f}V 偏离有效摆幅中点，自动重设直流偏置为 {mid_bias:.3f}V（[{vol:.2f}V, {voh:.2f}V] 中点）。"
            )
            return new_design, new_eval, " ".join(actions)

        # 1c) Reduce Stage-1 gain to fit inside safe unclipped swing with margin
        safe_low = max(vol + thresholds.opamp_limit_margin_v_min, thresholds.supply_rail_margin_v_min)
        safe_high = min(voh - thresholds.opamp_limit_margin_v_min, design_spec.vcc_v - thresholds.supply_rail_margin_v_min)
        usable_swing_v = max(0.1, 2.0 * min(safe_high - design_spec.target_vbias_v, design_spec.target_vbias_v - safe_low))
        safe_gain = max(1.0, round((usable_swing_v * 0.94) / design_spec.vin_pp_v, 2))
        if safe_gain < design_spec.target_gain_vv * 0.99:
            actions.append(
                f"即使在当前运放 {cur_opamp_name} 有效摆幅内仍会削波，按可用安全摆幅 {usable_swing_v:.3f}Vpp 将目标增益由 {design_spec.target_gain_vv:.2f}x 下调至 {safe_gain:.2f}x。"
            )
            new_design = replace(new_design, target_gain_vv=safe_gain)
            new_eval["target_gain_vv"] = safe_gain
            return new_design, new_eval, " ".join(actions)

    # Priority 2: GBW insufficient -> reduce Stage-1 gain or switch higher-GBW op-amp
    if "GBW_INSUFFICIENT" in codes:
        f_target = float(eval_target["target_fc_hz"])
        gbw_hz = float(cur_opamp["gbw_hz"])
        safe_gain_gbw = max(1.0, round(gbw_hz / (12.0 * f_target), 2))
        if safe_gain_gbw < design_spec.target_gain_vv * 0.98:
            actions.append(
                f"检测到 {cur_opamp_name} GBW={gbw_hz/1e6:.2f}MHz 不足以支撑 {design_spec.target_gain_vv:.1f}x @ {f_target:.0f}Hz，将单级增益调整至 {safe_gain_gbw:.2f}x 以保留 >=12x 带宽余量。"
            )
            new_design = replace(new_design, target_gain_vv=safe_gain_gbw)
            new_eval["target_gain_vv"] = safe_gain_gbw
            return new_design, new_eval, " ".join(actions)

    # Priority 3: Cutoff frequency deviation -> proportional pre-distortion for E24/0805 re-matching
    if "FC_ERROR_HIGH" in codes:
        fc_meas = float(metrics["fc_measured_hz"])
        fc_target = float(eval_target["target_fc_hz"])
        if math.isfinite(fc_meas) and fc_meas > 0:
            ratio = min(max(fc_target / fc_meas, 0.6), 1.6)
            new_fc = round(design_spec.target_fc_hz * ratio, 3)
            if abs(new_fc - design_spec.target_fc_hz) / design_spec.target_fc_hz > 0.002:
                new_design = replace(new_design, target_fc_hz=new_fc)
                actions.append(
                    f"实测截止频率 {fc_meas:.2f}Hz 偏离目标 {fc_target:.2f}Hz（误差 {metrics['fc_error_pct']:+.2f}%），施加比例预畸变将内部算参目标 fc 调整为 {new_fc:.2f}Hz 以重搜更优 E24/0805 阻容组合。"
                )

    # Priority 4: Passband gain deviation -> proportional pre-distortion for E24 feedback ratio
    if "GAIN_ERROR_HIGH" in codes:
        g_meas = float(metrics["gain_out_pb_vv"])
        g_target = float(eval_target["target_gain_vv"])
        if math.isfinite(g_meas) and g_meas > 0:
            ratio = min(max(g_target / g_meas, 0.7), 1.4)
            new_gain = round(max(1.0, design_spec.target_gain_vv * ratio), 4)
            if abs(new_gain - design_spec.target_gain_vv) / max(1.0, design_spec.target_gain_vv) > 0.002:
                new_design = replace(new_design, target_gain_vv=new_gain)
                actions.append(
                    f"实测通带增益 {g_meas:.3f}x 偏离目标 {g_target:.3f}x，将内部算参增益微调为 {new_gain:.3f}x 重匹配 E24 反馈电阻。"
                )

    # Priority 5: DC bias drift
    if "DC_BIAS_DRIFT" in codes:
        v_dc = float(metrics["v_out_dc_v"])
        v_target = float(eval_target["target_vbias_v"])
        if math.isfinite(v_dc):
            comp_bias = round(min(max(design_spec.target_vbias_v + (v_target - v_dc), 0.2), design_spec.vcc_v - 0.2), 4)
            if abs(comp_bias - design_spec.target_vbias_v) > 0.005:
                new_design = replace(new_design, target_vbias_v=comp_bias)
                actions.append(
                    f"实测直流偏置 {v_dc:.4f}V 偏离目标 {v_target:.4f}V，补偿分压偏置目标至 {comp_bias:.4f}V。"
                )

    if not actions:
        return None
    return new_design, new_eval, " ".join(actions)


def run_afe_loop(
    initial_spec: AFESpec,
    work_dir: Path,
    outputs_dir: Path,
    max_iters: int = 5,
    parts_path: Path = DEFAULT_PARTS_PATH,
    models_path: Path = DEFAULT_MODELS_PATH,
    thresholds: VerificationThresholds = VerificationThresholds(),
    production_opt: bool = False,
    mc_runs: int = 100,
    mc_target_yield_pct: float = 95.0,
    use_memory: bool = False,
    memory_path: Path | None = None,
) -> dict[str, Any]:
    """Run up to max_iters closed-loop design -> SPICE sim -> verify -> self-heal cycles."""
    initial_spec.validate()
    catalog = load_parts_catalog(parts_path)
    work_dir.mkdir(parents=True, exist_ok=True)
    outputs_dir.mkdir(parents=True, exist_ok=True)

    design_spec = initial_spec
    mem_pre_matched: list[str] = []
    mem_recorded: list[str] = []
    if use_memory:
        from engine.memory_store import DEFAULT_MEMORY_PATH, query_lessons

        resolved_mem_path = memory_path if memory_path is not None else DEFAULT_MEMORY_PATH
        q = query_lessons(design_spec, store_path=resolved_mem_path)
        mem_pre_matched = list(q["matched_lesson_ids"])
        rec_op = (q.get("recommended_overrides") or {}).get("opamp")
        if rec_op and rec_op != design_spec.opamp:
            print(
                f"[MEMORY] Matched lessons {mem_pre_matched}: skipping {design_spec.opamp} -> pre-selecting {rec_op}",
                flush=True,
            )
            design_spec = replace(design_spec, opamp=rec_op)
    eval_target: dict[str, Any] = {
        **asdict(initial_spec),
        "f_test_hz": initial_spec.f_test_hz if initial_spec.f_test_hz is not None else initial_spec.f_sig_min_hz,
    }

    history: list[dict[str, Any]] = []
    final_report: dict[str, Any] | None = None
    final_iter_dir: Path | None = None
    first_fail_tran_png: Path | None = None

    for it in range(1, max_iters + 1):
        iter_dir = work_dir / f"iter_{it:02d}"
        iter_dir.mkdir(parents=True, exist_ok=True)

        params = design_afe(design_spec, parts_path=parts_path)
        params_path = iter_dir / "circuit_params.json"
        params_path.write_text(json.dumps(params, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

        cir_path = iter_dir / "afe.cir"
        cir_text = generate_netlist_text(params, models_lib_path=models_path)
        cir_path.write_text(cir_text, encoding="utf-8")

        report_path = iter_dir / "sim_report.json"
        bode_png = iter_dir / "bode_plot.png"
        tran_png = iter_dir / "transient_plot.png"

        report = run_verify_and_plot(
            params=params,
            cir_path=cir_path,
            report_path=report_path,
            bode_png_path=bode_png,
            tran_png_path=tran_png,
            target_spec_override=eval_target,
            thresholds=thresholds,
            title_suffix=f"Iter {it}",
        )

        final_report = report
        final_iter_dir = iter_dir

        entry: dict[str, Any] = {
            "iteration": it,
            "status": report["status"],
            "opamp": report["opamp"],
            "design_spec": asdict(design_spec),
            "eval_target": dict(eval_target),
            "metrics": report["metrics"],
            "checks": report["checks"],
            "failure_codes": report["failure_codes"],
            "failure_reasons": report["failure_reasons"],
            "next_action": None,
            "artifacts": {
                "params": str(params_path.resolve()),
                "cir": str(cir_path.resolve()),
                "report": str(report_path.resolve()),
                "bode_plot": str(bode_png.resolve()),
                "transient_plot": str(tran_png.resolve()),
            },
        }

        print(
            f"[Iter {it}/{max_iters}] Status={report['status']} | OpAmp={report['opamp']} | "
            f"Gain={report['metrics']['gain_out_pb_vv']:.2f}x ({report['metrics']['gain_error_pct']:+.2f}%) | "
            f"fc={report['metrics']['fc_measured_hz']:.1f}Hz ({report['metrics']['fc_error_pct']:+.2f}%) | "
            f"Vout=[{report['metrics']['vout_min_v']:.3f}V, {report['metrics']['vout_max_v']:.3f}V] "
            f"(pp={report['metrics']['vout_pp_v']:.3f}V, THD={report['metrics']['thd_pct']}%)"
        )

        if report["status"] == "PASS":
            history.append(entry)
            break

        if first_fail_tran_png is None:
            first_fail_tran_png = tran_png

        for reason in report["failure_reasons"]:
            print(f"    -> FAIL: {reason}")

        if it >= max_iters:
            entry["next_action"] = "已达到最大迭代轮数上限（5 轮），停止迭代。"
            history.append(entry)
            break

        plan = plan_next_adjustment(design_spec, eval_target, params, report, catalog, thresholds)
        if plan is None:
            entry["next_action"] = "无更多可行的确定性自动纠错策略，停止迭代并等待人工介入。"
            history.append(entry)
            break

        design_spec, eval_target, action_note = plan
        entry["next_action"] = action_note
        print(f"    -> SELF-HEAL: {action_note}")
        history.append(entry)

    # Publish final iteration artifacts into outputs/
    published: dict[str, str] = {}
    if final_iter_dir is not None:
        for fname in ("bode_plot.png", "transient_plot.png", "sim_report.json", "circuit_params.json"):
            src = final_iter_dir / fname
            if src.exists():
                dst = outputs_dir / fname
                shutil.copy2(src, dst)
                published[fname] = str(dst.resolve())
        if first_fail_tran_png is not None and final_report and final_report["status"] == "PASS":
            fail_dst = outputs_dir / "iter01_fail_transient_plot.png"
            shutil.copy2(first_fail_tran_png, fail_dst)
            published["iter01_fail_transient_plot.png"] = str(fail_dst.resolve())

    # Optional Stage-5 Industrial Mass-Production Optimization Mode (opt-in; preserves default behavior 100%)
    production_opt_report: dict[str, Any] | None = None
    if production_opt and final_report and final_report["status"] == "PASS" and final_iter_dir is not None:
        from engine.monte_carlo import optimize_production_yield

        final_params_obj = json.loads((final_iter_dir / "circuit_params.json").read_text(encoding="utf-8"))
        mc_hist_path = outputs_dir / "mc_yield_hist.png"
        mc_rep_path = outputs_dir / "mc_cost_yield_report.json"
        production_opt_report = optimize_production_yield(
            final_params_obj,
            target_yield_pct=mc_target_yield_pct,
            n_runs=mc_runs,
            parts_path=parts_path,
            hist_png_path=mc_hist_path,
            report_path=mc_rep_path,
            thresholds=thresholds,
        )
        published["mc_yield_hist.png"] = str(mc_hist_path.resolve())
        published["mc_cost_yield_report.json"] = str(mc_rep_path.resolve())

    # Record newly discovered self-healing lessons into long-term memory store (opt-in)
    if use_memory and final_report and final_report["status"] == "PASS" and len(history) > 1:
        from engine.memory_store import DEFAULT_MEMORY_PATH, record_lesson

        resolved_mem_path = memory_path if memory_path is not None else DEFAULT_MEMORY_PATH
        first_fail = history[0]
        failed_op = str(first_fail.get("opamp") or "")
        healed_op = str(final_report["opamp"])
        fail_codes = set(first_fail.get("failure_codes") or [])
        if failed_op and healed_op != failed_op and (
            fail_codes & {"CLIPPING_HIGH_RAIL", "CLIPPING_LOW_RAIL", "THD_EXCESSIVE", "VOUT_PP_COMPRESSED"}
        ):
            vcc_v = float(initial_spec.vcc_v)
            ratio = round((initial_spec.vin_pp_v * initial_spec.target_gain_vv) / vcc_v, 3)
            lid = f"spice_self_heal_avoid_{failed_op.lower()}_single_supply_large_swing"
            rec = record_lesson(
                lesson_id=lid,
                source="spice_self_heal",
                symptom_code=",".join(sorted(fail_codes)),
                trigger_conditions={
                    "vcc_range_v": [1.8, 6.0],
                    "min_vout_pp_ratio": max(0.50, round(ratio - 0.15, 2)),
                    "opamp_if_selected": [failed_op, "auto"],
                },
                root_cause=(
                    f"{failed_op} clipped on {vcc_v:g}V single supply at expected swing "
                    f"{initial_spec.vin_pp_v*initial_spec.target_gain_vv:.2f}Vpp; healed by switching to {healed_op}."
                ),
                avoidance_action={"avoid_opamps": [failed_op], "prefer_opamp": healed_op},
                store_path=resolved_mem_path,
            )
            mem_recorded.append(rec["lesson_id"])

    summary = {
        "final_status": final_report["status"] if final_report else "FAIL",
        "total_iterations": len(history),
        "max_iterations": max_iters,
        "initial_spec": asdict(initial_spec),
        "final_opamp": final_report["opamp"] if final_report else None,
        "published_outputs": published,
        "production_opt": production_opt_report,
        "memory_trace": {
            "enabled": use_memory,
            "pre_matched_lesson_ids": mem_pre_matched,
            "recorded_lesson_ids": mem_recorded,
        },
        "history": history,
    }
    history_path = outputs_dir / "loop_history.json"
    history_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    summary["history_path"] = str(history_path.resolve())
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Run closed-loop AFE design + ngspice verification + self-healing")
    parser.add_argument("--demo-self-heal", action="store_true", help="Run built-in 5V/4.2Vpp LM358->MCP6002 self-healing demo")
    parser.add_argument("--vin-pp", type=float, default=0.084)
    parser.add_argument("--f-min", type=float, default=100.0)
    parser.add_argument("--f-max", type=float, default=100.0)
    parser.add_argument("--f-test", type=float, default=100.0)
    parser.add_argument("--gain", type=float, default=50.0)
    parser.add_argument("--fc", type=float, default=1000.0)
    parser.add_argument("--vcc", type=float, default=5.0)
    parser.add_argument("--vbias", type=float, default=2.5)
    parser.add_argument("--opamp", type=str, default="LM358")
    parser.add_argument("--max-iters", type=int, default=5)
    parser.add_argument("--work-dir", type=Path, default=PROJECT_ROOT / "workspace" / "demo_self_heal")
    parser.add_argument("--outputs-dir", type=Path, default=PROJECT_ROOT / "outputs")
    parser.add_argument("--production-opt", action="store_true", help="Enable mass-production Monte Carlo Cost-vs-Yield optimization")
    parser.add_argument("--mc-runs", type=int, default=100, help="Monte Carlo trial count when --production-opt is enabled")
    parser.add_argument("--mc-target-yield", type=float, default=95.0, help="Target yield %% for --production-opt")
    args = parser.parse_args()

    if args.demo_self_heal:
        spec = AFESpec(
            vin_pp_v=0.084,
            f_sig_min_hz=100.0,
            f_sig_max_hz=100.0,
            f_test_hz=100.0,
            target_gain_vv=50.0,
            target_fc_hz=1000.0,
            vcc_v=5.0,
            target_vbias_v=2.5,
            opamp="LM358",
        )
    else:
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

    result = run_afe_loop(
        initial_spec=spec,
        work_dir=args.work_dir,
        outputs_dir=args.outputs_dir,
        max_iters=args.max_iters,
        production_opt=args.production_opt,
        mc_runs=args.mc_runs,
        mc_target_yield_pct=args.mc_target_yield,
    )
    print(f"\n=== LOOP COMPLETE: {result['final_status']} in {result['total_iterations']} iteration(s) ===")
    print(f"History JSON: {result['history_path']}")
    for k, v in result["published_outputs"].items():
        print(f"Output [{k}]: {v}")
    return 0 if result["final_status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
