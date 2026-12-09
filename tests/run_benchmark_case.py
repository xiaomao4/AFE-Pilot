"""Multi-Vendor LLM Compatibility Benchmark Harness (Fixed Case A).

Executes the standardized Case A (5V / 20x / 1kHz baseline AFE) end-to-end
pipeline and records vendor/model metadata, iteration count, SPICE simulation
metrics, JLCEDA Pro ERC/Netlist/DRC results, and wall-clock latency to a
structured JSON log under `outputs/benchmarks/`.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sys
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from tests.run_regression import DEFAULT_CASES_PATH, load_test_cases, run_single_case

DEFAULT_BENCHMARKS_DIR = PROJECT_ROOT / "outputs" / "benchmarks"
BENCHMARK_CASE_ID = "case_a_baseline_5v_g20_fc1k"


def _slug(text: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]+", "_", text.strip()).strip("_") or "unknown"


def run_benchmark(
    *,
    vendor: str,
    model: str,
    output_dir: Path = DEFAULT_BENCHMARKS_DIR,
    cases_path: Path = DEFAULT_CASES_PATH,
    skip_eda: bool = False,
    notes: str = "",
) -> dict[str, Any]:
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
            "sim_dir": sim["outputs_dir"],
            "eda_report": eda.get("report_path") if eda else None,
            "project_eprj3": eda.get("project_eprj3_path") if eda else None,
            "gerber_zip": (eda.get("deliverables") or {}).get("gerber_zip") if eda else None,
        },
    }

    output_dir.mkdir(parents=True, exist_ok=True)
    log_path = output_dir / f"{run_id}.json"
    log_path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    record["benchmark_log_path"] = log_path.as_posix()
    return record


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Standardized single-case (Case A) multi-vendor compatibility benchmark runner"
    )
    parser.add_argument("--vendor", required=True, help="Model vendor (e.g. Google, Anthropic, DeepSeek, OpenAI, Alibaba)")
    parser.add_argument("--model", required=True, help="Model name/version (e.g. Gemini-2.5-Pro, Claude-Sonnet-4)")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_BENCHMARKS_DIR)
    parser.add_argument("--cases-file", type=Path, default=DEFAULT_CASES_PATH)
    parser.add_argument("--skip-eda", action="store_true", help="Run SPICE simulation only (skip JLCEDA Pro CLI)")
    parser.add_argument("--notes", type=str, default="", help="Optional runtime/host note")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    rec = run_benchmark(
        vendor=args.vendor,
        model=args.model,
        output_dir=args.output_dir,
        cases_path=args.cases_file,
        skip_eda=args.skip_eda,
        notes=args.notes,
    )
    print(json.dumps(rec, ensure_ascii=False, indent=2))
    return 0 if rec["overall_status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
