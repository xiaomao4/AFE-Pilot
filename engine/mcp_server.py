"""Zero-dependency Standard MCP Server (JSON-RPC 2.0 over stdio) for AFE-Pilot v2.0 (Phase 6A).

Implemented strictly with the Python standard library (zero external `mcp` package needed).
Supports both standard MCP newline-delimited JSON-RPC 2.0 (NDJSON) and `Content-Length:`
framed stdio transports, automatically replying in the caller's framing format.

All tool invocations redirect Python `stdout` to `sys.stderr` via `contextlib.redirect_stdout`
so engine progress logs can never corrupt the JSON-RPC protocol stream.

Exposed 14 cohesive hardware engineering tools (frozen interface, all wired directly to real engine modules):
  1. query_engineering_memory
  2. parse_afe_spec
  3. explore_pareto_candidates
  4. simulate_and_heal_afe
  5. run_red_team_audit
  6. audit_and_refactor_eprj3
  7. generate_firmware_calibration
  8. build_afe_in_jlceda
  9. onboard_custom_part
  10. back_annotate_pcb_parasitics
  11. diagnose_bench_measurements
  12. design_adc_kickback_filter
  13. diagnose_oscilloscope_csv
  14. analyze_precision_error_budget
"""

from __future__ import annotations

import contextlib
import json
from pathlib import Path
import sys
import tempfile
import traceback
from typing import Any, Callable

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

SERVER_NAME = "afe-pilot-mcp"
SERVER_VERSION = "2.0.0"
SUPPORTED_PROTOCOL_VERSION = "2024-11-05"

# JSON-RPC 2.0 standard error codes
ERR_PARSE = -32700
ERR_INVALID_REQUEST = -32600
ERR_METHOD_NOT_FOUND = -32601
ERR_INVALID_PARAMS = -32602
ERR_INTERNAL = -32603


class InvalidParamsError(ValueError):
    """Raised when a tool call has missing or malformed arguments -> JSON-RPC -32602."""


def _rel_or_name(path: Path | str | None) -> str | None:
    if not path:
        return None
    p = Path(path)
    try:
        return p.resolve().relative_to(PROJECT_ROOT.resolve()).as_posix()
    except Exception:
        return p.resolve().as_posix()


def _resolve_work_dir(output_dir: str | None, prefix: str) -> Path:
    if output_dir:
        d = Path(output_dir).expanduser().resolve()
        d.mkdir(parents=True, exist_ok=True)
        return d
    return Path(tempfile.mkdtemp(prefix=f"afe_mcp_{prefix}_"))


def _require_str(args: dict[str, Any], key: str) -> str:
    val = args.get(key)
    if not isinstance(val, str) or not val.strip():
        raise InvalidParamsError(f"Missing or empty required string parameter: '{key}'")
    return val.strip()


def _opt_float(args: dict[str, Any], key: str, default: float) -> float:
    val = args.get(key, default)
    try:
        return float(val)
    except (TypeError, ValueError) as exc:
        raise InvalidParamsError(f"Parameter '{key}' must be a number, got {val!r}") from exc


def _opt_int(args: dict[str, Any], key: str, default: int) -> int:
    val = args.get(key, default)
    if isinstance(val, bool):
        raise InvalidParamsError(f"Parameter '{key}' must be an integer, got boolean {val!r}")
    try:
        return int(val)
    except (TypeError, ValueError) as exc:
        raise InvalidParamsError(f"Parameter '{key}' must be an integer, got {val!r}") from exc


def _opt_bool(args: dict[str, Any], key: str, default: bool) -> bool:
    val = args.get(key, default)
    if isinstance(val, bool):
        return val
    raise InvalidParamsError(f"Parameter '{key}' must be a boolean, got {val!r}")


# ============================================================================
# 14 Real Engine Tool Implementations (Frozen Public Interface)
# ============================================================================


def _tool_query_engineering_memory(args: dict[str, Any]) -> dict[str, Any]:
    from engine.calc_afe import AFESpec
    from engine.memory_store import DEFAULT_MEMORY_PATH, load_memory_store, query_lessons

    mem_path = Path(args["memory_path"]).resolve() if args.get("memory_path") else DEFAULT_MEMORY_PATH
    store = load_memory_store(mem_path)
    all_lessons = store.get("lessons") or []

    def _slim_lesson(lsn: dict[str, Any]) -> dict[str, Any]:
        return {
            "lesson_id": lsn.get("lesson_id"),
            "symptom_code": lsn.get("symptom_code"),
            "root_cause": lsn.get("root_cause"),
            "avoidance_action": lsn.get("avoidance_action"),
        }

    if _opt_bool(args, "list_all", False):
        return {
            "memory_store": _rel_or_name(mem_path),
            "total_lessons_in_store": len(all_lessons),
            "lessons": [_slim_lesson(x) for x in all_lessons],
        }

    vcc_v = _opt_float(args, "vcc_v", 5.0)
    target_gain_vv = _opt_float(args, "target_gain_vv", 50.0)
    vin_pp_v = _opt_float(args, "vin_pp_v", 0.084)
    target_fc_hz = _opt_float(args, "target_fc_hz", 1000.0)
    target_vbias_v = _opt_float(args, "target_vbias_v", vcc_v / 2.0)
    opamp = str(args.get("opamp") or "auto")

    spec = AFESpec(
        vin_pp_v=vin_pp_v,
        f_sig_min_hz=10.0,
        f_sig_max_hz=max(100.0, target_fc_hz * 0.5),
        target_gain_vv=target_gain_vv,
        target_fc_hz=target_fc_hz,
        vcc_v=vcc_v,
        target_vbias_v=target_vbias_v,
        f_test_hz=100.0,
        opamp=opamp,
        r_load_ohm=100_000.0,
    )
    res = query_lessons(spec, store_path=mem_path)
    return {
        "memory_store": _rel_or_name(mem_path),
        "total_lessons_in_store": len(all_lessons),
        "matched_count": res["matched_count"],
        "matched_lessons": [_slim_lesson(x) for x in (res.get("matched_lessons") or [])],
        "recommended_overrides": res["recommended_overrides"],
    }


def _s4_env(
    evidence_type: str,
    *,
    opamp: str | None = None,
    heuristic: bool = False,
    extra_note: str | None = None,
) -> dict[str, Any]:
    from engine.confidence_layer import build_confidence_envelope

    return build_confidence_envelope(
        evidence_type=evidence_type,
        opamp=opamp,
        heuristic=heuristic,
        extra_note=extra_note,
        compact=True,
    )


def _tool_parse_afe_spec(args: dict[str, Any]) -> dict[str, Any]:
    from engine.spec_parser import parse_fuzzy_requirement

    req_text = _require_str(args, "requirement_text")
    overrides = args.get("overrides")
    if overrides is not None and not isinstance(overrides, dict):
        raise InvalidParamsError("Parameter 'overrides' must be a JSON object if provided.")
    return parse_fuzzy_requirement(req_text, overrides=overrides)


def _tool_explore_pareto_candidates(args: dict[str, Any]) -> dict[str, Any]:
    from engine.calc_afe import AFESpec
    from engine.pareto_explorer import explore_pareto_branches

    vcc_v = _opt_float(args, "vcc_v", 5.0)
    target_gain_vv = _opt_float(args, "target_gain_vv", 50.0)
    target_fc_hz = _opt_float(args, "target_fc_hz", 1000.0)
    vin_pp_v = _opt_float(args, "vin_pp_v", 0.06)
    target_vbias_v = _opt_float(args, "target_vbias_v", vcc_v / 2.0)
    mc_trials = _opt_int(args, "mc_trials", 30)
    if mc_trials < 5 or mc_trials > 200:
        raise InvalidParamsError("Parameter 'mc_trials' must be in [5, 200].")
    include_domestic_alt = _opt_bool(args, "include_domestic_alt", False)
    batch_qty = _opt_int(args, "batch_qty", 100)
    if batch_qty < 1 or batch_qty > 100000:
        raise InvalidParamsError("Parameter 'batch_qty' must be in [1, 100000].")

    out_dir = _resolve_work_dir(args.get("output_dir"), "pareto")
    spec = AFESpec(
        vin_pp_v=vin_pp_v,
        f_sig_min_hz=10.0,
        f_sig_max_hz=max(100.0, target_fc_hz * 0.5),
        target_gain_vv=target_gain_vv,
        target_fc_hz=target_fc_hz,
        vcc_v=vcc_v,
        target_vbias_v=target_vbias_v,
        f_test_hz=100.0,
        opamp="auto",
        r_load_ohm=100_000.0,
    )
    rep = explore_pareto_branches(
        spec,
        mc_trials=mc_trials,
        work_root=out_dir / "work",
        out_json=out_dir / "pareto_report.json",
        out_md=out_dir / "pareto_summary.md",
        out_png=out_dir / "pareto_frontier.png",
        include_domestic_alt=include_domestic_alt,
        batch_qty=batch_qty,
    )
    return {
        "batch_qty": batch_qty,
        "include_domestic_alt": include_domestic_alt,
        "eligible_opamps": rep["eligible_opamps"],
        "excluded_opamps": [
            {"part_name": ex.get("part_name"), "reason": ex.get("reason")}
            for ex in (rep.get("excluded_opamps") or [])
        ],
        "recommendation": rep["recommendation"],
        "branches": [
            {
                "branch_id": b["branch_id"],
                "branch_label": b["branch_label"],
                "opamp": b["opamp"],
                "opamp_lcsc": b["opamp_lcsc"],
                "total_board_cny": b["bom"]["total_board_cny"],
                "effective_board_cny": (b["bom"].get("smt_cost") or {}).get("effective_board_cny"),
                "sim_status": b["sim_status"],
                "clipping_detected": b["clipping_detected"],
                "thd_pct": b["metrics"]["thd_pct"],
                "snr_db": b["metrics"]["snr_db"],
                "joint_yield_pct": b["monte_carlo"]["joint_yield_pct"],
                "pareto_status": b["pareto_status"],
            }
            for b in rep["branches"]
        ],
        "artifacts": {
            "report_json": _rel_or_name(out_dir / "pareto_report.json"),
            "summary_md": _rel_or_name(out_dir / "pareto_summary.md"),
            "frontier_png": _rel_or_name(out_dir / "pareto_frontier.png"),
        },
        "confidence_envelope": _s4_env(
            "simulation",
            opamp=str((rep.get("recommendation") or {}).get("opamp") or "MCP6002"),
        ),
    }


