"""End-to-End 3-Case Differentiated Regression Runner.

Runs every case defined in `tests/test_cases.json` through the full isolated
pipeline:
  1. Deterministic AFE calculation + `ngspice` `.op/.ac/.noise/.tran` self-heal
     loop (`engine.afe_loop.run_afe_loop`) + optional 100-run Monte Carlo
     Cost-vs-Yield optimization (`engine.monte_carlo`).
  2. JLCEDA Pro CLI Schematic + ERC + Netlist verification + PCB auto-layout,
     routing, bottom GND pour, DRC=0 gate, and manufacturing deliverables
     export (`engine.eda_bridge.run_eda_bridge`).
  3. Isolated storage under `outputs/regression/<case_id>/` (sim/ + eda/) so no
     two cases overwrite each other's circuit parameters, plots, BOM, or Gerber.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import time
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from engine.afe_loop import run_afe_loop
from engine.calc_afe import AFESpec
from engine.eda_bridge import format_human_ohm, run_eda_bridge

DEFAULT_CASES_PATH = PROJECT_ROOT / "tests" / "test_cases.json"
DEFAULT_REGRESSION_OUT = PROJECT_ROOT / "outputs" / "regression"


def _fmt_cap(val_f: float) -> str:
    if val_f >= 1e-6:
        return f"{val_f * 1e6:g}uF"
    if val_f >= 1e-9:
        return f"{val_f * 1e9:g}nF"
    return f"{val_f * 1e12:g}pF"


def load_test_cases(cases_path: Path = DEFAULT_CASES_PATH) -> list[dict[str, Any]]:
    data = json.loads(cases_path.read_text(encoding="utf-8"))
    return list(data["cases"])


def run_single_case(
    case_cfg: dict[str, Any],
    *,
    output_root: Path = DEFAULT_REGRESSION_OUT,
    skip_eda: bool = False,
) -> dict[str, Any]:
    case_id = case_cfg["case_id"]
    short_id = case_cfg.get("short_id", case_id[:8])
    case_dir = output_root / case_id
    sim_out_dir = case_dir / "sim"
    eda_out_dir = case_dir / "eda"
    sim_work_dir = PROJECT_ROOT / "workspace" / "regression" / case_id

    sim_out_dir.mkdir(parents=True, exist_ok=True)
    eda_out_dir.mkdir(parents=True, exist_ok=True)

    spec_dict = case_cfg["spec"]
    spec = AFESpec(**spec_dict)

    print(f"\n==================== [{case_id}] START ====================", flush=True)
    t0 = time.perf_counter()

    # 1. SPICE Simulation + Self-Heal + Optional Monte Carlo
    sim_t0 = time.perf_counter()
    sim_summary = run_afe_loop(
        initial_spec=spec,
        work_dir=sim_work_dir,
        outputs_dir=sim_out_dir,
        max_iters=5,
        production_opt=bool(case_cfg.get("production_opt", False)),
        mc_runs=int(case_cfg.get("mc_runs", 100)),
        mc_target_yield_pct=float(case_cfg.get("mc_target_yield_pct", 95.0)),
    )
    sim_elapsed = round(time.perf_counter() - sim_t0, 2)

    params_path = sim_out_dir / "circuit_params.json"
    sim_report_path = sim_out_dir / "sim_report.json"
    params = json.loads(params_path.read_text(encoding="utf-8"))
    sim_report = json.loads(sim_report_path.read_text(encoding="utf-8"))

    s1 = params["stages"]["stage1_noninv_amp"]
    s2 = params["stages"]["stage2_sallen_key_lpf"]
    nominal_parts = {
        "opamp": params["opamp"]["part_name"],
        "R_f": format_human_ohm(float(s1["rf_ohm"])),
        "R_g": format_human_ohm(float(s1["rg_ohm"])),
        "C_in": _fmt_cap(float(s1["c_in_f"])),
        "R_sk1": format_human_ohm(float(s2["r_sk1_ohm"])),
        "R_sk2": format_human_ohm(float(s2["r_sk2_ohm"])),
        "C_sk1": _fmt_cap(float(s2["c_sk1_f"])),
        "C_sk2": _fmt_cap(float(s2["c_sk2_f"])),
    }

    sim_ok = sim_summary["final_status"] == "PASS"
    mc_rep = sim_summary.get("production_opt")
    mc_ok = True if not case_cfg.get("production_opt") else bool(mc_rep and mc_rep.get("status") == "PASS")

    # 2. JLCEDA Pro Schematic + PCB + Manufacturing Export
    eda_summary: dict[str, Any] | None = None
    eda_elapsed = 0.0
    eda_ok = True
    if not skip_eda:
        if not sim_ok:
            raise RuntimeError(f"Case {case_id} failed SPICE simulation; aborting EDA bridge.")
        eda_t0 = time.perf_counter()
        eda_rep = run_eda_bridge(
            params_path=params_path,
            preview_png_path=eda_out_dir / "visual" / "schematic_preview.png",
            report_path=eda_out_dir / "eda_bridge_report.json",
            project_prefix=f"afe-reg-{short_id}",
            with_pcb=True,
            case_name=case_id,
            case_output_dir=eda_out_dir,
        )
        eda_elapsed = round(time.perf_counter() - eda_t0, 2)
        pcb = eda_rep.get("pcb") or {}
        dels = pcb.get("deliverables") or {}
        erc_err = int((eda_rep.get("final_erc") or {}).get("error_count", -1))
        net_mm = int((eda_rep.get("final_netlist_comparison") or {}).get("mismatch_count", -1))
        drc_err = int((pcb.get("final_drc") or {}).get("total_count", -1))
        ratlines = int(pcb.get("unrouted_ratlines_count", -1))
        gerber_bytes = int((dels.get("gerber_zip") or {}).get("bytes", 0))
        bom_bytes = int((dels.get("bom_csv") or {}).get("bytes", 0))
        cpl_bytes = int((dels.get("cpl_csv") or {}).get("bytes", 0))

        eda_ok = (
            eda_rep.get("status") == "PASS"
            and erc_err == 0
            and net_mm == 0
            and drc_err == 0
            and ratlines == 0
            and gerber_bytes > 0
            and bom_bytes > 0
            and cpl_bytes > 0
        )
        eda_summary = {
            "status": eda_rep.get("status"),
            "project_eprj3_path": eda_rep.get("project_eprj3_path"),
            "erc_error_count": erc_err,
            "netlist_mismatch_count": net_mm,
            "pcb_drc_total_count": drc_err,
            "unrouted_ratlines": ratlines,
            "placed_pcb_components": pcb.get("placed_component_count"),
            "deliverables": {
                "gerber_zip": (dels.get("gerber_zip") or {}).get("path"),
                "gerber_bytes": gerber_bytes,
                "bom_csv": (dels.get("bom_csv") or {}).get("path"),
                "bom_bytes": bom_bytes,
                "cpl_csv": (dels.get("cpl_csv") or {}).get("path"),
                "cpl_bytes": cpl_bytes,
                "schematic_preview_png": (dels.get("schematic_preview_png") or {}).get("path"),
                "pcb_top_2d": (dels.get("pcb_top_2d") or {}).get("path"),
                "pcb_bottom_2d": (dels.get("pcb_bottom_2d") or {}).get("path"),
            },
            "report_path": (eda_out_dir / "eda_bridge_report.json").as_posix(),
        }

    total_elapsed = round(time.perf_counter() - t0, 2)
    m = sim_report["metrics"]
    noise = sim_report.get("noise") or {}

    record = {
        "case_id": case_id,
        "title": case_cfg["title"],
        "category": case_cfg.get("category"),
        "spec": spec_dict,
        "status": "PASS" if (sim_ok and mc_ok and eda_ok) else "FAIL",
        "elapsed_s": {
            "sim": sim_elapsed,
            "eda": eda_elapsed,
            "total": total_elapsed,
        },
        "sim": {
            "status": sim_summary["final_status"],
            "iterations": sim_summary["total_iterations"],
            "initial_opamp": spec_dict["opamp"],
            "final_opamp": sim_summary["final_opamp"],
            "nominal_parts": nominal_parts,
            "gain_measured_vv": round(float(m["gain_out_pb_vv"]), 3),
            "gain_error_pct": round(float(m["gain_error_pct"]), 3),
            "fc_measured_hz": round(float(m["fc_measured_hz"]), 2),
            "fc_error_pct": round(float(m["fc_error_pct"]), 3),
            "v_out_dc_v": round(float(m["v_out_dc_v"]), 4),
            "vout_pp_v": round(float(m["vout_pp_v"]), 4),
            "thd_pct": round(float(m["thd_pct"]), 4),
            "passband_noise_uv_rms": round(float(noise.get("passband_noise_out_rms_uv", m.get("passband_noise_out_rms_uv", 0.0))), 3),
            "total_noise_uv_rms": round(float(noise.get("v_noise_out_total_rms_uv", m.get("v_noise_out_total_rms_uv", 0.0))), 3),
            "snr_passband_db": round(float(noise.get("snr_passband_db", m.get("snr_passband_db", 0.0))), 3),
            "outputs_dir": sim_out_dir.as_posix(),
            "sim_report_path": sim_report_path.as_posix(),
            "circuit_params_path": params_path.as_posix(),
            "bode_plot": (sim_out_dir / "bode_plot.png").as_posix(),
            "transient_plot": (sim_out_dir / "transient_plot.png").as_posix(),
            "iter01_fail_transient_plot": (
                (sim_out_dir / "iter01_fail_transient_plot.png").as_posix()
                if (sim_out_dir / "iter01_fail_transient_plot.png").exists()
                else None
            ),
        },
        "monte_carlo": (
            {
                "status": mc_rep["status"],
                "n_runs": mc_rep["n_runs"],
                "baseline_yield_pct": mc_rep["comparison_table"]["baseline_low_cost"]["joint_yield_pct"],
                "optimized_yield_pct": mc_rep["comparison_table"]["optimized_selective_1pct"]["joint_yield_pct"],
                "upgraded_parts": mc_rep["comparison_table"]["optimized_selective_1pct"]["upgraded_parts"],
                "baseline_passive_cny": mc_rep["comparison_table"]["baseline_low_cost"]["passive_bom_cny"],
                "optimized_passive_cny": mc_rep["comparison_table"]["optimized_selective_1pct"]["passive_bom_cny"],
                "all_1pct_passive_cny": mc_rep["comparison_table"]["brute_force_all_1pct_ref"]["passive_bom_cny"],
                "savings_vs_all_1pct_pct": mc_rep["comparison_table"]["optimized_selective_1pct"]["passive_savings_vs_all_1pct_pct"],
                "mc_yield_hist_png": mc_rep["artifacts"]["mc_yield_hist_png"],
                "report_json": mc_rep["artifacts"]["report_json"],
            }
            if mc_rep
            else None
        ),
        "eda": eda_summary,
    }
    print(
        f"==================== [{case_id}] {record['status']} "
        f"(sim={sim_elapsed}s, eda={eda_elapsed}s, total={total_elapsed}s) ====================",
        flush=True,
    )
    return record


def run_regression(
    *,
    cases_path: Path = DEFAULT_CASES_PATH,
    output_root: Path = DEFAULT_REGRESSION_OUT,
    selected_ids: list[str] | None = None,
    skip_eda: bool = False,
) -> dict[str, Any]:
    cases = load_test_cases(cases_path)
    if selected_ids:
        wanted = set(selected_ids)
        cases = [c for c in cases if c["case_id"] in wanted or c.get("short_id") in wanted]
        if not cases:
            raise ValueError(f"No matching cases found for {selected_ids}")

    output_root.mkdir(parents=True, exist_ok=True)
    started = datetime.now(timezone.utc).isoformat()
    t0 = time.perf_counter()

    results = [
        run_single_case(c, output_root=output_root, skip_eda=skip_eda)
        for c in cases
    ]

    summary = {
        "started_at_utc": started,
        "finished_at_utc": datetime.now(timezone.utc).isoformat(),
        "total_elapsed_s": round(time.perf_counter() - t0, 2),
        "skip_eda": skip_eda,
        "all_passed": all(r["status"] == "PASS" for r in results),
        "case_count": len(results),
        "passed_count": sum(1 for r in results if r["status"] == "PASS"),
        "results": results,
    }
    summary_path = output_root / "regression_summary.json"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary["summary_path"] = summary_path.as_posix()
    return summary


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run 3-case differentiated E2E AFE regression suite")
    parser.add_argument("--cases-file", type=Path, default=DEFAULT_CASES_PATH)
    parser.add_argument("--output-root", type=Path, default=DEFAULT_REGRESSION_OUT)
    parser.add_argument("--cases", type=str, default=None, help="Comma-separated case_id or short_id filter")
    parser.add_argument("--skip-eda", action="store_true", help="Run SPICE/MC only without launching JLCEDA CLI")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    selected = [s.strip() for s in args.cases.split(",") if s.strip()] if args.cases else None
    summary = run_regression(
        cases_path=args.cases_file,
        output_root=args.output_root,
        selected_ids=selected,
        skip_eda=args.skip_eda,
    )
    print("\n=== REGRESSION SUMMARY ===")
    for r in summary["results"]:
        eda_str = (
            f"ERC={r['eda']['erc_error_count']}, NetMM={r['eda']['netlist_mismatch_count']}, "
            f"DRC={r['eda']['pcb_drc_total_count']}, Rat={r['eda']['unrouted_ratlines']}"
            if r["eda"]
            else "EDA=SKIPPED"
        )
        mc_str = (
            f", MC={r['monte_carlo']['baseline_yield_pct']}%->{r['monte_carlo']['optimized_yield_pct']}%"
            if r["monte_carlo"]
            else ""
        )
        print(
            f"  [{r['status']}] {r['case_id']}: {r['sim']['initial_opamp']}->{r['sim']['final_opamp']} "
            f"(iters={r['sim']['iterations']}), Gain={r['sim']['gain_measured_vv']}x ({r['sim']['gain_error_pct']:+.2f}%), "
            f"fc={r['sim']['fc_measured_hz']}Hz ({r['sim']['fc_error_pct']:+.2f}%), "
            f"THD={r['sim']['thd_pct']:.3f}%, SNR={r['sim']['snr_passband_db']:.2f}dB{mc_str} | {eda_str}"
        )
    print(f"Summary JSON: {summary['summary_path']} (total {summary['total_elapsed_s']}s)")
    return 0 if summary["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
