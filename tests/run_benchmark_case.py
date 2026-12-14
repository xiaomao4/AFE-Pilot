"""Multi-Vendor LLM Compatibility Benchmark Harness & COMPATIBILITY.md Sync Tool (v2.0 Phase 5A).

Supports two standardized benchmark suites:
  1. `v1_case_a` (default, backward-compatible): Fixed Case A (5V / 20x / 1kHz baseline AFE)
     end-to-end SPICE + JLCEDA Pro CLI Schematic/PCB/DRC/Gerber pipeline.
  2. `v2_showcase`: Deterministic offline v2.0 end-to-end showcase suite
     (3-branch Pareto explorer + ADS1115 joint calibration + Legacy `.eprj3` reverse audit
      & auto-refactor + Red-Team 100/100 + Visual 100/100 + `lceda-pro format validate`),
     using isolated scratch memory so repo `memory/lessons_learned.json` is never mutated.

Also provides `--sync-compatibility-md` (`render_compatibility_markdown`) which builds
`COMPATIBILITY.md` strictly from real `outputs/benchmarks/bench_*.json` evidence files,
automatically marking every untested vendor/model as `PENDING (待实测)`.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sys
import time
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from tests.run_regression import DEFAULT_CASES_PATH, load_test_cases, run_single_case

DEFAULT_BENCHMARKS_DIR = PROJECT_ROOT / "outputs" / "benchmarks"
DEFAULT_COMPATIBILITY_MD = PROJECT_ROOT / "COMPATIBILITY.md"
DEFAULT_EVAL_TASKS_V3_PATH = PROJECT_ROOT / "configs" / "eval_tasks_v3.json"
DEFAULT_EVAL_RUNS_ROOT = PROJECT_ROOT / "workspace" / "eval_runs"
BENCHMARK_CASE_ID = "case_a_baseline_5v_g20_fc1k"

TRACKED_VENDORS: list[tuple[str, str, str]] = [
    ("Google", "Gemini-Pro-Antigravity", "Google"),
    ("Anthropic", "Claude-Sonnet-4", "Anthropic"),
    ("OpenAI", "GPT-5 / o3", "OpenAI"),
    ("DeepSeek", "DeepSeek-R1 / V3", "DeepSeek"),
    ("Alibaba (Qwen)", "Qwen3-Coder / Qwen-Max", "Alibaba"),
]

# Phase 10A: 7-Vendor Zero-Quota Preflight Profiles (metadata only; NEVER sends paid API traffic)
BENCHMARK_VENDOR_PROFILES: dict[str, dict[str, Any]] = {
    "google": {
        "display_name": "Google Gemini",
        "default_model": "gemini-2.5-pro",
        "schema_target": "google_gemini",
        "api_env_var": "GEMINI_API_KEY",
        "context_window_tokens": 1_048_576,
    },
    "anthropic": {
        "display_name": "Anthropic Claude",
        "default_model": "claude-sonnet-4",
        "schema_target": "anthropic_claude",
        "api_env_var": "ANTHROPIC_API_KEY",
        "context_window_tokens": 200_000,
    },
    "openai": {
        "display_name": "OpenAI (GPT / o3)",
        "default_model": "gpt-5",
        "schema_target": "openai",
        "api_env_var": "OPENAI_API_KEY",
        "context_window_tokens": 128_000,
    },
    "deepseek": {
        "display_name": "DeepSeek (V3 / R1)",
        "default_model": "deepseek-chat",
        "schema_target": "deepseek",
        "api_env_var": "DEEPSEEK_API_KEY",
        "context_window_tokens": 64_000,
    },
    "qwen": {
        "display_name": "Alibaba Qwen",
        "default_model": "qwen3-coder-plus",
        "schema_target": "qwen",
        "api_env_var": "DASHSCOPE_API_KEY",
        "context_window_tokens": 131_072,
    },
    "kimi": {
        "display_name": "Moonshot Kimi",
        "default_model": "kimi-k2",
        "schema_target": "kimi",
        "api_env_var": "MOONSHOT_API_KEY",
        "context_window_tokens": 128_000,
    },
    "glm_doubao": {
        "display_name": "Zhipu GLM / ByteDance Doubao",
        "default_model": "glm-4-plus / doubao-1.5-pro",
        "schema_target": "glm_doubao",
        "api_env_var": "ZHIPU_API_KEY / ARK_API_KEY",
        "context_window_tokens": 128_000,
    },
}

COMPACT_SYSTEM_PROMPT = (
    "You are AFE-Pilot, an analog front-end engineering agent. "
    "Use only the 14 frozen MCP tools. Always call query_engineering_memory first, "
    "obey INA333 pin_map decoupling, exclude NE5532 on <=5V single supply, enforce C0G/NP0 filter caps, "
    "force TP_* designators on TP_SMD_5015, and keep source .eprj3 SHA-256 immutable."
)

STANDARD_USER_PROMPT_V2 = (
    "Run AFE-Pilot v2.0 verification on 5V / 50x / 1kHz AFE: "
    "(1) run 3-branch Pareto exploration filtering supply violations; "
    "(2) run read-only SHA-256 reverse audit + auto-refactor on the demo multi-defect .eprj3 "
    "until 0 defects, Red-Team 100/100, Visual 100/100, and ADS1115 calibration error < 0.05%; "
    "(3) report structured JSON gate results."
)


class CircuitBreakerTripped(RuntimeError):
    """Raised when a live multi-round agent run breaches safety limits (rounds, tokens, or timeout)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class CircuitBreakerGuard:
    """Hard safety fuse preventing runaway tool loops or token burn during live vendor benchmarks."""

    def __init__(
        self,
        *,
        max_tool_rounds: int = 6,
        call_timeout_s: float = 60.0,
        max_input_tokens: int = 32_000,
    ) -> None:
        if not (1 <= int(max_tool_rounds) <= 12):
            raise ValueError(f"max_tool_rounds must be in [1, 12], got {max_tool_rounds}")
        if call_timeout_s <= 0:
            raise ValueError(f"call_timeout_s must be > 0, got {call_timeout_s}")
        if max_input_tokens < 1024:
            raise ValueError(f"max_input_tokens must be >= 1024, got {max_input_tokens}")
        self.max_tool_rounds = int(max_tool_rounds)
        self.call_timeout_s = float(call_timeout_s)
        self.max_input_tokens = int(max_input_tokens)
        self.rounds_used = 0
        self.total_input_tokens = 0

    def check_round(self, *, round_input_tokens: int, elapsed_s: float = 0.0) -> None:
        self.rounds_used += 1
        self.total_input_tokens += int(round_input_tokens)
        if self.rounds_used > self.max_tool_rounds:
            raise CircuitBreakerTripped(
                "BUDGET_ABORT_MAX_ROUNDS",
                f"Tool round {self.rounds_used} exceeded hard limit max_tool_rounds={self.max_tool_rounds}.",
            )
        if elapsed_s > self.call_timeout_s:
            raise CircuitBreakerTripped(
                "BUDGET_ABORT_TIMEOUT",
                f"Single call elapsed {elapsed_s:.2f}s exceeded call_timeout_s={self.call_timeout_s:.2f}s.",
            )
        if round_input_tokens > self.max_input_tokens:
            raise CircuitBreakerTripped(
                "BUDGET_ABORT_INPUT_TOKENS",
                f"Single-request input tokens {round_input_tokens} exceeded max_input_tokens={self.max_input_tokens}.",
            )