def _tool_simulate_and_heal_afe(args: dict[str, Any]) -> dict[str, Any]:
    from engine.afe_loop import run_afe_loop
    from engine.calc_afe import AFESpec
    from engine.topologies import (
        INASpec,
        Notch50HzSpec,
        TIASpec,
        design_and_sim_ina_afe,
        design_and_sim_notch_50hz,
        design_and_sim_tia_afe,
    )

    topo = str(args.get("topology") or "standard_afe").strip().lower()
    spec_in = args.get("spec") or {}
    if not isinstance(spec_in, dict):
        raise InvalidParamsError("Parameter 'spec' must be a JSON object.")

    out_dir = _resolve_work_dir(args.get("output_dir"), f"sim_{topo}")

    from engine.stability_analyzer import get_part_model_provenance

    def _compact_prov(part_key: str) -> dict[str, Any]:
        p = get_part_model_provenance(part_key)
        return {
            "part_name": p["part_name"],
            "model_source": p["model_source"],
            "confidence_tier": p["confidence_tier"],
            "open_loop_ro_ohm": p["open_loop_ro_ohm"],
            "bench_verification_required": p["bench_verification_required"],
        }

    if topo == "ina_afe":
        ina_spec = INASpec(
            vin_diff_pp_v=float(spec_in.get("vin_diff_pp_v", 0.020)),
            target_gain_vv=float(spec_in.get("target_gain_vv", 100.0)),
            vcc_v=float(spec_in.get("vcc_v", 5.0)),
            target_vref_v=float(spec_in.get("target_vref_v", 2.5)),
            target_fc_hz=float(spec_in.get("target_fc_hz", 200.0)),
            f_test_hz=float(spec_in.get("f_test_hz", 20.0)),
            use_ref3025=bool(spec_in.get("use_ref3025", True)),
            enable_lpf=bool(spec_in.get("enable_lpf", True)),
            lpf_opamp=str(spec_in.get("lpf_opamp", "MCP6002")),
        )
        res = design_and_sim_ina_afe(ina_spec, work_dir=out_dir)
        return {"topology": "ina_afe", **res, "model_provenance": _compact_prov("INA333")}

    if topo == "tia_afe":
        tia_spec = TIASpec(
            iin_max_a=float(spec_in.get("iin_max_a", 20e-6)),
            target_rf_ohm=float(spec_in.get("target_rf_ohm", 100_000.0)),
            c_pd_f=float(spec_in.get("c_pd_f", 20e-12)),
            vcc_v=float(spec_in.get("vcc_v", 5.0)),
            vbias_v=float(spec_in.get("vbias_v", 0.25)),
            opamp=str(spec_in.get("opamp", "auto")),
            f_test_hz=float(spec_in.get("f_test_hz", 1000.0)),
            peaking_limit_db=float(spec_in.get("peaking_limit_db", 2.0)),
        )
        res = design_and_sim_tia_afe(tia_spec, work_dir=out_dir)
        return {"topology": "tia_afe", **res, "model_provenance": _compact_prov(str(res.get("opamp") or "OPA2376"))}

    if topo == "notch_50hz":
        n_spec = Notch50HzSpec(
            f_notch_hz=float(spec_in.get("f_notch_hz", 50.0)),
            notch_q=float(spec_in.get("notch_q", 4.0)),
            vcc_v=float(spec_in.get("vcc_v", 5.0)),
            target_vbias_v=float(spec_in.get("target_vbias_v", 2.5)),
            vin_pp_v=float(spec_in.get("vin_pp_v", 1.0)),
            opamp=str(spec_in.get("opamp", "MCP6002")),
            min_notch_depth_db=float(spec_in.get("min_notch_depth_db", 20.0)),
        )
        res = design_and_sim_notch_50hz(n_spec, work_dir=out_dir)
        return {"topology": "notch_50hz", **res, "model_provenance": _compact_prov(n_spec.opamp)}

    if topo == "current_sense_afe":
        from engine.topologies import CurrentSenseSpec, design_and_sim_current_sense_afe

        csa_spec = CurrentSenseSpec(
            i_max_a=float(spec_in.get("i_max_a", 2.0)),
            v_bus_v=float(spec_in.get("v_bus_v", 12.0)),
            vcc_v=float(spec_in.get("vcc_v", 5.0)),
            bidirectional=bool(spec_in.get("bidirectional", True)),
            mode=str(spec_in.get("mode", "high_side")),
            enable_esd=bool(spec_in.get("enable_esd", True)),
        )
        res = design_and_sim_current_sense_afe(csa_spec, work_dir=out_dir)
        return {"topology": "current_sense_afe", **res, "model_provenance": _compact_prov("INA199B1")}

    if topo != "standard_afe":
        raise InvalidParamsError(
            f"Unsupported topology {topo!r}; expected one of: standard_afe, ina_afe, tia_afe, notch_50hz, current_sense_afe."
        )

    vcc_v = float(spec_in.get("vcc_v", 5.0))
    afe_spec = AFESpec(
        vin_pp_v=float(spec_in.get("vin_pp_v", 0.084)),
        f_sig_min_hz=float(spec_in.get("f_sig_min_hz", 10.0)),
        f_sig_max_hz=float(spec_in.get("f_sig_max_hz", 500.0)),
        target_gain_vv=float(spec_in.get("target_gain_vv", 50.0)),
        target_fc_hz=float(spec_in.get("target_fc_hz", 1000.0)),
        vcc_v=vcc_v,
        target_vbias_v=float(spec_in.get("target_vbias_v", vcc_v / 2.0)),
        f_test_hz=float(spec_in.get("f_test_hz", 100.0)),
        opamp=str(spec_in.get("opamp", "LM358")),
        r_load_ohm=float(spec_in.get("r_load_ohm", 100_000.0)),
    )
    max_iters = _opt_int(args, "max_iters", 5)
    production_opt = _opt_bool(args, "production_opt", False)
    use_memory = _opt_bool(args, "use_memory", False)
    mem_path = Path(args["memory_path"]).resolve() if args.get("memory_path") else None

    res = run_afe_loop(
        initial_spec=afe_spec,
        work_dir=out_dir / "work",
        outputs_dir=out_dir / "outputs",
        max_iters=max_iters,
        production_opt=production_opt,
        mc_runs=_opt_int(args, "mc_runs", 50),
        use_memory=use_memory,
        memory_path=mem_path,
    )
    sim_rep_p = out_dir / "outputs" / "sim_report.json"
    sim_rep = json.loads(sim_rep_p.read_text(encoding="utf-8")) if sim_rep_p.exists() else {}
    return {
        "topology": "standard_afe",
        "status": res["final_status"],
        "iterations": res["total_iterations"],
        "final_opamp": res["final_opamp"],
        "metrics": sim_rep.get("metrics") or {},
        "checks": sim_rep.get("checks") or {},
        "failure_codes": sim_rep.get("failure_codes") or [],
        "model_provenance": _compact_prov(str(res["final_opamp"])),
        "confidence_envelope": _s4_env("simulation", opamp=str(res["final_opamp"])),
        "artifacts": {
            "circuit_params_json": _rel_or_name(out_dir / "outputs" / "circuit_params.json"),
            "sim_report_json": _rel_or_name(sim_rep_p),
            "bode_plot_png": _rel_or_name(out_dir / "outputs" / "bode_plot.png"),
            "transient_plot_png": _rel_or_name(out_dir / "outputs" / "transient_plot.png"),
        },
    }


def _tool_run_red_team_audit(args: dict[str, Any]) -> dict[str, Any]:
    from engine.red_team_critic import run_red_team_audit

    params = args.get("params")
    if params is None:
        p_path = args.get("params_path")
        if p_path:
            fp = Path(p_path).expanduser().resolve()
            if not fp.exists():
                raise InvalidParamsError(f"params_path does not exist: {p_path}")
            params = json.loads(fp.read_text(encoding="utf-8"))
        else:
            default_p = PROJECT_ROOT / "outputs" / "circuit_params.json"
            if not default_p.exists():
                raise InvalidParamsError("Provide 'params' object or valid 'params_path'.")
            params = json.loads(default_p.read_text(encoding="utf-8"))
    if not isinstance(params, dict):
        raise InvalidParamsError("Parameter 'params' must be a JSON object.")

    mem_path = Path(args["memory_path"]).resolve() if args.get("memory_path") else (PROJECT_ROOT / "memory" / "lessons_learned.json")
    out_rep = Path(args["out_report_path"]).resolve() if args.get("out_report_path") else None

    return run_red_team_audit(
        params,
        sim_report=args.get("sim_report"),
        cal_report=args.get("cal_report"),
        sch_layout=args.get("sch_layout"),
        pcb_layout_meta=args.get("pcb_layout_meta"),
        passive_tolerances_pct=args.get("passive_tolerances_pct"),
        require_high_precision=_opt_bool(args, "require_high_precision", True),
        require_test_points=_opt_bool(args, "require_test_points", True),
        record_to_memory=_opt_bool(args, "record_to_memory", False),
        memory_path=mem_path,
        out_report_path=out_rep,
    )


