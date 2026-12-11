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
BENCHMARK_CASE_ID = "case_a_baseline_5v_g20_fc1k"

TRACKED_VENDORS: list[tuple[str, str, str]] = [
    ("Google", "Gemini-Pro-Antigravity", "Google"),
    ("Anthropic", "Claude-Sonnet-4", "Anthropic"),
    ("OpenAI", "GPT-5 / o3", "OpenAI"),
    ("DeepSeek", "DeepSeek-R1 / V3", "DeepSeek"),
    ("Alibaba (Qwen)", "Qwen3-Coder / Qwen-Max", "Alibaba"),
]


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
    parser.add_argument("--vendor", help="Model vendor (e.g. Google, Anthropic, DeepSeek, OpenAI, Alibaba)")
    parser.add_argument("--model", help="Model name/version (e.g. Gemini-2.5-Pro, Claude-Sonnet-4)")
    parser.add_argument("--suite", choices=["v1_case_a", "v2_showcase"], default="v1_case_a")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_BENCHMARKS_DIR)
    parser.add_argument("--cases-file", type=Path, default=DEFAULT_CASES_PATH)
    parser.add_argument("--skip-eda", action="store_true", help="Run SPICE simulation only for v1_case_a")
    parser.add_argument("--notes", type=str, default="", help="Optional runtime/host note")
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
        raise SystemExit("Error: provide --vendor and --model, or pass --sync-compatibility-md.")

    if args.sync_compatibility_md:
        out = sync_compatibility_md(benchmarks_dir=args.output_dir)
        print(f"[COMPATIBILITY] Synced {out.as_posix()} from real JSON logs in {args.output_dir.as_posix()}")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