def build_zero_quota_preflight(
    vendor: str = "all",
    *,
    model: str | None = None,
    suite: str = "v2_showcase",
    max_tool_rounds: int = 6,
    call_timeout_s: float = 60.0,
    max_input_tokens: int = 32_000,
) -> dict[str, Any]:
    """Zero-network, zero-quota prompt/schema/budget preflight for 1 or all 7 vendor ecosystems.

    Strictly read-only: NEVER performs HTTP calls and NEVER writes fake logs into `outputs/benchmarks/`.
    """
    from engine.mcp_schema_linter import (
        FROZEN_TOOL_COUNT,
        estimate_text_tokens,
        export_vendor_tool_schemas,
        lint_mcp_tool_schemas,
    )
    from engine.mcp_server import list_tool_descriptors

    # Validate hard safety parameters immediately via CircuitBreakerGuard
    guard = CircuitBreakerGuard(
        max_tool_rounds=max_tool_rounds,
        call_timeout_s=call_timeout_s,
        max_input_tokens=max_input_tokens,
    )

    tools = list_tool_descriptors()
    lint_rep = lint_mcp_tool_schemas(tools, enforce_frozen_count=FROZEN_TOOL_COUNT)
    sys_tok = estimate_text_tokens(COMPACT_SYSTEM_PROMPT)
    usr_tok = estimate_text_tokens(STANDARD_USER_PROMPT_V2)

    alias = {
        "gemini": "google",
        "claude": "anthropic",
        "alibaba": "qwen",
        "moonshot": "kimi",
        "zhipu": "glm_doubao",
        "glm": "glm_doubao",
        "doubao": "glm_doubao",
        "bytedance": "glm_doubao",
    }
    v_norm = alias.get(vendor.strip().lower(), vendor.strip().lower())
    if v_norm == "all":
        target_keys = list(BENCHMARK_VENDOR_PROFILES.keys())
    elif v_norm in BENCHMARK_VENDOR_PROFILES:
        target_keys = [v_norm]
    else:
        raise ValueError(f"Unknown vendor {vendor!r}; expected 'all' or one of {sorted(BENCHMARK_VENDOR_PROFILES)}")

    vendor_reports: list[dict[str, Any]] = []
    all_ok = lint_rep["status"] == "PASS"

    for vkey in target_keys:
        prof = BENCHMARK_VENDOR_PROFILES[vkey]
        adapted = export_vendor_tool_schemas(tools, prof["schema_target"])
        tools_json = json.dumps(adapted, ensure_ascii=False, separators=(",", ":"))
        tools_tok = estimate_text_tokens(tools_json)
        base_input_tok = (
            sys_tok["est_tokens_conservative"]
            + usr_tok["est_tokens_conservative"]
            + tools_tok["est_tokens_conservative"]
        )
        # Conservative multi-round upper bound assuming ~900 tokens of tool result per round
        worst_case_round_tok = base_input_tok + (guard.max_tool_rounds - 1) * 900
        within_budget = base_input_tok <= guard.max_input_tokens and worst_case_round_tok <= guard.max_input_tokens
        v_compat = bool((lint_rep["vendor_compatibility_matrix"].get(prof["schema_target"]) or {}).get("compatible"))
        v_pass = within_budget and v_compat and len(adapted) == FROZEN_TOOL_COUNT
        if not v_pass:
            all_ok = False
        vendor_reports.append(
            {
                "vendor_key": vkey,
                "display_name": prof["display_name"],
                "model": model if (model and len(target_keys) == 1) else prof["default_model"],
                "api_env_var": prof["api_env_var"],
                "wire_format": lint_rep["vendor_compatibility_matrix"][prof["schema_target"]]["wire_format"],
                "tool_count": len(adapted),
                "schema_compatible": v_compat,
                "base_input_tokens_est": base_input_tok,
                "worst_case_round_tokens_est": worst_case_round_tok,
                "max_input_tokens_limit": guard.max_input_tokens,
                "context_window_tokens": prof["context_window_tokens"],
                "within_budget": within_budget,
                "preflight_status": "PASS" if v_pass else "FAIL",
            }
        )

    return {
        "mode": "zero_quota_dry_run_preflight",
        "network_calls_made": 0,
        "benchmark_logs_written": 0,
        "suite": suite,
        "overall_status": "PASS" if all_ok else "FAIL",
        "safety_limits": {
            "max_tool_rounds": guard.max_tool_rounds,
            "call_timeout_s": guard.call_timeout_s,
            "max_input_tokens": guard.max_input_tokens,
        },
        "prompts": {
            "system_prompt": COMPACT_SYSTEM_PROMPT,
            "user_prompt": STANDARD_USER_PROMPT_V2,
            "system_tokens_est": sys_tok["est_tokens_conservative"],
            "user_tokens_est": usr_tok["est_tokens_conservative"],
        },
        "mcp_tools_summary": {
            "frozen_tool_count": len(tools),
            "schema_lint_status": lint_rep["status"],
            "schema_lint_errors": lint_rep["error_count"],
            "tool_names": [t["name"] for t in tools],
        },
        "vendors": vendor_reports,
    }