def _tool_audit_and_refactor_eprj3(args: dict[str, Any]) -> dict[str, Any]:
    from engine.audit_refactor import create_sample_eprj3_project, run_audit_and_refactor

    mode = str(args.get("mode") or "offline").strip().lower()
    if mode not in ("offline", "cli"):
        raise InvalidParamsError("Parameter 'mode' must be 'offline' or 'cli'.")

    out_dir = _resolve_work_dir(args.get("output_dir"), "audit_refactor")
    use_demo = _opt_bool(args, "use_demo_sample", False)
    src_raw = args.get("source_eprj3")
    if use_demo:
        src_eprj3 = create_sample_eprj3_project(
            out_dir / "src",
            project_name="demo-bad-afe",
            opamp_key=str(args.get("demo_opamp") or "LM358"),
            vcc_v=_opt_float(args, "vcc_v", 5.0),
            filter_cap_dielectric="X7R",
            resistor_5pct=True,
            include_bad_u_question_tp=True,
            include_all_valid_tps=False,
        )
    elif src_raw:
        src_eprj3 = Path(str(src_raw)).expanduser().resolve()
        if not src_eprj3.exists():
            raise InvalidParamsError(f"source_eprj3 file not found: {src_raw}")
    else:
        raise InvalidParamsError("Provide 'source_eprj3' path or set 'use_demo_sample': true.")

    # Isolate memory automatically unless caller specifies memory_path explicitly
    mem_path = Path(args["memory_path"]).resolve() if args.get("memory_path") else (out_dir / "isolated_memory.json")
    op_spec = args.get("operating_spec") or {
        "vcc_v": _opt_float(args, "vcc_v", 5.0),
        "vin_pp_v": 0.084,
        "target_gain_vv": 50.0,
        "target_fc_hz": 1000.0,
        "target_vbias_v": 2.5,
    }

    rep = run_audit_and_refactor(
        src_eprj3,
        work_root=out_dir / "work",
        mode=mode,
        operating_spec=op_spec,
        max_iters=_opt_int(args, "max_iters", 3),
        mc_trials=_opt_int(args, "mc_trials", 30),
        validate_format=_opt_bool(args, "validate_format", True),
        memory_path=mem_path,
        out_report_json=out_dir / "audit_refactor_report.json",
        out_summary_md=out_dir / "audit_refactor_summary.md",
        out_plot_png=out_dir / "audit_before_after.png",
    )
    after = rep["after_audit"]
    return {
        "mode": mode,
        "source_immutable_verified": rep["source_immutable_verified"],
        "final_status": rep["final_status"],
        "iterations_used": rep["iterations_used"],
        "before_defects": rep["before_audit"]["defect_count"],
        "after_defects": after["defect_count"],
        "before_opamp": rep["before_audit"]["extracted_summary"]["opamp"],
        "after_opamp": after["extracted_summary"]["opamp"],
        "after_test_points": after["extracted_summary"]["test_point_designators"],
        "red_team_score": after["red_team"]["score_100"],
        "visual_score": after["visual_audit"]["score_100"],
        "format_validate_ok": after["format_validate"]["ok"],
        "patches_applied_count": len(rep["patches_applied"]),
        "memory_recorded_ids": rep["memory_recorded_ids"],
        "confidence_envelope": _s4_env("simulation", opamp=str(after["extracted_summary"]["opamp"])),
        "artifacts": {
            "report_json": _rel_or_name(out_dir / "audit_refactor_report.json"),
            "summary_md": _rel_or_name(out_dir / "audit_refactor_summary.md"),
            "before_after_png": _rel_or_name(out_dir / "audit_before_after.png"),
        },
    }


def _tool_generate_firmware_calibration(args: dict[str, Any]) -> dict[str, Any]:
    from engine.debug_guide_gen import generate_debug_manual
    from engine.firmware_cal_gen import DEFAULT_PARAMS_PATH, DEFAULT_SIM_REPORT_PATH, generate_calibration_bundle

    params_p = Path(args["params_path"]).expanduser().resolve() if args.get("params_path") else DEFAULT_PARAMS_PATH
    sim_p = Path(args["sim_report_path"]).expanduser().resolve() if args.get("sim_report_path") else DEFAULT_SIM_REPORT_PATH
    if not params_p.exists():
        raise InvalidParamsError(f"params_path not found: {params_p}")
    if not sim_p.exists():
        raise InvalidParamsError(f"sim_report_path not found: {sim_p}")

    out_dir = _resolve_work_dir(args.get("output_dir"), "fw_cal")
    cal_rep = generate_calibration_bundle(
        params_path=params_p,
        sim_report_path=sim_p,
        firmware_dir=out_dir / "firmware",
        cal_report_path=out_dir / "calibration_report.json",
    )
    debug_md_rel: str | None = None
    if _opt_bool(args, "generate_debug_manual", True):
        debug_res = generate_debug_manual(
            params_path=params_p,
            sim_report_path=sim_p,
            cal_report_path=out_dir / "calibration_report.json",
            out_md_path=out_dir / "debug_manual.md",
        )
        raw_md = debug_res.get("manual_path") if isinstance(debug_res, dict) else debug_res
        debug_md_rel = _rel_or_name(raw_md) if raw_md else _rel_or_name(out_dir / "debug_manual.md")
    ver = cal_rep["verification"]
    ads = cal_rep["calibration_profile"]["ads1115"]
    return {
        "status": cal_rep["status"],
        "ads1115_part": ads["lcsc_part_id"],
        "ads1115_config_hex": ads["config_word_hex"],
        "uncalibrated_max_err_pct": ver["uncalibrated_max_err_pct"],
        "calibrated_max_err_pct": ver["calibrated_max_err_pct"],
        "error_reduction_ratio": ver["error_reduction_ratio"],
        "artifacts": {
            "header_h": _rel_or_name(out_dir / "firmware" / "afe_cal_driver.h"),
            "source_c": _rel_or_name(out_dir / "firmware" / "afe_cal_driver.c"),
            "driver_py": _rel_or_name(out_dir / "firmware" / "afe_cal_driver.py"),
            "calibration_report_json": _rel_or_name(out_dir / "calibration_report.json"),
            "debug_manual_md": debug_md_rel,
        },
    }


def _tool_build_afe_in_jlceda(args: dict[str, Any]) -> dict[str, Any]:
    from engine.calc_afe import DEFAULT_PARTS_PATH, load_parts_catalog
    from engine.eda_bridge import (
        DEFAULT_PARAMS_PATH,
        SUPPORTED_TOPOLOGIES,
        run_eda_bridge,
        verify_topology_board_offline,
    )

    topo_name = str(args.get("topology") or "standard_afe").strip().lower()
    if topo_name not in SUPPORTED_TOPOLOGIES:
        raise InvalidParamsError(f"Unsupported topology {topo_name!r}; expected one of {SUPPORTED_TOPOLOGIES}.")

    enable_tp = _opt_bool(args, "enable_test_points", True)
    with_pcb = _opt_bool(args, "with_pcb", True)
    # Safe default: dry_run=True performs full offline geometry/topology/TP validation without launching GUI desktop.
    dry_run = _opt_bool(args, "dry_run", True)

    params_obj = args.get("params")
    params_p = Path(args["params_path"]).expanduser().resolve() if args.get("params_path") else DEFAULT_PARAMS_PATH

    if dry_run:
        parts_cfg = load_parts_catalog(DEFAULT_PARTS_PATH)
        if isinstance(params_obj, dict) and params_obj:
            params = params_obj
        elif args.get("params_path"):
            if not params_p.exists():
                raise InvalidParamsError(f"params_path not found: {params_p}")
            params = json.loads(params_p.read_text(encoding="utf-8"))
        elif topo_name == "standard_afe":
            if not params_p.exists():
                raise InvalidParamsError(f"params_path not found: {params_p}")
            params = json.loads(params_p.read_text(encoding="utf-8"))
        else:
            from engine.topologies import (
                CurrentSenseSpec,
                INASpec,
                Notch50HzSpec,
                TIASpec,
                design_and_sim_current_sense_afe,
                design_and_sim_ina_afe,
                design_and_sim_notch_50hz,
                design_and_sim_tia_afe,
            )

            if topo_name == "ina_afe":
                params = design_and_sim_ina_afe(INASpec())
            elif topo_name == "tia_afe":
                params = design_and_sim_tia_afe(TIASpec())
            elif topo_name == "current_sense_afe":
                params = design_and_sim_current_sense_afe(CurrentSenseSpec())
            else:
                params = design_and_sim_notch_50hz(Notch50HzSpec())

        ver = verify_topology_board_offline(
            params,
            parts_cfg,
            topology=topo_name,
            enable_test_points=enable_tp,
            with_pcb=with_pcb,
        )
        return {
            "mode": "dry_run",
            "topology": topo_name,
            "opamp": ver["opamp_or_ic"],
            "overall_valid": ver["overall_valid"],
            "schematic_layout_valid": ver["schematic_layout_valid"],
            "schematic_issues": ver["schematic_issues"],
            "pcb_layout_valid": ver["pcb_layout_valid"],
            "pcb_issues": ver["pcb_issues"],
            "consistency_issues": ver["consistency_issues"],
            "expected_component_count": ver["schematic_placement_slots"],
            "expected_pcb_component_count": ver["expected_pcb_component_count"],
            "expected_net_count": ver["expected_net_count"],
            "expected_net_nodes": ver["expected_component_count"],
            "tp_designators": ver["tp_designators"],
            "u1_directional_pin_map": ver["u1_directional_pin_map"],
            "note": "dry_run=true validated deterministic schematic/PCB plans offline. Pass dry_run=false to drive live JLCEDA Pro CLI.",
        }

    if not params_p.exists():
        raise InvalidParamsError(f"params_path not found: {params_p}")

    out_dir = _resolve_work_dir(args.get("output_dir"), "jlceda_build")
    rep = run_eda_bridge(
        params_path=params_p,
        preview_png_path=out_dir / "schematic_preview.png",
        report_path=out_dir / "eda_bridge_report.json",
        with_pcb=with_pcb,
        case_name=str(args.get("case_name") or "mcp_afe_build"),
        case_output_dir=out_dir,
        enable_test_points=enable_tp,
        topology=topo_name,
    )
    pcb = rep.get("pcb") or {}
    return {
        "mode": "live_cli",
        "overall_passed": rep.get("overall_passed"),
        "project_eprj3": _rel_or_name(rep.get("project_eprj3_path")),
        "erc_error_count": (rep.get("final_erc") or {}).get("error_count"),
        "netlist_match": (rep.get("final_netlist_comparison") or {}).get("match"),
        "pcb_drc_total_count": (pcb.get("final_drc") or {}).get("total_count") if pcb else None,
        "report_json": _rel_or_name(out_dir / "eda_bridge_report.json"),
    }


def _tool_onboard_custom_part(args: dict[str, Any]) -> dict[str, Any]:
    from engine.part_onboarder import onboard_part

    spec = args.get("spec")
    if not isinstance(spec, dict) or not spec:
        raise InvalidParamsError("Parameter 'spec' is required and must be a non-empty JSON object.")

    mode = str(args.get("mode") or "offline").strip().lower()
    if mode not in ("offline", "cli"):
        raise InvalidParamsError("Parameter 'mode' must be 'offline' or 'cli'.")

    out_dir = _resolve_work_dir(args.get("output_dir"), "onboard_part")
    reg_path = (
        Path(str(args["custom_registry_path"])).expanduser().resolve()
        if args.get("custom_registry_path")
        else (out_dir / "custom_parts_registry.json")
    )
    lib_path = (
        Path(str(args["custom_models_lib_path"])).expanduser().resolve()
        if args.get("custom_models_lib_path")
        else (out_dir / "custom_parts_models.lib")
    )
    # Guard against accidental mutation of the built-in repo golden whitelist via MCP
    golden_whitelist = (PROJECT_ROOT / "configs" / "jlc_basic_parts.json").resolve()
    if reg_path == golden_whitelist:
        raise InvalidParamsError(
            "Direct mutation of built-in configs/jlc_basic_parts.json is blocked via MCP; pass an isolated custom_registry_path."
        )

    res = onboard_part(
        spec,
        mode=mode,
        custom_registry_path=reg_path,
        custom_models_lib_path=lib_path,
        run_spice_smoke=_opt_bool(args, "run_spice_smoke", True),
        work_dir=out_dir / "smoke_work",
    )
    if res.get("registry_path"):
        res["registry_path"] = _rel_or_name(res["registry_path"])
    if res.get("models_lib_path"):
        res["models_lib_path"] = _rel_or_name(res["models_lib_path"])
    return res


def _tool_back_annotate_pcb_parasitics(args: dict[str, Any]) -> dict[str, Any]:
    from engine.parasitic_backannotator import (
        DEFAULT_PARAMS_PATH,
        DEFAULT_PCB_META_PATH,
        STACKUP_PRESETS,
        run_full_parasitic_backannotation,
    )

    topo = str(args.get("topology") or "both").strip().lower()
    if topo not in ("standard_afe", "tia_afe", "both"):
        raise InvalidParamsError("Parameter 'topology' must be 'standard_afe', 'tia_afe', or 'both'.")
    stackup = str(args.get("stackup") or "jlcpcb_2layer_1p6mm").strip()
    if stackup not in STACKUP_PRESETS:
        raise InvalidParamsError(f"Unknown stackup {stackup!r}; expected one of {list(STACKUP_PRESETS.keys())}.")

    pcb_meta_p = Path(str(args["pcb_meta_path"])).expanduser().resolve() if args.get("pcb_meta_path") else DEFAULT_PCB_META_PATH
    params_p = Path(str(args["params_path"])).expanduser().resolve() if args.get("params_path") else DEFAULT_PARAMS_PATH
    if topo in ("standard_afe", "both"):
        if not pcb_meta_p.exists():
            raise InvalidParamsError(f"pcb_meta_path not found: {pcb_meta_p}")
        if not params_p.exists():
            raise InvalidParamsError(f"params_path not found: {params_p}")

    out_dir = _resolve_work_dir(args.get("output_dir"), "parasitics")
    rep = run_full_parasitic_backannotation(
        topology=topo,
        pcb_meta_path=pcb_meta_p,
        params_path=params_p,
        stackup_name=stackup,
        auto_compensate=_opt_bool(args, "auto_compensate", True),
        out_json=out_dir / "post_layout_parasitic_report.json",
        out_png=out_dir / "post_layout_parasitic_bode.png",
        work_dir=out_dir / "work",
    )
    artifacts = {
        "report_json": _rel_or_name(out_dir / "post_layout_parasitic_report.json"),
        "bode_png": _rel_or_name(out_dir / "post_layout_parasitic_bode.png") if (rep.get("artifacts") or {}).get("bode_png") else None,
    }
    std_raw = rep.get("standard_afe_post_layout")
    std_slim = None
    if isinstance(std_raw, dict):
        std_nodes = ((std_raw.get("extraction") or {}).get("nodes") or {})
        std_slim = {
            "status": std_raw.get("status"),
            "post_layout_alert": std_raw.get("post_layout_alert"),
            "deltas": std_raw.get("deltas"),
            "pre_layout": std_raw.get("pre_layout"),
            "post_layout": std_raw.get("post_layout"),
            "node_c_par_pf": {k: v.get("c_par_total_pf") for k, v in std_nodes.items() if isinstance(v, dict)},
        }
    tia_raw = rep.get("tia_post_layout")
    tia_slim = None
    if isinstance(tia_raw, dict):
        tia_nodes = ((tia_raw.get("extraction") or {}).get("nodes") or {})
        tia_slim = {
            "self_heal_status": tia_raw.get("self_heal_status"),
            "peaking_alert_triggered": tia_raw.get("peaking_alert_triggered"),
            "pre_layout": tia_raw.get("pre_layout"),
            "post_layout": tia_raw.get("post_layout"),
            "compensated": tia_raw.get("compensated"),
            "mitigation_recommendations": tia_raw.get("mitigation_recommendations"),
            "node_c_par_pf": {k: v.get("c_par_total_pf") for k, v in tia_nodes.items() if isinstance(v, dict)},
        }
    return {
        "topology_mode": rep.get("topology_mode", topo),
        "stackup_name": stackup,
        "standard_afe_post_layout": std_slim,
        "tia_post_layout": tia_slim,
        "artifacts": artifacts,
    }