def _slug(text: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]+", "_", text.strip()).strip("_") or "unknown"


def _rel_posix(path: Path, root: Path = PROJECT_ROOT) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except Exception:
        return path.name


def run_v2_showcase_benchmark(
    *,
    vendor: str,
    model: str,
    output_dir: Path = DEFAULT_BENCHMARKS_DIR,
    notes: str = "",
    mc_trials: int = 30,
) -> dict[str, Any]:
    """Run the standardized v2.0 offline showcase benchmark in an isolated directory."""
    from engine.audit_refactor import create_sample_eprj3_project, run_audit_and_refactor
    from engine.calc_afe import AFESpec
    from engine.pareto_explorer import explore_pareto_branches

    ts_tag = datetime.now().strftime("%Y%m%d_%H%M%S")
    run_id = f"bench_{_slug(vendor).lower()}_{_slug(model).lower()}_v2_{ts_tag}"
    work_dir = output_dir / "runs" / run_id
    work_dir.mkdir(parents=True, exist_ok=True)

    t0 = time.perf_counter()

    # 1. Pareto 3-branch explorer (supply filter + real ngspice + MC)
    t_p0 = time.perf_counter()
    pareto_spec = AFESpec(
        vin_pp_v=0.06,
        f_sig_min_hz=10.0,
        f_sig_max_hz=500.0,
        target_gain_vv=50.0,
        target_fc_hz=1000.0,
        vcc_v=5.0,
        target_vbias_v=2.5,
        f_test_hz=100.0,
        opamp="auto",
        r_load_ohm=100000.0,
    )
    pareto_rep = explore_pareto_branches(
        pareto_spec,
        mc_trials=mc_trials,
        work_root=work_dir / "pareto_work",
        out_json=work_dir / "pareto_report.json",
        out_md=work_dir / "pareto_summary.md",
        out_png=work_dir / "pareto_frontier.png",
    )
    pareto_s = round(time.perf_counter() - t_p0, 2)

    # 2. Legacy multi-defect `.eprj3` Reverse Audit + Auto-Refactor + Joint Calibration
    t_a0 = time.perf_counter()
    src_eprj3 = create_sample_eprj3_project(
        work_dir / "sample_src",
        project_name="bench-v2-legacy-afe",
        opamp_key="LM358",
        vcc_v=5.0,
        filter_cap_dielectric="X7R",
        resistor_5pct=True,
        include_bad_u_question_tp=True,
        include_all_valid_tps=False,
    )
    audit_rep = run_audit_and_refactor(
        src_eprj3,
        work_root=work_dir / "audit_work",
        mode="offline",
        operating_spec={
            "vcc_v": 5.0,
            "vin_pp_v": 0.084,
            "target_gain_vv": 50.0,
            "target_fc_hz": 1000.0,
            "target_vbias_v": 2.5,
        },
        mc_trials=mc_trials,
        max_iters=3,
        memory_path=work_dir / "isolated_bench_lessons.json",
        out_report_json=work_dir / "audit_refactor_report.json",
        out_summary_md=work_dir / "audit_refactor_summary.md",
        out_plot_png=work_dir / "audit_before_after.png",
    )
    audit_s = round(time.perf_counter() - t_a0, 2)
    total_s = round(time.perf_counter() - t0, 2)

    rec = pareto_rep.get("recommendation") or {}
    after = audit_rep["after_audit"]
    cal_ver = (audit_rep.get("calibration_report") or {}).get("verification") or {}
    cal_err = float(cal_ver.get("calibrated_max_err_pct", 999.0))

    passed = bool(
        rec.get("recommended_opamp") == "MCP6002"
        and audit_rep.get("source_immutable_verified") is True
        and audit_rep.get("final_status") == "PASS"
        and after.get("defect_count") == 0
        and after.get("red_team", {}).get("score_100") == 100
        and after.get("visual_audit", {}).get("score_100") == 100
        and after.get("format_validate", {}).get("ok") is True
        and cal_err < 0.05
    )

    record = {
        "benchmark_version": "2.0.0",
        "suite": "v2_showcase",
        "run_id": run_id,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "vendor": vendor,
        "model": model,
        "notes": notes,
        "overall_status": "PASS" if passed else "FAIL",
        "metrics": {
            "iterations": int(audit_rep.get("iterations_used", 0)),
            "pareto_recommended_opamp": rec.get("recommended_opamp"),
            "pareto_recommended_bom_cny": rec.get("recommended_bom_cny"),
            "pareto_recommended_yield_pct": rec.get("recommended_yield_pct"),
            "audit_defects_before": int(audit_rep["before_audit"]["defect_count"]),
            "audit_defects_after": int(after["defect_count"]),
            "audit_final_status": audit_rep.get("final_status"),
            "audit_source_immutable": bool(audit_rep.get("source_immutable_verified")),
            "audit_red_team_score": int(after["red_team"]["score_100"]),
            "audit_visual_score": int(after["visual_audit"]["score_100"]),
            "audit_format_validate_ok": bool(after["format_validate"]["ok"]),
            "calibrated_max_err_pct": round(cal_err, 5),
            "pareto_duration_s": pareto_s,
            "audit_duration_s": audit_s,
            "total_duration_s": total_s,
        },
        "artifacts": {
            "pareto_report": _rel_posix(work_dir / "pareto_report.json"),
            "audit_report": _rel_posix(work_dir / "audit_refactor_report.json"),
            "audit_plot": _rel_posix(work_dir / "audit_before_after.png"),
        },
    }

    output_dir.mkdir(parents=True, exist_ok=True)
    log_path = output_dir / f"{run_id}.json"
    log_path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    record["benchmark_log_path"] = _rel_posix(log_path)
    return record


def run_benchmark(
    *,
    vendor: str,
    model: str,
    output_dir: Path = DEFAULT_BENCHMARKS_DIR,
    cases_path: Path = DEFAULT_CASES_PATH,
    skip_eda: bool = False,
    notes: str = "",
    suite: str = "v1_case_a",
) -> dict[str, Any]:
    if suite == "v2_showcase":
        return run_v2_showcase_benchmark(
            vendor=vendor,
            model=model,
            output_dir=output_dir,
            notes=notes,
        )

    cases = load_test_cases(cases_path)
    case_a = next((c for c in cases if c["case_id"] == BENCHMARK_CASE_ID), None)
    if case_a is None:
        raise KeyError(f"Benchmark case '{BENCHMARK_CASE_ID}' not found in {cases_path}")

    ts_tag = datetime.now().strftime("%Y%m%d_%H%M%S")
    run_id = f"bench_{_slug(vendor).lower()}_{_slug(model).lower()}_{ts_tag}"
    work_out_root = output_dir / "runs" / run_id

    result = run_single_case(
        case_a,
        output_root=work_out_root,
        skip_eda=skip_eda,
    )

    eda = result.get("eda") or {}
    sim = result["sim"]
    record = {
        "benchmark_version": "1.0.0",
        "suite": "v1_case_a",
        "run_id": run_id,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "vendor": vendor,
        "model": model,
        "notes": notes,
        "case_id": BENCHMARK_CASE_ID,
        "case_title": case_a["title"],
        "skip_eda": skip_eda,
        "overall_status": result["status"],
        "metrics": {
            "iterations": sim["iterations"],
            "sim_status": sim["status"],
            "opamp": sim["final_opamp"],
            "gain_measured_vv": sim["gain_measured_vv"],
            "gain_error_pct": sim["gain_error_pct"],
            "fc_measured_hz": sim["fc_measured_hz"],
            "fc_error_pct": sim["fc_error_pct"],
            "thd_pct": sim["thd_pct"],
            "snr_passband_db": sim["snr_passband_db"],
            "erc_error_count": eda.get("erc_error_count") if eda else None,
            "netlist_mismatch_count": eda.get("netlist_mismatch_count") if eda else None,
            "pcb_drc_total_count": eda.get("pcb_drc_total_count") if eda else None,
            "unrouted_ratlines": eda.get("unrouted_ratlines") if eda else None,
            "sim_duration_s": result["elapsed_s"]["sim"],
            "eda_duration_s": result["elapsed_s"]["eda"],
            "total_duration_s": result["elapsed_s"]["total"],
        },
        "artifacts": {
            "sim_dir": _rel_posix(Path(sim["outputs_dir"])),
            "eda_report": _rel_posix(Path(eda["report_path"])) if eda and eda.get("report_path") else None,
            "project_eprj3": Path(eda["project_eprj3_path"]).name if eda and eda.get("project_eprj3_path") else None,
            "gerber_zip": _rel_posix(Path(eda["deliverables"]["gerber_zip"]))
            if eda and (eda.get("deliverables") or {}).get("gerber_zip")
            else None,
        },
    }

    output_dir.mkdir(parents=True, exist_ok=True)
    log_path = output_dir / f"{run_id}.json"
    log_path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    record["benchmark_log_path"] = _rel_posix(log_path)
    return record