def _tool_diagnose_bench_measurements(args: dict[str, Any]) -> dict[str, Any]:
    from engine.bench_debugger import DEFAULT_PARAMS_PATH, diagnose_bench_measurements

    meas = args.get("measurements")
    if not isinstance(meas, dict) or not isinstance(meas.get("probes"), dict) or not meas["probes"]:
        raise InvalidParamsError("Parameter 'measurements' must be an object containing non-empty 'probes' (TP_VBIAS/TP_S1/TP_VOUT).")

    params_obj = args.get("params")
    params_p = Path(str(args["params_path"])).expanduser().resolve() if args.get("params_path") else DEFAULT_PARAMS_PATH
    if params_obj is None and not params_p.exists():
        raise InvalidParamsError(f"params_path not found: {params_p}")

    top_k = _opt_int(args, "top_k", 3)
    if top_k < 1 or top_k > 9:
        raise InvalidParamsError("Parameter 'top_k' must be in [1, 9].")

    out_dir = _resolve_work_dir(args.get("output_dir"), "bench_debug")
    diag = diagnose_bench_measurements(
        meas,
        params=params_obj if isinstance(params_obj, dict) else None,
        params_path=params_p,
        top_k=top_k,
        work_dir=out_dir / "work",
    )
    out_json = out_dir / "bench_diagnosis_report.json"
    out_json.write_text(json.dumps(diag, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return {
        "stimulus": diag.get("stimulus"),
        "observed_symptoms": diag.get("observed_symptoms"),
        "hypotheses_evaluated": diag.get("hypotheses_evaluated"),
        "top_diagnosis": diag.get("top_diagnosis"),
        "ranked_candidates": [
            {
                "hypothesis_id": c.get("hypothesis_id"),
                "title_cn": c.get("title_cn"),
                "confidence_pct": c.get("confidence_pct"),
                "residual_score": c.get("residual_score"),
                "rework_action": c.get("rework_action"),
            }
            for c in (diag.get("ranked_candidates") or [])[:top_k]
        ],
        "report_json": _rel_or_name(out_json),
    }


def _tool_design_adc_kickback_filter(args: dict[str, Any]) -> dict[str, Any]:
    from dataclasses import asdict
    from engine.adc_driver_loop import ADC_PRESETS, ADCKickbackSpec, design_and_verify_adc_kickback

    preset = str(args.get("adc_preset") or "mcu_sar_12bit_1msps").strip().lower()
    if preset not in ADC_PRESETS:
        raise InvalidParamsError(f"Unknown adc_preset {preset!r}; expected one of {list(ADC_PRESETS.keys())}.")

    base = asdict(ADC_PRESETS[preset])
    if args.get("opamp"):
        base["opamp"] = str(args["opamp"]).strip()
    for fld, key in (
        ("v_target_v", "v_target_v"),
        ("vcc_v", "vcc_v"),
        ("c_sh_pf", "c_sh_pf"),
        ("r_sw_ohm", "r_sw_ohm"),
        ("t_acq_ns", "t_acq_ns"),
        ("vref_v", "vref_v"),
        ("target_error_lsb", "target_error_lsb"),
    ):
        if args.get(key) is not None:
            base[fld] = _opt_float(args, key, float(base[fld]))
    if args.get("adc_bits") is not None:
        base["adc_bits"] = _opt_int(args, "adc_bits", int(base["adc_bits"]))

    spec = ADCKickbackSpec(**base)
    out_dir = _resolve_work_dir(args.get("output_dir"), "adc_kickback")
    rep = design_and_verify_adc_kickback(
        spec,
        work_dir=out_dir / "work",
        out_json=out_dir / "adc_kickback_report.json",
        out_png=out_dir / "adc_kickback_settling.png",
    )
    prov = rep.get("model_provenance") or {}
    return {
        "status": rep["status"],
        "lsb_uv": rep["lsb_uv"],
        "direct_drive_baseline": rep["direct_drive_baseline"],
        "rc_buffered_solution": rep["rc_buffered_solution"],
        "stability_summary": rep["stability_summary"],
        "model_provenance": {
            "part_name": prov.get("part_name"),
            "model_source": prov.get("model_source"),
            "confidence_tier": prov.get("confidence_tier"),
            "open_loop_ro_ohm": prov.get("open_loop_ro_ohm"),
            "bench_verification_required": prov.get("bench_verification_required"),
        },
        "improvement": rep["improvement"],
        "confidence_envelope": _s4_env("simulation", opamp=str(prov.get("part_name") or spec.opamp)),
        "iterations_evaluated": len(rep.get("iterations") or []),
        "artifacts": {
            "report_json": _rel_or_name(out_dir / "adc_kickback_report.json"),
            "settling_png": _rel_or_name(out_dir / "adc_kickback_settling.png"),
        },
    }


def _tool_diagnose_oscilloscope_csv(args: dict[str, Any]) -> dict[str, Any]:
    from engine.bench_debugger import DEFAULT_PARAMS_PATH, diagnose_from_oscilloscope_csv

    csv_raw = args.get("csv_path")
    probe_csvs_raw = args.get("probe_csvs")
    if not csv_raw and not (isinstance(probe_csvs_raw, dict) and probe_csvs_raw):
        raise InvalidParamsError("Provide either 'csv_path' (single multi-channel CSV) or non-empty 'probe_csvs' object.")

    csv_p = Path(str(csv_raw)).expanduser().resolve() if csv_raw else None
    if csv_p is not None and not csv_p.exists():
        raise InvalidParamsError(f"csv_path not found: {csv_p}")

    probe_csvs: dict[str, Path] | None = None
    if isinstance(probe_csvs_raw, dict) and probe_csvs_raw:
        probe_csvs = {}
        for k, v in probe_csvs_raw.items():
            vp = Path(str(v)).expanduser().resolve()
            if not vp.exists():
                raise InvalidParamsError(f"probe_csvs[{k!r}] file not found: {vp}")
            probe_csvs[str(k)] = vp

    cmap = args.get("channel_map")
    if cmap is not None and not isinstance(cmap, dict):
        raise InvalidParamsError("Parameter 'channel_map' must be an object mapping CSV column names to probe names.")

    params_p = Path(str(args["params_path"])).expanduser().resolve() if args.get("params_path") else DEFAULT_PARAMS_PATH
    if not params_p.exists():
        raise InvalidParamsError(f"params_path not found: {params_p}")

    top_k = _opt_int(args, "top_k", 3)
    if top_k < 1 or top_k > 9:
        raise InvalidParamsError("Parameter 'top_k' must be in [1, 9].")

    out_dir = _resolve_work_dir(args.get("output_dir"), "bench_csv_debug")
    out_json = out_dir / "bench_csv_diagnosis_report.json"
    out_png = out_dir / "bench_csv_diagnosis_plot.png"

    res = diagnose_from_oscilloscope_csv(
        csv_path=csv_p,
        probe_csvs=probe_csvs,
        channel_map=cmap,
        vcc_v=_opt_float(args, "vcc_v", 5.0),
        vin_pp_v=_opt_float(args, "vin_pp_v", 0.084),
        freq_hz=_opt_float(args, "freq_hz", 100.0),
        params_path=params_p,
        top_k=top_k,
        work_dir=out_dir / "work",
        out_json=out_json,
        out_png=out_png,
    )
    wf_slim = {
        ch: {
            "dc_v": info.get("dc_v"),
            "vpp_v": info.get("vpp_v"),
            "vmax_v": info.get("vmax_v"),
            "vmin_v": info.get("vmin_v"),
            "fundamental_hz": info.get("fundamental_hz"),
            "thd_pct": info.get("thd_pct"),
            "clipping_top": info.get("clipping_top"),
            "clipping_bottom": info.get("clipping_bottom"),
            "high_freq_oscillation": info.get("high_freq_oscillation"),
        }
        for ch, info in (res.get("waveform_analysis") or {}).items()
        if isinstance(info, dict)
    }
    diag_sub = res.get("diagnosis") or {}
    top_diag = res.get("top_diagnosis") or diag_sub.get("top_diagnosis")
    ranked_raw = res.get("ranked_candidates") or diag_sub.get("ranked_candidates") or []
    return {
        "source_csv_files": res.get("source_csv_files"),
        "waveform_analysis": wf_slim,
        "top_diagnosis": top_diag,
        "ranked_candidates": [
            {
                "hypothesis_id": c.get("hypothesis_id"),
                "title_cn": c.get("title_cn"),
                "confidence_pct": c.get("confidence_pct"),
                "residual_score": c.get("residual_score"),
                "rework_action": c.get("rework_action"),
            }
            for c in ranked_raw[:top_k]
        ],
        "artifacts": {
            "report_json": _rel_or_name(out_json),
            "diagnosis_plot_png": _rel_or_name(out_png),
        },
    }


def _tool_analyze_precision_error_budget(args: dict[str, Any]) -> dict[str, Any]:
    from engine.error_budget_analyzer import DEFAULT_PARAMS_PATH, analyze_precision_error_budget

    params_p = Path(str(args["params_path"])).expanduser().resolve() if args.get("params_path") else DEFAULT_PARAMS_PATH
    if not params_p.exists():
        raise InvalidParamsError(f"params_path not found: {params_p}")

    cmp_ops = args.get("compare_opamps")
    if cmp_ops is not None and not isinstance(cmp_ops, list):
        raise InvalidParamsError("Parameter 'compare_opamps' must be an array of whitelisted op-amp names.")

    out_dir = _resolve_work_dir(args.get("output_dir"), "precision_budget")
    out_json = out_dir / "precision_error_budget_report.json"
    out_png = out_dir / "precision_error_budget_chart.png"

    rep = analyze_precision_error_budget(
        params_path=params_p,
        opamp_override=str(args["opamp"]).strip() if args.get("opamp") else None,
        r_scale_factor=_opt_float(args, "r_scale_factor", 1.0),
        temp_min_c=_opt_float(args, "temp_min_c", -20.0),
        temp_max_c=_opt_float(args, "temp_max_c", 85.0),
        compare_opamps=[str(x).strip() for x in cmp_ops] if cmp_ops else None,
        out_json=out_json,
        out_png=out_png,
    )
    tdb = rep.get("thermal_drift_budget") or {}
    tdb_slim = {
        "temp_range_c": tdb.get("temp_range_c"),
        "temp_ref_c": tdb.get("temp_ref_c"),
        "gain_vv": tdb.get("gain_vv"),
        "vin_full_scale_mv": tdb.get("vin_full_scale_mv"),
        "best_dc_precision_opamp": tdb.get("best_dc_precision_opamp"),
        "comparisons": [
            {
                "opamp": c.get("opamp"),
                "vos_25c_uv": c.get("vos_25c_uv"),
                "vos_drift_uv_per_c": c.get("vos_drift_uv_per_c"),
                "worst_temp_c": c.get("worst_temp_c"),
                "worst_case_rti_error_uv": c.get("worst_case_rti_error_uv"),
                "worst_case_fs_error_pct": c.get("worst_case_fs_error_pct"),
                "enob_loss_vs_16bit": c.get("enob_loss_vs_16bit"),
            }
            for c in (tdb.get("comparisons") or [])
        ],
    }
    return {
        "opamp": rep.get("opamp"),
        "r_scale_factor": rep.get("r_scale_factor"),
        "noise_budget": rep.get("noise_budget"),
        "thermal_drift_budget": tdb_slim,
        "confidence_envelope": _s4_env(
            "closed_form_calc",
            opamp=str(rep.get("opamp") or "MCP6002"),
            extra_note="0.02% RSS vs ngspice .noise is white-noise code self-consistency (no 1/f flicker modeled); bench verification required.",
        ),
        "artifacts": {
            "report_json": _rel_or_name(out_json),
            "chart_png": _rel_or_name(out_png),
        },
    }


# ============================================================================
# Tool Registry (14 Cohesive MCP Tools)
# ============================================================================

TOOLS_REGISTRY: list[dict[str, Any]] = [
    {
        "name": "query_engineering_memory",
        "description": "Query AFE-Pilot's long-term engineering pitfall memory (`memory/lessons_learned.json`) before designing to avoid known failure modes (e.g., LM358 single-supply rail clipping, X7R filter capacitors, illegal TP designators).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "vcc_v": {"type": "number", "description": "Single-supply rail voltage in Volts (default 5.0)."},
                "target_gain_vv": {"type": "number", "description": "Target voltage gain V/V (default 50.0)."},
                "vin_pp_v": {"type": "number", "description": "Input peak-to-peak amplitude in Volts (default 0.084)."},
                "target_fc_hz": {"type": "number", "description": "Target -3dB cutoff frequency in Hz (default 1000.0)."},
                "opamp": {"type": "string", "description": "Candidate op-amp key or 'auto' (default 'auto')."},
                "list_all": {"type": "boolean", "description": "Return all lessons stored without filtering."},
                "memory_path": {"type": "string", "description": "Optional isolated memory JSON path."},
            },
            "additionalProperties": False,
        },
        "handler": _tool_query_engineering_memory,
    },
    {
        "name": "parse_afe_spec",
        "description": "Parse a natural-language analog front-end requirement (bridge sensor, photodiode TIA, biopotential 50Hz notch, general AFE) into structured specs, missing electrical boundaries, clarifying questions, and engineering defaults.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "requirement_text": {"type": "string", "description": "Natural-language AFE hardware requirement."},
                "overrides": {
                    "type": "object",
                    "description": "Optional explicit parameter overrides.",
                    "properties": {
                        "vcc_v": {"type": "number", "description": "Supply rail voltage in Volts."},
                        "target_gain_vv": {"type": "number", "description": "Target passband gain V/V."},
                        "target_fc_hz": {"type": "number", "description": "Target -3dB cutoff frequency in Hz."},
                        "vin_pp_v": {"type": "number", "description": "Input peak-to-peak amplitude in Volts."},
                    },
                    "additionalProperties": True,
                },
            },
            "required": ["requirement_text"],
            "additionalProperties": False,
        },
        "handler": _tool_parse_afe_spec,
    },
    {
        "name": "explore_pareto_candidates",
        "description": "Run 3-branch parallel Pareto cost-vs-SNR-vs-yield exploration with real ngspice-47 & Monte Carlo evaluation, automatically filtering supply-rail violations (e.g., excluding NE5532 on 5V/3.3V).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "vcc_v": {"type": "number", "description": "Single-supply voltage V (default 5.0)."},
                "target_gain_vv": {"type": "number", "description": "Target passband gain V/V (default 50.0)."},
                "target_fc_hz": {"type": "number", "description": "Target cutoff frequency Hz (default 1000.0)."},
                "vin_pp_v": {"type": "number", "description": "Input peak-to-peak amplitude V (default 0.06)."},
                "target_vbias_v": {"type": "number", "description": "Virtual ground bias voltage V (default Vcc/2)."},
                "mc_trials": {"type": "integer", "description": "Monte Carlo trials per branch, 5-200 (default 30)."},
                "include_domestic_alt": {"type": "boolean", "description": "Include 4th domestic RRIO op-amp branch (TP5552/GS8552) with JLCPCB SMT setup-fee modeling (default false)."},
                "batch_qty": {"type": "integer", "description": "SMT production batch quantity for extended-part setup fee amortization, e.g. 5 or 100 (default 100)."},
                "output_dir": {"type": "string", "description": "Optional isolated output directory."},
            },
            "additionalProperties": False,
        },
        "handler": _tool_explore_pareto_candidates,
    },
    {
        "name": "simulate_and_heal_afe",
        "description": "Synthesize E24/0805 parameters and run real ngspice-47 closed-loop simulation & self-healing for standard AFE or specialized topologies (`ina_afe`, `tia_afe`, `notch_50hz`).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "topology": {
                    "type": "string",
                    "enum": ["standard_afe", "ina_afe", "tia_afe", "notch_50hz", "current_sense_afe"],
                    "description": "Target AFE topology (default 'standard_afe').",
                },
                "spec": {
                    "type": "object",
                    "description": "Topology-specific electrical spec parameters.",
                    "properties": {
                        "vcc_v": {"type": "number", "description": "Supply rail voltage in Volts."},
                        "vin_pp_v": {"type": "number", "description": "Input peak-to-peak voltage in Volts."},
                        "target_gain_vv": {"type": "number", "description": "Target gain in V/V."},
                        "target_fc_hz": {"type": "number", "description": "Target -3dB cutoff frequency in Hz."},
                        "opamp": {"type": "string", "description": "Candidate op-amp part key or 'auto'."},
                    },
                    "additionalProperties": True,
                },
                "max_iters": {"type": "integer", "description": "Max self-heal iterations for standard_afe (default 5)."},
                "production_opt": {"type": "boolean", "description": "Enable Monte Carlo selective 1% optimization."},
                "mc_runs": {"type": "integer", "description": "Monte Carlo trial count when production_opt=true."},
                "use_memory": {"type": "boolean", "description": "Pre-query memory_store before iteration 1."},
                "memory_path": {"type": "string", "description": "Optional isolated memory JSON path."},
                "output_dir": {"type": "string", "description": "Optional isolated output directory."},
            },
            "additionalProperties": False,
        },
        "handler": _tool_simulate_and_heal_afe,
    },
    {
        "name": "run_red_team_audit",
        "description": "Execute AFE-Pilot's red-team hardware critic to catch defects missed by native ERC/DRC: X7R filter caps, op-amp supply violations, non-R2R large-swing clipping risks, missing 1% precision parts, missing calibration, and bad/missing TP_* test points.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "params": {
                    "type": "object",
                    "description": "Circuit parameters object (circuit_params.json schema).",
                    "properties": {
                        "topology": {"type": "string", "description": "AFE topology identifier."},
                        "spec": {
                            "type": "object",
                            "description": "Target electrical specification dict.",
                            "properties": {
                                "vcc_v": {"type": "number", "description": "Supply rail voltage in Volts."},
                                "target_gain_vv": {"type": "number", "description": "Target passband gain V/V."},
                            },
                            "additionalProperties": True,
                        },
                        "opamp": {
                            "type": "object",
                            "description": "Selected op-amp catalog entry.",
                            "properties": {
                                "part_name": {"type": "string", "description": "Whitelisted op-amp name."},
                            },
                            "additionalProperties": True,
                        },
                    },
                    "additionalProperties": True,
                },
                "params_path": {"type": "string", "description": "Path to circuit_params.json if 'params' omitted."},
                "sim_report": {
                    "type": "object",
                    "description": "Optional ngspice sim_report object.",
                    "properties": {
                        "status": {"type": "string", "description": "Simulation verdict ('PASS' or 'FAIL')."},
                    },
                    "additionalProperties": True,
                },
                "cal_report": {
                    "type": "object",
                    "description": "Optional calibration_report object.",
                    "properties": {
                        "status": {"type": "string", "description": "Calibration verification status ('PASS' or 'FAIL')."},
                    },
                    "additionalProperties": True,
                },
                "sch_layout": {
                    "type": "object",
                    "description": "Optional schematic layout metadata.",
                    "properties": {
                        "placements": {
                            "type": "array",
                            "description": "List of schematic component placement descriptors.",
                            "items": {
                                "type": "object",
                                "description": "Single schematic component placement.",
                                "properties": {
                                    "designator": {"type": "string", "description": "Component reference designator."},
                                },
                                "additionalProperties": True,
                            },
                        },
                    },
                    "additionalProperties": True,
                },
                "pcb_layout_meta": {
                    "type": "object",
                    "description": "Optional PCB layout metadata.",
                    "properties": {
                        "components": {
                            "type": "array",
                            "description": "List of PCB component coordinates and footprints.",
                            "items": {
                                "type": "object",
                                "description": "Single PCB component metadata entry.",
                                "properties": {
                                    "designator": {"type": "string", "description": "Component reference designator."},
                                },
                                "additionalProperties": True,
                            },
                        },
                    },
                    "additionalProperties": True,
                },
                "passive_tolerances_pct": {
                    "type": "object",
                    "description": "Optional map of refdes -> tolerance %.",
                    "properties": {
                        "R_f": {"type": "number", "description": "Feedback resistor tolerance in percent."},
                        "R_g": {"type": "number", "description": "Gain resistor tolerance in percent."},
                        "R_sk1": {"type": "number", "description": "Sallen-Key R1 tolerance in percent."},
                        "R_sk2": {"type": "number", "description": "Sallen-Key R2 tolerance in percent."},
                    },
                    "additionalProperties": True,
                },
                "require_high_precision": {"type": "boolean", "description": "Enforce 1% critical passives & calibration."},
                "require_test_points": {"type": "boolean", "description": "Enforce TP_GND/TP_VBIAS/TP_S1/TP_VOUT."},
                "record_to_memory": {"type": "boolean", "description": "Persist captured lessons to memory_path (default false)."},
                "memory_path": {"type": "string", "description": "Optional isolated memory JSON path."},
                "out_report_path": {"type": "string", "description": "Optional JSON output path."},
            },
            "additionalProperties": False,
        },
        "handler": _tool_run_red_team_audit,
    },
    {
        "name": "audit_and_refactor_eprj3",
        "description": "Perform read-only SHA-256 isolated reverse audit (SPICE + Red-Team + Visual + lceda-pro format validate) and memory-guided incremental auto-refactor on a legacy `.eprj3` project.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_eprj3": {"type": "string", "description": "Path to existing `.eprj3` file (never mutated)."},
                "use_demo_sample": {"type": "boolean", "description": "Auto-generate an isolated multi-defect `.eprj3` sample."},
                "demo_opamp": {"type": "string", "description": "Op-amp injected in demo sample (default 'LM358')."},
                "vcc_v": {"type": "number", "description": "Operating rail voltage in Volts (default 5.0)."},
                "mode": {"type": "string", "enum": ["offline", "cli"], "description": "Refactor mode (default 'offline')."},
                "operating_spec": {
                    "type": "object",
                    "description": "Optional operating condition override.",
                    "properties": {
                        "vcc_v": {"type": "number", "description": "Operating supply voltage in Volts."},
                        "vin_pp_v": {"type": "number", "description": "Input peak-to-peak amplitude in Volts."},
                        "target_gain_vv": {"type": "number", "description": "Target gain V/V."},
                        "target_fc_hz": {"type": "number", "description": "Target cutoff frequency in Hz."},
                    },
                    "additionalProperties": True,
                },
                "mc_trials": {"type": "integer", "description": "Monte Carlo trials per audit pass (default 30)."},
                "max_iters": {"type": "integer", "description": "Max incremental refactor iterations (default 3)."},
                "validate_format": {"type": "boolean", "description": "Run `lceda-pro format validate --lenient true` (default true)."},
                "output_dir": {"type": "string", "description": "Optional isolated output directory."},
                "memory_path": {"type": "string", "description": "Optional isolated memory JSON path."},
            },
            "additionalProperties": False,
        },
        "handler": _tool_audit_and_refactor_eprj3,
    },
    {
        "name": "generate_firmware_calibration",
        "description": "Generate ADS1115 joint hardware-software calibration drivers (C99 `.h`/`.c` + Python) achieving <0.05% error and an automated bench power-up debug manual with TP_* targets.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "params_path": {"type": "string", "description": "Path to verified circuit_params.json."},
                "sim_report_path": {"type": "string", "description": "Path to verified sim_report.json."},
                "output_dir": {"type": "string", "description": "Optional isolated output directory."},
                "generate_debug_manual": {"type": "boolean", "description": "Also generate debug_manual.md (default true)."},
            },
            "additionalProperties": False,
        },
        "handler": _tool_generate_firmware_calibration,
    },
    {
        "name": "build_afe_in_jlceda",
        "description": "Plan and optionally execute JLCEDA Pro CLI schematic/PCB generation, ERC/netlist/DRC verification, and manufacturing export. Defaults to safe `dry_run=true` offline layout/TP validation to avoid accidental long desktop sessions.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "params_path": {"type": "string", "description": "Path to verified circuit_params.json."},
                "params": {
                    "type": "object",
                    "description": "Optional topology design dict override (used in dry_run).",
                    "properties": {
                        "topology": {"type": "string", "description": "Target topology name."},
                        "vcc_v": {"type": "number", "description": "Supply rail voltage in Volts."},
                    },
                    "additionalProperties": True,
                },
                "topology": {"type": "string", "enum": ["standard_afe", "ina_afe", "tia_afe", "notch_50hz", "current_sense_afe"], "description": "Target AFE board topology (default 'standard_afe')."},
                "enable_test_points": {"type": "boolean", "description": "Include TP_GND/TP_VBIAS/TP_S1/TP_VOUT (default true)."},
                "with_pcb": {"type": "boolean", "description": "Include 50x40mm PCB layout & DRC/Gerber delivery (default true)."},
                "dry_run": {"type": "boolean", "description": "If true (default), validate geometry/topology offline without launching JLCEDA desktop."},
                "case_name": {"type": "string", "description": "Case folder name when dry_run=false."},
                "output_dir": {"type": "string", "description": "Optional output directory when dry_run=false."},
            },
            "additionalProperties": False,
        },
        "handler": _tool_build_afe_in_jlceda,
    },
    {
        "name": "onboard_custom_part",
        "description": "Safely onboard an external op-amp, INA, or current-sense amplifier outside the built-in whitelist via a 4-gate pipeline: static spec/pin_map check, offline or live lceda-pro CLI metadata check, physical ngspice-47 .subckt synthesis, and real .op/.ac/.noise/rail-clamp smoke verification. Registers into an isolated custom registry only if all 4 gates PASS.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "spec": {
                    "type": "object",
                    "description": "Part specification object (part_name, lcsc_part_id, category, vcc_min_v, vcc_max_v, voh_drop_v, vol_offset_v, gbw_hz, slew_rate_v_per_us, noise_nv_rt_hz, footprint_name, pin_map).",
                    "properties": {
                        "part_name": {"type": "string", "description": "Canonical part name (e.g. OPA2188)."},
                        "lcsc_part_id": {"type": "string", "description": "LCSC catalog ID (e.g. C123456)."},
                        "category": {"type": "string", "description": "Part category (opamps, instrumentation_amps, current_sense_amps)."},
                        "vcc_min_v": {"type": "number", "description": "Minimum operating supply voltage in Volts."},
                        "vcc_max_v": {"type": "number", "description": "Maximum operating supply voltage in Volts."},
                        "gbw_hz": {"type": "number", "description": "Gain-bandwidth product in Hz."},
                        "footprint_name": {"type": "string", "description": "PCB package/footprint name."},
                    },
                    "additionalProperties": True,
                },
                "mode": {"type": "string", "enum": ["offline", "cli"], "description": "Metadata verification mode (default 'offline')."},
                "run_spice_smoke": {"type": "boolean", "description": "Run real ngspice-47 4-item physical smoke gate (default true)."},
                "custom_registry_path": {"type": "string", "description": "Optional isolated custom registry JSON output path."},
                "custom_models_lib_path": {"type": "string", "description": "Optional isolated custom SPICE .lib output path."},
                "output_dir": {"type": "string", "description": "Optional isolated workspace/output directory."},
            },
            "required": ["spec"],
            "additionalProperties": False,
        },
        "handler": _tool_onboard_custom_part,
    },
    {
        "name": "back_annotate_pcb_parasitics",
        "description": "Extract high-Z PCB trace & pad parasitic capacitances from `pcb_layout_meta.json`, back-annotate them into real `ngspice-47` post-layout simulations (`standard_afe` and/or `tia_afe`), detect peaking or cutoff drift, and automatically compute & verify C_f compensation and layout trace-length limits.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "topology": {"type": "string", "enum": ["both", "standard_afe", "tia_afe"], "description": "Target topology to verify (default 'both')."},
                "pcb_meta_path": {"type": "string", "description": "Path to pcb_layout_meta.json."},
                "params_path": {"type": "string", "description": "Path to circuit_params.json."},
                "stackup": {"type": "string", "enum": ["jlcpcb_2layer_1p6mm", "jlcpcb_4layer_7628"], "description": "PCB stackup preset (default 'jlcpcb_2layer_1p6mm')."},
                "auto_compensate": {"type": "boolean", "description": "Auto-recalculate C_f and re-verify in ngspice-47 when peaking exceeds limit (default true)."},
                "output_dir": {"type": "string", "description": "Optional isolated output directory."},
            },
            "additionalProperties": False,
        },
        "handler": _tool_back_annotate_pcb_parasitics,
    },
    {
        "name": "diagnose_bench_measurements",
        "description": "Bench-to-SPICE physical fault inversion engine: takes real multimeter/oscilloscope probe readings on TP_VBIAS, TP_S1, and TP_VOUT, simulates 9 physical hypotheses (1 healthy + 8 real hardware faults) in ngspice-47 under exact bench stimulus, and returns Top-K ranked root causes with confidence scores, next probe checks, and SMD rework actions.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "measurements": {
                    "type": "object",
                    "description": "Bench measurements object containing 'stimulus' (vcc_v, vin_pp_v, freq_hz), 'probes' (TP_VBIAS/TP_S1/TP_VOUT dict), and optional 'symptoms' list.",
                    "properties": {
                        "stimulus": {
                            "type": "object",
                            "description": "Bench input stimulus parameters.",
                            "properties": {
                                "vcc_v": {"type": "number", "description": "Supply voltage in Volts."},
                                "vin_pp_v": {"type": "number", "description": "Input sine Vpp in Volts."},
                                "freq_hz": {"type": "number", "description": "Input sine frequency in Hz."},
                            },
                            "additionalProperties": True,
                        },
                        "probes": {
                            "type": "object",
                            "description": "Measured probe readings keyed by TP_VBIAS, TP_S1, TP_VOUT.",
                            "properties": {
                                "TP_VBIAS": {
                                    "type": "object",
                                    "description": "TP_VBIAS probe reading.",
                                    "properties": {"dc_v": {"type": "number", "description": "Measured DC voltage in Volts."}},
                                    "additionalProperties": True,
                                },
                                "TP_S1": {
                                    "type": "object",
                                    "description": "TP_S1 probe reading.",
                                    "properties": {"vpp_v": {"type": "number", "description": "Measured peak-to-peak voltage in Volts."}},
                                    "additionalProperties": True,
                                },
                                "TP_VOUT": {
                                    "type": "object",
                                    "description": "TP_VOUT probe reading.",
                                    "properties": {"vpp_v": {"type": "number", "description": "Measured peak-to-peak voltage in Volts."}},
                                    "additionalProperties": True,
                                },
                            },
                            "additionalProperties": True,
                        },
                        "symptoms": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Optional observed symptom tags (e.g. flat_top_clipping).",
                        },
                    },
                    "additionalProperties": True,
                },
                "params": {
                    "type": "object",
                    "description": "Optional circuit_params object override.",
                    "properties": {
                        "topology": {"type": "string", "description": "AFE topology identifier."},
                    },
                    "additionalProperties": True,
                },
                "params_path": {"type": "string", "description": "Path to circuit_params.json if 'params' omitted."},
                "top_k": {"type": "integer", "description": "Number of ranked root causes to return, 1-9 (default 3)."},
                "output_dir": {"type": "string", "description": "Optional isolated output directory."},
            },
            "required": ["measurements"],
            "additionalProperties": False,
        },
        "handler": _tool_diagnose_bench_measurements,
    },
    {
        "name": "design_adc_kickback_filter",
        "description": "Synthesize and verify an E24/C0G RC charge-bucket filter (R_kick + C_kick) between an AFE op-amp output and a SAR or Delta-Sigma ADC input (including ADS1115 C37593) using real ngspice-47 switched-capacitor transient simulation until settling error converges to < 0.5 LSB.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "adc_preset": {"type": "string", "enum": ["mcu_sar_12bit_1msps", "ads1115_16bit_860sps"], "description": "ADC sampling input preset (default 'mcu_sar_12bit_1msps')."},
                "opamp": {"type": "string", "description": "Whitelisted driving op-amp name (default 'MCP6002')."},
                "v_target_v": {"type": "number", "description": "Target steady-state ADC input voltage in Volts."},
                "vcc_v": {"type": "number", "description": "Op-amp supply rail voltage in Volts."},
                "c_sh_pf": {"type": "number", "description": "ADC internal sample-and-hold capacitance in pF."},
                "r_sw_ohm": {"type": "number", "description": "ADC internal sampling switch resistance in Ohms."},
                "t_acq_ns": {"type": "number", "description": "ADC acquisition window duration in ns."},
                "adc_bits": {"type": "integer", "description": "ADC resolution in bits (e.g. 12 or 16)."},
                "vref_v": {"type": "number", "description": "ADC full-scale reference voltage in Volts."},
                "target_error_lsb": {"type": "number", "description": "Maximum allowed settling error in LSBs (default 0.5)."},
                "output_dir": {"type": "string", "description": "Optional isolated output directory."},
            },
            "additionalProperties": False,
        },
        "handler": _tool_design_adc_kickback_filter,
    },
    {
        "name": "diagnose_oscilloscope_csv",
        "description": "Parse raw laboratory oscilloscope CSV waveforms (Rigol, Tektronix, Keysight, or generic multi-column CSV), extract DC/Vpp/fundamental frequency/Hann-window FFT THD%/clipping/HF-oscillation flags, invert against 9 real ngspice-47 physical fault hypotheses, and render a dual-panel time+FFT diagnostic plot.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "csv_path": {"type": "string", "description": "Path to a single multi-channel oscilloscope CSV file."},
                "probe_csvs": {
                    "type": "object",
                    "description": "Optional dict mapping probe names (TP_VBIAS/TP_S1/TP_VOUT) to individual CSV paths.",
                    "properties": {
                        "TP_VBIAS": {"type": "string", "description": "CSV path for TP_VBIAS channel."},
                        "TP_S1": {"type": "string", "description": "CSV path for TP_S1 channel."},
                        "TP_VOUT": {"type": "string", "description": "CSV path for TP_VOUT channel."},
                    },
                    "additionalProperties": True,
                },
                "channel_map": {
                    "type": "object",
                    "description": "Optional dict mapping CSV column headers (e.g. CH1/CH2/CH3) to probe names (TP_VBIAS/TP_S1/TP_VOUT).",
                    "properties": {
                        "CH1": {"type": "string", "description": "Target probe name for CH1."},
                        "CH2": {"type": "string", "description": "Target probe name for CH2."},
                        "CH3": {"type": "string", "description": "Target probe name for CH3."},
                    },
                    "additionalProperties": True,
                },
                "vcc_v": {"type": "number", "description": "Supply rail voltage in Volts (default 5.0)."},
                "vin_pp_v": {"type": "number", "description": "Input sine peak-to-peak stimulus in Volts (default 0.084)."},
                "freq_hz": {"type": "number", "description": "Input stimulus frequency in Hz (default 100.0)."},
                "params_path": {"type": "string", "description": "Optional path to circuit_params.json."},
                "top_k": {"type": "integer", "description": "Number of ranked root causes to return, 1-9 (default 3)."},
                "output_dir": {"type": "string", "description": "Optional isolated output directory for JSON report and diagnostic plot."},
            },
            "additionalProperties": False,
        },
        "handler": _tool_diagnose_oscilloscope_csv,
    },
    {
        "name": "analyze_precision_error_budget",
        "description": "Compute stage-by-stage AFE noise budget (e_n, i_n, gain resistors, filter resistors) cross-checked against real ngspice-47 .noise simulation, plus full-temperature (-20C to +85C) DC offset & thermal drift comparison across general and zero-drift op-amps (MCP6002, OPA2333, GS8552, TP5552, OPA2376).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "params_path": {"type": "string", "description": "Optional path to circuit_params.json."},
                "opamp": {"type": "string", "description": "Optional op-amp override for the noise budget (e.g. MCP6002, OPA2376, TP5552)."},
                "r_scale_factor": {"type": "number", "description": "Optional impedance scaling multiplier on R/C networks (default 1.0)."},
                "temp_min_c": {"type": "number", "description": "Minimum ambient temperature in C (default -20.0)."},
                "temp_max_c": {"type": "number", "description": "Maximum ambient temperature in C (default 85.0)."},
                "compare_opamps": {"type": "array", "items": {"type": "string"}, "description": "Optional list of op-amps to compare in the full-temperature drift budget."},
                "output_dir": {"type": "string", "description": "Optional isolated output directory for report JSON and chart PNG."},
            },
            "additionalProperties": False,
        },
        "handler": _tool_analyze_precision_error_budget,
    },
]