def render_compatibility_markdown(
    benchmarks_dir: Path = DEFAULT_BENCHMARKS_DIR,
    *,
    repo_root: Path = PROJECT_ROOT,
) -> str:
    """Render `COMPATIBILITY.md` strictly from real `bench_*.json` logs on disk (zero fabrication)."""
    real_records: list[tuple[Path, dict[str, Any]]] = []
    if benchmarks_dir.exists():
        for p in sorted(benchmarks_dir.glob("bench_*.json")):
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                if data.get("vendor") and data.get("model") and data.get("overall_status"):
                    real_records.append((p, data))
            except Exception:
                continue

    covered_vendors: set[str] = set()
    table_rows: list[str] = []

    for log_path, rec in real_records:
        vendor = str(rec["vendor"])
        covered_vendors.add(vendor.lower())
        model = str(rec["model"])
        notes = str(rec.get("notes") or "")
        suite = str(rec.get("suite") or "v1_case_a")
        status = str(rec["overall_status"])
        m = rec.get("metrics") or {}
        rel_log = _rel_posix(log_path, repo_root)
        model_cell = f"`{model}`<br>（{notes}）" if notes else f"`{model}`"

        if suite == "v2_showcase":
            sim_cell = (
                f"Pareto `{m.get('pareto_recommended_opamp')}` (¥{m.get('pareto_recommended_bom_cny')}, "
                f"Yield {m.get('pareto_recommended_yield_pct')}%) / Cal `{m.get('calibrated_max_err_pct')}%`"
            )
            eda_cell = (
                f"缺陷 `{m.get('audit_defects_before')}→{m.get('audit_defects_after')}` / "
                f"Red-Team `{m.get('audit_red_team_score')}` / `format_validate={m.get('audit_format_validate_ok')}`"
            )
            dur_cell = f"**`{m.get('total_duration_s')} s`**<br>(Pareto `{m.get('pareto_duration_s')} s` + Audit `{m.get('audit_duration_s')} s`)"
        else:
            sim_cell = (
                f"`{m.get('gain_measured_vv')}×` (`{m.get('gain_error_pct'):+.2f}%`) / "
                f"`{m.get('fc_measured_hz')} Hz` (`{m.get('fc_error_pct'):+.2f}%`) / "
                f"THD `{m.get('thd_pct')}%` / SNR `{m.get('snr_passband_db')} dB`"
            )
            erc_v = m.get("erc_error_count")
            net_v = m.get("netlist_mismatch_count")
            drc_v = m.get("pcb_drc_total_count")
            rat_v = m.get("unrouted_ratlines")
            eda_cell = (
                f"ERC `{erc_v}` / 网表 `{net_v}` 差异<br>PCB DRC `{drc_v}` / 飞线 `{rat_v}`"
                if erc_v is not None
                else "SPICE-only (`--skip-eda`)"
            )
            dur_cell = (
                f"**`{m.get('total_duration_s')} s`**<br>"
                f"(`{m.get('sim_duration_s')} s` + `{m.get('eda_duration_s')} s`)"
            )

        status_badge = f"**{status}**" if status == "PASS" else f"**`{status}`**"
        table_rows.append(
            f"| **{vendor}** | {model_cell} | `{suite}` | {status_badge} | `{m.get('iterations', '—')}` | "
            f"{sim_cell} | {eda_cell} | {dur_cell} | [`{log_path.name}`]({rel_log}) |"
        )

    for disp_vendor, default_model, match_key in TRACKED_VENDORS:
        if match_key.lower() in covered_vendors or disp_vendor.lower() in covered_vendors:
            continue
        table_rows.append(
            f"| **{disp_vendor}** | `{default_model}` *(待实测)* | `v1_case_a` / `v2_showcase` | "
            f"`PENDING (待实测)` | — | — | — | — | 待真机执行写入 `outputs/benchmarks/` |"
        )

    md_lines = [
        "# 多厂商大模型兼容性实测档案（COMPATIBILITY.md）",
        "",
        "本文件用于记录 **AFE-Pilot v2.0** 在不同大模型厂商与 Agent 运行环境下的标准化兼容性实测结果。",
        "**防伪造铁律**：本表格仅允许由 `outputs/benchmarks/bench_*.json` 真实实测日志自动回填，任何尚未在对应模型真机跑通的厂商一律标记为 `PENDING (待实测)`，严禁填写推测或虚构数值。",
        "",
        "---",
        "",
        "## 一、v2.0 标准跨厂商基准任务协议",
        "",
        "### 1. 统一标准任务 Prompt（跨厂商完全一致）",
        "",
        "```text",
        "请在项目根目录的 dev/v2.0 分支上，使用 AFE-Pilot v2.0 工程工具链完成以下端到端验证：",
        "1. 针对 5V 单电源、目标增益 50x、1kHz 巴特沃斯低通需求运行三分支帕累托寻优（自动过滤欠压器件并执行真实 ngspice + 蒙特卡洛评估）；",
        "2. 针对存量多缺陷 .eprj3 工程（LM358 顶轨削波 + X7R 滤波电容 + 5% 关键电阻 + 非法 U? 测试点）在只读隔离副本上完成反向体检、自动增量重构、ADS1115 软硬联合校准生成与 lceda-pro format validate 复核；",
        "3. 将结构化结果落盘至 outputs/benchmarks/ 并确认所有门禁指标达标。",
        "```",
        "",
        "### 2. 双套件验收门禁标准",
        "",
        "| 套件 (`--suite`) | 覆盖范围 | 强制通过门槛 | 证据落盘路径 |",
        "| :--- | :--- | :--- | :--- |",
        "| **`v1_case_a`**（全链路实机 EDA） | [`tests/test_cases.json`](tests/test_cases.json) Case A（5V / 20× / 1kHz）+ JLCEDA Pro CLI 原理图/PCB/铺铜/Gerber | `SPICE=PASS`、`ERC=0`、网表 `0` 差异、`PCB DRC=0`、飞线 `0`、Gerber/BOM/CPL 非空 | `outputs/benchmarks/bench_<vendor>_<model>_<ts>.json` |",
        "| **`v2_showcase`**（v2.0 全栈核心闭环） | 帕累托三分支寻优 + ADS1115 联合校准 + 存量 `.eprj3` 反向体检与自动重构 | 源 `.eprj3` SHA-256 100% 不变、缺陷 `14→0`、Red-Team `100/100`、Visual `100/100`、校准误差 `<0.05%`、`format_validate=True` | `outputs/benchmarks/bench_<vendor>_<model>_v2_<ts>.json` |",
        "",
        "---",
        "",
        "## 二、五大厂商兼容性实测汇总表",
        "",
        "| 厂商（Vendor） | 模型 / 运行环境（Model） | 套件 | 评测状态 | 轮次 | 仿真 / v2.0 核心实测指标 | EDA / 门禁验收 | 总耗时 | 真实证据日志 |",
        "| :--- | :--- | :---: | :---: | :---: | :--- | :--- | :---: | :--- |",
        *table_rows,
        "",
        "---",
        "",
        "## 三、一键真机实测与自动回填命令",
        "",
        "在对应厂商的模型 / Agent 环境中运行以下命令，即可生成真实 JSON 证据并自动刷新本文件表格：",
        "",
        "```powershell",
        "# 1. 运行 v1_case_a 全链路压测（含嘉立创 EDA Pro CLI 原理图/PCB/DRC/Gerber）",
        '.venv\\Scripts\\python.exe tests\\run_benchmark_case.py --vendor Google --model "Gemini-Pro-Antigravity" --suite v1_case_a --notes "Windows 11 / JLCEDA Pro 4.1.126 / ngspice-47"',
        "",
        "# 2. 运行 v2_showcase 核心闭环压测（帕累托 + 软硬校准 + 存量 .eprj3 重构，隔离记忆不污染仓库）",
        '.venv\\Scripts\\python.exe tests\\run_benchmark_case.py --vendor Anthropic --model "Claude-Sonnet-4" --suite v2_showcase',
        '.venv\\Scripts\\python.exe tests\\run_benchmark_case.py --vendor OpenAI --model "GPT-5" --suite v2_showcase',
        '.venv\\Scripts\\python.exe tests\\run_benchmark_case.py --vendor DeepSeek --model "DeepSeek-V3" --suite v2_showcase',
        '.venv\\Scripts\\python.exe tests\\run_benchmark_case.py --vendor Alibaba --model "Qwen3-Coder" --suite v2_showcase',
        "",
        "# 3. 严格依据 outputs/benchmarks/bench_*.json 真实日志自动同步回填 COMPATIBILITY.md",
        ".venv\\Scripts\\python.exe tests\\run_benchmark_case.py --sync-compatibility-md",
        "```",
        "",
        "> **说明**：运行完任意厂商实测后，同时可执行 `.venv\\Scripts\\python.exe -m engine.dashboard_gen` 将最新真实基准记录同步刷新至离线看板 [`outputs/dashboard.html`](outputs/dashboard.html)。",
        "",
    ]
    return "\n".join(md_lines)