_TOOL_HANDLERS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    t["name"]: t["handler"] for t in TOOLS_REGISTRY
}


def list_tool_descriptors() -> list[dict[str, Any]]:
    return [
        {
            "name": t["name"],
            "description": t["description"],
            "inputSchema": t["inputSchema"],
        }
        for t in TOOLS_REGISTRY
    ]


# ============================================================================
# JSON-RPC 2.0 Dispatcher & Dual-Frame stdio Transport
# ============================================================================


def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def handle_jsonrpc_message(msg: Any) -> dict[str, Any] | None:
    """Process one parsed JSON-RPC 2.0 request/notification; return response dict or None for notifications."""
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        return _jsonrpc_error(None, ERR_INVALID_REQUEST, "Invalid Request: expected JSON-RPC 2.0 object.")

    method = msg.get("method")
    req_id = msg.get("id")
    is_notification = "id" not in msg
    params = msg.get("params") if msg.get("params") is not None else {}

    if not isinstance(method, str) or not method:
        return _jsonrpc_error(req_id, ERR_INVALID_REQUEST, "Invalid Request: missing 'method' string.")

    # Notifications (no id) must not emit responses
    if method in ("notifications/initialized", "notifications/cancelled"):
        return None
    if is_notification and method.startswith("notifications/"):
        return None

    if method == "initialize":
        client_ver = params.get("protocolVersion") if isinstance(params, dict) else None
        proto_ver = str(client_ver) if isinstance(client_ver, str) and client_ver else SUPPORTED_PROTOCOL_VERSION
        return _jsonrpc_result(
            req_id,
            {
                "protocolVersion": proto_ver,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "instructions": (
                    "Follow SKILL.md & AGENTS.md: query_engineering_memory first, validate specs, "
                    "obey INA333 pin_map decoupling, NE5532 Vcc>=10V & .2/.3 sub-part names, "
                    "TP_SMD_5015 forced TP_* designators, and read-only SHA-256 .eprj3 isolation."
                ),
            },
        )

    if method == "ping":
        return _jsonrpc_result(req_id, {})

    if method == "tools/list":
        return _jsonrpc_result(req_id, {"tools": list_tool_descriptors()})

    if method == "tools/call":
        if not isinstance(params, dict):
            return _jsonrpc_error(req_id, ERR_INVALID_PARAMS, "tools/call requires a JSON object 'params'.")
        tool_name = params.get("name")
        tool_args = params.get("arguments")
        if tool_args is None:
            tool_args = {}
        if not isinstance(tool_name, str) or tool_name not in _TOOL_HANDLERS:
            return _jsonrpc_error(
                req_id,
                ERR_INVALID_PARAMS,
                f"Unknown tool: {tool_name!r}. Call tools/list to inspect available tools.",
            )
        if not isinstance(tool_args, dict):
            return _jsonrpc_error(req_id, ERR_INVALID_PARAMS, "Tool 'arguments' must be a JSON object.")

        handler = _TOOL_HANDLERS[tool_name]
        try:
            # Redirect engine print() output to stderr so stdout remains 100% pure JSON-RPC
            with contextlib.redirect_stdout(sys.stderr):
                payload = handler(tool_args)
            return _jsonrpc_result(
                req_id,
                {
                    "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, separators=(",", ":"))}],
                    "structuredContent": payload,
                    "isError": False,
                },
            )
        except InvalidParamsError as exc:
            return _jsonrpc_error(req_id, ERR_INVALID_PARAMS, str(exc))
        except Exception as exc:
            tb_tail = traceback.format_exc(limit=5)
            sys.stderr.write(f"[AFE-MCP ERROR] tool={tool_name}: {exc}\n{tb_tail}\n")
            sys.stderr.flush()
            return _jsonrpc_error(
                req_id,
                ERR_INTERNAL,
                f"Tool '{tool_name}' execution failed: {exc}",
                data={"exception_type": type(exc).__name__},
            )

    if is_notification:
        return None
    return _jsonrpc_error(req_id, ERR_METHOD_NOT_FOUND, f"Method not found: {method!r}")


def _read_stdio_message(stream: Any) -> tuple[bytes | None, str]:
    """Read one JSON-RPC message from binary stdin; auto-detect NDJSON vs Content-Length framing."""
    while True:
        raw_line = stream.readline()
        if not raw_line:
            return None, "ndjson"
        stripped = raw_line.strip()
        if not stripped:
            continue

        # Standard MCP NDJSON: line starts with JSON object/array
        if stripped.startswith(b"{") or stripped.startswith(b"["):
            return stripped, "ndjson"

        # LSP / Content-Length header framing
        if raw_line.lower().startswith(b"content-length:"):
            try:
                content_len = int(raw_line.split(b":", 1)[1].strip())
            except ValueError:
                return raw_line, "ndjson"
            # Consume remaining header lines until blank line
            while True:
                hdr = stream.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            body = stream.read(content_len)
            return body, "content-length"

        # Fallback: return raw line so parser produces clean -32700 Parse Error
        return stripped, "ndjson"


def _write_stdio_message(stream: Any, payload: dict[str, Any], framing: str) -> None:
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if framing == "content-length":
        header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
        stream.write(header + encoded)
    else:
        stream.write(encoded + b"\n")
    stream.flush()


def serve_stdio() -> int:
    """Run blocking MCP JSON-RPC 2.0 server loop over binary stdin/stdout."""
    in_buf = sys.stdin.buffer
    out_buf = sys.stdout.buffer

    while True:
        raw_bytes, framing = _read_stdio_message(in_buf)
        if raw_bytes is None:
            break
        try:
            msg = json.loads(raw_bytes.decode("utf-8"))
        except Exception as exc:
            _write_stdio_message(out_buf, _jsonrpc_error(None, ERR_PARSE, f"Parse error: {exc}"), framing)
            continue

        resp = handle_jsonrpc_message(msg)
        if resp is not None:
            _write_stdio_message(out_buf, resp, framing)
    return 0


def main() -> int:
    if "--list-tools" in sys.argv:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        print(json.dumps(list_tool_descriptors(), ensure_ascii=False, indent=2))
        return 0
    return serve_stdio()


if __name__ == "__main__":
    raise SystemExit(main())