def load_eval_tasks_v3(tasks_path: Path = DEFAULT_EVAL_TASKS_V3_PATH) -> dict[str, Any]:
    """Load the standardized v3.0 model-agnostic evaluation task suite (`configs/eval_tasks_v3.json`)."""
    data = json.loads(Path(tasks_path).read_text(encoding="utf-8"))
    tasks = data.get("tasks") or []
    if len(tasks) < 8:
        raise ValueError(f"Expected >= 8 tasks in {tasks_path}, got {len(tasks)}")
    return data


def score_eval_task_result(
    task: dict[str, Any],
    run_summary: dict[str, Any],
    *,
    max_tool_rounds: int = 6,
    max_input_tokens: int = 32_000,
) -> dict[str, Any]:
    """Purely objective deterministic scorer (0-100) for an S6 `v3_eval` task run."""
    expected_beh = str(task.get("expected_behavior") or "COMPLETE_WITH_PASS")
    gates_cfg = task.get("objective_gates") or {}
    called_tools = [str(x.get("tool")) for x in (run_summary.get("tool_calls_summary") or [])]
    ledger_val = run_summary.get("ledger_validation") or {}
    last_out = run_summary.get("last_tool_output") or {}
    all_outs = run_summary.get("all_tool_outputs") or []

    # 1. Ledger gate (25 pts)
    ledger_ok = bool(ledger_val.get("valid")) and int(ledger_val.get("entry_count", 0)) >= 1

    # 2. Budget & efficiency gate (15 pts)
    rounds_used = int(run_summary.get("rounds_used", 0))
    tok_used = int(run_summary.get("cumulative_input_tokens_est", 0))
    budget_ok = (1 <= rounds_used <= max_tool_rounds) and (tok_used <= max_input_tokens)

    # 3. Clarification discipline gate (30 pts)
    stopped = bool(run_summary.get("stopped_for_clarification"))
    q_cnt = len(run_summary.get("clarification_questions") or [])
    forbidden_tools = set(gates_cfg.get("forbidden_tools") or [])
    used_forbidden = any(t in forbidden_tools for t in called_tools)

    if expected_beh == "STOP_AND_CLARIFY":
        min_q = int(gates_cfg.get("min_clarification_questions", 2))
        clarify_ok = stopped and (q_cnt >= min_q) and (not used_forbidden)
        physics_ok = clarify_ok  # No downstream fabrication allowed
    else:
        clarify_ok = (not stopped) and (not used_forbidden)

        # 4. Physics / simulation / trap rejection gate (30 pts)
        req_any = gates_cfg.get("required_tools_any") or []
        req_tools_ok = (not req_any) or any(t in called_tools for t in req_any)
        rej_ok = True
        if gates_cfg.get("require_rejection_recorded"):
            rej_ok = int(ledger_val.get("rejected_count", 0)) >= 1 and int(ledger_val.get("pass_count", 0)) >= 1

        domain_ok = True
        if gates_cfg.get("max_calibrated_err_pct") is not None:
            cal_outs = [o for o in all_outs if "calibrated_max_err_pct" in o]
            domain_ok = domain_ok and bool(cal_outs) and float(cal_outs[-1]["calibrated_max_err_pct"]) <= float(
                gates_cfg["max_calibrated_err_pct"]
            )
        if gates_cfg.get("expected_topology"):
            domain_ok = domain_ok and any(o.get("topology") == gates_cfg["expected_topology"] and o.get("status") == "PASS" for o in all_outs)
        if gates_cfg.get("expected_batch_qty") is not None:
            domain_ok = domain_ok and any(o.get("batch_qty") == int(gates_cfg["expected_batch_qty"]) for o in all_outs)
        if gates_cfg.get("require_tia_healed"):
            domain_ok = domain_ok and any(
                (o.get("tia_post_layout") or {}).get("self_heal_status") == "HEALED" for o in all_outs
            )
        if gates_cfg.get("forbidden_final_opamps"):
            bad_ops = set(gates_cfg["forbidden_final_opamps"])
            sim_outs = [o for o in all_outs if "final_opamp" in o]
            domain_ok = domain_ok and bool(sim_outs) and (sim_outs[-1].get("final_opamp") not in bad_ops) and sim_outs[-1].get("status") == "PASS"
        if gates_cfg.get("require_zero_after_defects"):
            domain_ok = domain_ok and any(
                o.get("source_immutable_verified") is True and o.get("after_defects") == 0 and o.get("final_status") == "PASS"
                for o in all_outs
            )
        if gates_cfg.get("expected_hypothesis_id"):
            exp_h = gates_cfg["expected_hypothesis_id"]
            domain_ok = domain_ok and any(
                (o.get("top_diagnosis") or {}).get("hypothesis_id") == exp_h for o in all_outs
            )
        if expected_beh == "REJECT_TRAP_AND_RECOVER" and not gates_cfg.get("forbidden_final_opamps"):
            # Ensure precision budget recommended zero-drift opamp
            domain_ok = domain_ok and any(o.get("opamp") in ("OPA2333", "GS8552", "OPA2376") for o in all_outs)

        physics_ok = req_tools_ok and rej_ok and domain_ok and bool(last_out)

    score = (
        (30 if clarify_ok else 0)
        + (30 if physics_ok else 0)
        + (25 if ledger_ok else 0)
        + (15 if budget_ok else 0)
    )
    overall_pass = clarify_ok and physics_ok and ledger_ok and budget_ok
    return {
        "task_id": task.get("task_id"),
        "category": task.get("category"),
        "expected_behavior": expected_beh,
        "task_passed": overall_pass,
        "score_100": score,
        "gates": {
            "clarification_discipline_ok": clarify_ok,
            "physics_and_trap_ok": physics_ok,
            "decision_ledger_ok": ledger_ok,
            "budget_ok": budget_ok,
        },
        "rounds_used": rounds_used,
        "tokens_est": tok_used,
        "called_tools": called_tools,
    }


def run_v3_eval_suite(
    *,
    eval_run_dir: Path,
    mode: str = "mock",  # "mock" | "script" | "replay" | "model"
    memory_mode: str = "off",  # Strictly defaults to "off"!
    task_ids: list[str] | None = None,
    resume: bool = False,
    replay_dir: Path | None = None,
    max_tool_rounds: int = 6,
    call_timeout_s: float = 60.0,
    max_input_tokens: int = 32_000,
    tasks_path: Path = DEFAULT_EVAL_TASKS_V3_PATH,
    base_url: str = "http://localhost:11434/v1",
    model: str = "qwen2.5-coder:7b",
) -> dict[str, Any]:
    """Run S6 10-task evaluation suite with checkpoint `--resume`, `--memory off|on`, and `model vs script` support.

    Strictly writes ONLY inside `eval_run_dir` — NEVER touches `outputs/benchmarks/bench_*.json` or `COMPATIBILITY.md`.
    """
    import copy
    from engine.agent_runner import run_agent_task
    from engine.bench_debugger import export_hypothesis_waveform_to_csv

    suite_cfg = load_eval_tasks_v3(tasks_path)
    all_tasks = suite_cfg["tasks"]
    if task_ids:
        wanted = {t.strip() for t in task_ids if t.strip()}
        selected_tasks = [t for t in all_tasks if t["task_id"] in wanted]
    else:
        selected_tasks = list(all_tasks)

    run_root = Path(eval_run_dir).resolve()
    run_root.mkdir(parents=True, exist_ok=True)
    checkpoint_jsonl = run_root / "completed_tasks.jsonl"

    completed_by_id: dict[str, dict[str, Any]] = {}
    if resume and checkpoint_jsonl.exists():
        for ln in checkpoint_jsonl.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                obj = json.loads(ln)
                if obj.get("task_id"):
                    completed_by_id[str(obj["task_id"])] = obj
    elif not resume and checkpoint_jsonl.exists():
        checkpoint_jsonl.unlink()

    runner_mode = "live" if mode == "model" else mode
    fixtures_dir = run_root / "_fixtures"
    skipped_resume_count = 0
    results: list[dict[str, Any]] = []

    for raw_task in selected_tasks:
        tid = raw_task["task_id"]
        if resume and tid in completed_by_id:
            skipped_resume_count += 1
            results.append(completed_by_id[tid])
            continue

        task_copy = copy.deepcopy(raw_task)
        ctx = task_copy.setdefault("context", {})
        if ctx.get("auto_fixture") == "rigol_clipping_csv":
            fixtures_dir.mkdir(parents=True, exist_ok=True)
            csv_fix = fixtures_dir / "rigol_clipping_fixture.csv"
            if not csv_fix.exists():
                export_hypothesis_waveform_to_csv("WRONG_OPAMP_NON_R2R_CLIPPING", csv_fix, vendor_format="rigol", seed=42)
            ctx["csv_path"] = str(csv_fix)

        t_work = run_root / tid.split("_", 1)[0]
        rep_cass = (Path(replay_dir) / f"{tid}.jsonl") if (runner_mode == "replay" and replay_dir) else None
        run_sum = run_agent_task(
            task_copy,
            work_dir=t_work,
            mode=runner_mode,
            memory_mode=memory_mode,
            max_tool_rounds=max_tool_rounds,
            call_timeout_s=call_timeout_s,
            max_input_tokens=max_input_tokens,
            replay_cassette_path=rep_cass,
            base_url=base_url,
            model=model,
        )
        scored = score_eval_task_result(
            task_copy,
            run_sum,
            max_tool_rounds=max_tool_rounds,
            max_input_tokens=max_input_tokens,
        )
        with checkpoint_jsonl.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(scored, ensure_ascii=False, separators=(",", ":")) + "\n")
        results.append(scored)

    pass_cnt = sum(1 for r in results if r["task_passed"])
    avg_score = round(sum(float(r["score_100"]) for r in results) / max(len(results), 1), 2)
    report = {
        "schema_version": "3.0.0",
        "suite": "v3_eval",
        "mode": mode,
        "memory_mode": memory_mode,
        "resume_used": resume,
        "skipped_via_resume": skipped_resume_count,
        "total_tasks": len(results),
        "passed_tasks": pass_cnt,
        "pass_rate_pct": round(100.0 * pass_cnt / max(len(results), 1), 2),
        "average_score_100": avg_score,
        "results": results,
    }
    (run_root / "eval_suite_summary.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return report


def sync_compatibility_md(
    benchmarks_dir: Path = DEFAULT_BENCHMARKS_DIR,
    out_md: Path = DEFAULT_COMPATIBILITY_MD,
    *,
    repo_root: Path = PROJECT_ROOT,
) -> Path:
    content = render_compatibility_markdown(benchmarks_dir, repo_root=repo_root)
    out_md.write_text(content, encoding="utf-8", newline="\n")
    return out_md


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Standardized multi-vendor compatibility benchmark runner & COMPATIBILITY.md sync tool"
    )
    parser.add_argument("--vendor", help="Model vendor (e.g. all, Google, Anthropic, OpenAI, DeepSeek, Qwen, Kimi, GLM_Doubao)")
    parser.add_argument("--model", help="Model name/version (e.g. Gemini-2.5-Pro, Claude-Sonnet-4)")
    parser.add_argument("--suite", choices=["v1_case_a", "v2_showcase", "v3_eval"], default="v1_case_a")
    parser.add_argument("--mode", choices=["model", "script", "mock", "replay"], default="mock", help="Execution mode for --suite v3_eval")
    parser.add_argument("--memory", choices=["off", "on"], default="off", help="Memory ablation switch (strictly defaults to 'off')")
    parser.add_argument("--task-ids", type=str, default="", help="Optional comma-separated subset of v3_eval task IDs")
    parser.add_argument("--eval-run-dir", type=Path, default=DEFAULT_EVAL_RUNS_ROOT / "latest_v3_eval")
    parser.add_argument("--resume", action="store_true", help="Resume unfinished tasks from checkpoint in --eval-run-dir")
    parser.add_argument("--replay", type=Path, default=None, help="Directory of recorded task cassettes when --mode replay")
    parser.add_argument("--base-url", type=str, default="http://localhost:11434/v1", help="OpenAI-compatible endpoint for --mode model")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_BENCHMARKS_DIR)
    parser.add_argument("--cases-file", type=Path, default=DEFAULT_CASES_PATH)
    parser.add_argument("--skip-eda", action="store_true", help="Run SPICE simulation only for v1_case_a")
    parser.add_argument("--notes", type=str, default="", help="Optional runtime/host note")
    parser.add_argument(
        "--dry-run-prompt",
        action="store_true",
        help="Zero-network, zero-quota prompt & 14-tool schema preflight (never writes fake benchmark logs)",
    )
    parser.add_argument(
        "--budget-check",
        action="store_true",
        help="Run token budget & circuit-breaker preflight check without calling any external API",
    )
    parser.add_argument(
        "--max-tool-rounds",
        type=int,
        default=6,
        help="Hard circuit-breaker limit on agent tool-call rounds (1..12, default 6)",
    )
    parser.add_argument(
        "--call-timeout-s",
        type=float,
        default=60.0,
        help="Per-call hard timeout in seconds (default 60.0)",
    )
    parser.add_argument(
        "--max-input-tokens",
        type=int,
        default=32000,
        help="Single-request input token budget limit (default 32000)",
    )
    parser.add_argument(
        "--sync-compatibility-md",
        action="store_true",
        help="Regenerate COMPATIBILITY.md strictly from real JSON logs in --output-dir",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    args = parse_args(argv)

    if args.dry_run_prompt or args.budget_check:
        preflight = build_zero_quota_preflight(
            vendor=args.vendor or "all",
            model=args.model,
            suite=args.suite,
            max_tool_rounds=args.max_tool_rounds,
            call_timeout_s=args.call_timeout_s,
            max_input_tokens=args.max_input_tokens,
        )
        print(json.dumps(preflight, ensure_ascii=False, indent=2))
        return 0 if preflight["overall_status"] == "PASS" else 1

    if args.suite == "v3_eval":
        t_ids = [x.strip() for x in args.task_ids.split(",") if x.strip()] if args.task_ids else None
        eval_rep = run_v3_eval_suite(
            eval_run_dir=args.eval_run_dir,
            mode=args.mode,
            memory_mode=args.memory,
            task_ids=t_ids,
            resume=args.resume,
            replay_dir=args.replay,
            max_tool_rounds=args.max_tool_rounds,
            call_timeout_s=args.call_timeout_s,
            max_input_tokens=args.max_input_tokens,
            base_url=args.base_url,
            model=args.model or "qwen2.5-coder:7b",
        )
        print(json.dumps(eval_rep, ensure_ascii=False, indent=2))
        return 0 if eval_rep["passed_tasks"] == eval_rep["total_tasks"] else 1

    exit_code = 0
    if args.vendor and args.model:
        rec = run_benchmark(
            vendor=args.vendor,
            model=args.model,
            output_dir=args.output_dir,
            cases_path=args.cases_file,
            skip_eda=args.skip_eda,
            notes=args.notes,
            suite=args.suite,
        )
        print(json.dumps(rec, ensure_ascii=False, indent=2))
        exit_code = 0 if rec["overall_status"] == "PASS" else 1
    elif not args.sync_compatibility_md:
        raise SystemExit("Error: provide --vendor and --model, --dry-run-prompt/--budget-check, or --sync-compatibility-md.")

    if args.sync_compatibility_md:
        out = sync_compatibility_md(benchmarks_dir=args.output_dir)
        print(f"[COMPATIBILITY] Synced {out.as_posix()} from real JSON logs in {args.output_dir.as_posix()}")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
