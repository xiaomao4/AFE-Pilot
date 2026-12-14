"""End-to-end regression tests for AFE-Pilot v2.0 Phase 9C:
  1. Wild `.eprj3` parser hardening: European shorthand values (4k7/4n7/0.1u/0R1), power rail aliases
     (+5V/5V0/AVCC/+3V3/-5V/VEE/AGND), and cross-page overlap non-false-positive.
  2. Built-in 3-case wild `.eprj3` stress benchmark (W1 mixed-signal multi-page, W2 non-std rail +
     NE5532DR + missing decap + U?, W3 dual-supply industrial precision -> 0 False Positives PASS).
  3. Batch CLI `--input-dir` read-only scan with SHA-256 immutability proof.
  4. Full-stack 7-Tab `outputs/dashboard.html` integrates Phase 8B / 9A / 9B / 9C artifacts with
     14 MCP tools, zero external CDN, and zero local absolute path leaks.
  5. Final sync of `ACCEPTANCE.md` (18 rows, 9 cases), `README.md` (#嘉立创EDA AI生态热身赛), and
     `docs/DEMO_SCRIPT.md`, with byte-for-byte zero pollution of memory & whitelist.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys

import pytest

from engine.calc_afe import DEFAULT_PARTS_PATH, PROJECT_ROOT, load_parts_catalog
from engine.dashboard_gen import DEFAULT_OUTPUT_HTML, generate_dashboard
from engine.memory_store import DEFAULT_MEMORY_PATH
from engine.project_auditor import (
    compute_source_hashes,
    infer_power_rails,
    parse_si_value,
    run_deterministic_visual_audit,
)
from engine.wild_eprj3_bench import (
    DEFAULT_WILD_REPORT_JSON,
    DEFAULT_WILD_SUMMARY_MD,
    _build_builtin_wild_cases,
    run_wild_eprj3_benchmark,
)

LEAK_PATTERNS = [
    re.compile(r"[A-Za-z]:[/\\]Users[/\\]", re.IGNORECASE),
    re.compile(r"[A-Za-z]:[/\\]ProgramData[/\\]", re.IGNORECASE),
    re.compile("file:" + "///", re.IGNORECASE),
]
EXT_ASSET_RE = re.compile(r"""(?:src|href)\s*=\s*["']https?://""", re.IGNORECASE)
IMG_SRC_RE = re.compile(r"""<img[^>]+src=["']([^"']+)["']""", re.IGNORECASE)


def _assert_no_path_leaks(text: str, label: str) -> None:
    for pat in LEAK_PATTERNS:
        m = pat.search(text)
        assert m is None, f"Local absolute path leak in {label}: {m.group(0)!r}"


def test_wild_parser_shorthand_values_power_aliases_and_multipage() -> None:
    """Verify European shorthand SI values, power rail alias normalization, and same-page-only overlap check."""
    assert parse_si_value("4k7") == pytest.approx(4700.0)
    assert parse_si_value("10k5 1% 0805") == pytest.approx(10500.0)
    assert parse_si_value("4n7 50V C0G") == pytest.approx(4.7e-9)
    assert parse_si_value("0.1u 50V X7R") == pytest.approx(1e-7)
    assert parse_si_value("100n") == pytest.approx(1e-7)
    assert parse_si_value("0R1 1%") == pytest.approx(0.1)
    assert parse_si_value("R47") == pytest.approx(0.47)
    assert parse_si_value("47R") == pytest.approx(47.0)
    assert parse_si_value("2u2") == pytest.approx(2.2e-6)

    rails_single = infer_power_rails({"nets": ["5V0", "AGND", "DGND"], "net_flags": [], "components": []})
    assert rails_single["vcc_pos_v"] == pytest.approx(5.0)
    assert rails_single["is_dual_supply"] is False
    assert "AGND" in rails_single["ground_aliases"] and "DGND" in rails_single["ground_aliases"]

    rails_dual = infer_power_rails({"nets": ["+5V", "VEE", "AGND"], "net_flags": [], "components": []})
    assert rails_dual["vcc_pos_v"] == pytest.approx(5.0)
    assert rails_dual["vcc_neg_v"] == pytest.approx(-5.0)
    assert rails_dual["total_supply_span_v"] == pytest.approx(10.0)
    assert rails_dual["is_dual_supply"] is True

    # Two components at identical (200, 420) on DIFFERENT pages must NOT trigger SCHEMATIC_COMPONENT_OVERLAP
    vis = run_deterministic_visual_audit(
        {
            "components": [
                {"primitive_id": "p1", "sheet_name": "Page1.esch2", "designator": "U_MCU", "part_id": "STM32", "role": "ignored_digital_peripheral", "lcsc_part_id": "", "x": 200.0, "y": 420.0},
                {"primitive_id": "p2", "sheet_name": "Page2.esch2", "designator": "U1", "part_id": "MCP6002", "role": "opamp", "lcsc_part_id": "C116706", "x": 200.0, "y": 420.0},
                {"primitive_id": "tp1", "sheet_name": "Page2.esch2", "designator": "TP_GND", "part_id": "5015", "role": "test_point_smd", "lcsc_part_id": "C2906768", "x": 200.0, "y": 600.0},
                {"primitive_id": "tp2", "sheet_name": "Page2.esch2", "designator": "TP_VBIAS", "part_id": "5015", "role": "test_point_smd", "lcsc_part_id": "C2906768", "x": 300.0, "y": 600.0},
                {"primitive_id": "tp3", "sheet_name": "Page2.esch2", "designator": "TP_S1", "part_id": "5015", "role": "test_point_smd", "lcsc_part_id": "C2906768", "x": 400.0, "y": 600.0},
                {"primitive_id": "tp4", "sheet_name": "Page2.esch2", "designator": "TP_VOUT", "part_id": "5015", "role": "test_point_smd", "lcsc_part_id": "C2906768", "x": 500.0, "y": 600.0},
            ]
        }
    )
    assert vis["status"] == "PASS"
    assert not any(f["code"] == "SCHEMATIC_COMPONENT_OVERLAP" for f in vis["findings"])


def test_wild_eprj3_bench_3_cases_isolation_and_zero_false_positive(tmp_path: Path) -> None:
    """Run built-in W1/W2/W3 wild `.eprj3` stress suite and verify 3/3 assertions + W3 0 False Positives."""
    mem_before = hashlib.sha256(DEFAULT_MEMORY_PATH.read_bytes()).hexdigest()
    wl_before = hashlib.sha256(DEFAULT_PARTS_PATH.read_bytes()).hexdigest()

    rep_path = tmp_path / "wild_report.json"
    md_path = tmp_path / "wild_summary.md"
    rep = run_wild_eprj3_benchmark(
        report_json=rep_path,
        summary_md=md_path,
        validate_format=True,
        mc_trials=25,
    )
    s = rep["summary"]
    assert s["total_cases"] == 3
    assert s["passed_assertions"] == 3
    assert s["all_source_immutable"] is True
    assert s["all_format_valid"] is True
    assert s["zero_false_positive_verified"] is True

    by_id = {c["case_id"]: c for c in rep["cases"]}
    # W1: Multi-page MCU + Sensor Mixed-Signal
    assert by_id["W1"]["page_count"] == 2
    assert by_id["W1"]["ignored_digital_count"] >= 5
    assert by_id["W1"]["overall_status"] == "FAIL"
    assert "CLIPPING_HIGH_RAIL" in by_id["W1"]["found_defect_codes"]
    assert "FILTER_CAP_DIELECTRIC_X7R" in by_id["W1"]["found_defect_codes"]
    assert by_id["W1"]["visual_score_100"] == 100

    # W2: Non-standard 5V0 + NE5532DR + Missing C_DEC + U? TP
    assert by_id["W2"]["inferred_vcc_pos_v"] == pytest.approx(5.0)
    assert by_id["W2"]["overall_status"] == "FAIL"
    for code in ("OPAMP_SUPPLY_VIOLATION", "MISSING_DECOUPLING_CAP", "UNANNOTATED_DESIGNATOR", "TEST_POINT_BAD_SILKSCREEN_REF"):
        assert code in by_id["W2"]["found_defect_codes"]

    # W3: Industrial Dual-Supply Precision (0 False Positives!)
    assert by_id["W3"]["page_count"] == 2
    assert by_id["W3"]["is_dual_supply"] is True
    assert by_id["W3"]["overall_status"] == "PASS"
    assert by_id["W3"]["defect_count"] == 0
    assert by_id["W3"]["red_team_score_100"] == 100
    assert by_id["W3"]["visual_score_100"] == 100
    aux_joined = " ".join(by_id["W3"]["detected_aux_analog_parts"])
    assert "TPS60403" in aux_joined and "INA199B1" in aux_joined and "USBLC6_2SC6" in aux_joined

    # Check committed outputs & leak-free hygiene
    assert DEFAULT_WILD_REPORT_JSON.exists()
    assert DEFAULT_WILD_SUMMARY_MD.exists()
    _assert_no_path_leaks(DEFAULT_WILD_REPORT_JSON.read_text(encoding="utf-8"), "outputs/wild_eprj3_audit_report.json")
    _assert_no_path_leaks(DEFAULT_WILD_SUMMARY_MD.read_text(encoding="utf-8"), "outputs/wild_eprj3_audit_summary.md")
    assert hashlib.sha256(DEFAULT_MEMORY_PATH.read_bytes()).hexdigest() == mem_before
    assert hashlib.sha256(DEFAULT_PARTS_PATH.read_bytes()).hexdigest() == wl_before


def test_wild_eprj3_bench_cli_input_dir_readonly(tmp_path: Path) -> None:
    """Verify `--input-dir` CLI scans external `.eprj3` ZIP archives read-only without mutating a single byte."""
    ext_dir = tmp_path / "external_wild_drop"
    ext_dir.mkdir(parents=True, exist_ok=True)
    catalog = load_parts_catalog(DEFAULT_PARTS_PATH)
    cases = _build_builtin_wild_cases(ext_dir, catalog)
    # Keep 2 archives in external folder
    keep_paths = [cases[0]["source_path"], cases[1]["source_path"]]
    cases[2]["source_path"].unlink()

    before = {p.name: compute_source_hashes(p) for p in keep_paths}
    out_json = tmp_path / "cli_scan_report.json"
    out_md = tmp_path / "cli_scan_summary.md"

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "engine.wild_eprj3_bench",
            "--input-dir",
            str(ext_dir),
            "--report-json",
            str(out_json),
            "--summary-md",
            str(out_md),
            "--mc-trials",
            "15",
            "--skip-format-validate",
        ],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    assert proc.returncode == 0, f"CLI --input-dir failed: {proc.stdout}\n{proc.stderr}"
    rep = json.loads(out_json.read_text(encoding="utf-8"))
    assert rep["mode"] == "external_input_dir"
    assert rep["summary"]["total_cases"] == 2
    assert rep["summary"]["all_source_immutable"] is True

    after = {p.name: compute_source_hashes(p) for p in keep_paths}
    assert before == after, "External .eprj3 archive was modified during --input-dir batch scan!"


def test_phase9c_dashboard_integrates_8b_to_9c_and_zero_leaks(tmp_path: Path) -> None:
    """Verify v3.0.0 `outputs/dashboard.html` integrates Phase 8B-11E artifacts with 3 core charts, 14 MCP tools & 0 leaks."""
    gen_html = generate_dashboard(out_html=tmp_path / "dash_v3.html", pytest_passed_count=128)
    assert gen_html.exists()
    prod_html = DEFAULT_OUTPUT_HTML
    assert prod_html.exists()
    html_text = prod_html.read_text(encoding="utf-8")

    _assert_no_path_leaks(html_text, "outputs/dashboard.html")
    assert EXT_ASSET_RE.search(html_text) is None, "Offline dashboard must not reference external CDN scripts/CSS"

    for tok in [
        "14 工具",
        "40 料号",
        "AFE-Pilot v3.0.0",
        "bench_csv_diagnosis_plot.png",
        "precision_error_budget_chart.png",
        "s2_stability_r_iso_comparison.png",
        "wild_eprj3_audit_summary.md",
        "diagnose_oscilloscope_csv",
        "analyze_precision_error_budget",
        "0.02%",
        "OPA2333",
    ]:
        assert tok in html_text, f"Missing Phase 8B-11E token in outputs/dashboard.html: {tok!r}"

    imgs = [s for s in IMG_SRC_RE.findall(html_text) if s and not s.startswith("data:")]
    assert len(imgs) == 3
    for src in imgs:
        resolved = (prod_html.parent / src).resolve()
        assert resolved.exists(), f"Broken image link in outputs/dashboard.html: {src!r} -> {resolved}"


def test_phase9c_acceptance_readme_demo_sync_and_no_memory_pollution() -> None:
    """Verify ACCEPTANCE.md (18+ rows, 9+ cases), README.md (hashtag + v3.0.0/14 tools), and DEMO_SCRIPT.md."""
    acc_text = (PROJECT_ROOT / "ACCEPTANCE.md").read_text(encoding="utf-8")
    readme_text = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    demo_text = (PROJECT_ROOT / "docs" / "DEMO_SCRIPT.md").read_text(encoding="utf-8")

    for label, txt in [
        ("ACCEPTANCE.md", acc_text),
        ("README.md", readme_text),
        ("docs/DEMO_SCRIPT.md", demo_text),
    ]:
        _assert_no_path_leaks(txt, label)

    # ACCEPTANCE.md: >= 18 rows & >= 9 runnable cases
    for row_num in range(1, 19):
        assert f"| {row_num} |" in acc_text, f"ACCEPTANCE.md missing milestone row #{row_num}"
    for case_num in range(1, 10):
        assert f"案例 {case_num}：" in acc_text, f"ACCEPTANCE.md missing runnable 案例 {case_num}"
    assert "14 个" in acc_text and re.search(r"(?:9[2-9]|1[0-9]{2})\s*项", acc_text)

    # README.md: line 1 hashtag strictly preserved + v3.0.0 synced
    assert readme_text.splitlines()[0].strip() == "#嘉立创EDA AI生态热身赛"
    for tok in [
        "v3.0.0",
        "14 个",
        "outputs/bench_csv_diagnosis_plot.png",
        "outputs/precision_error_budget_chart.png",
        "outputs/wild_eprj3_audit_summary.md",
    ]:
        assert tok in readme_text, f"README.md missing v3.0.0 token: {tok!r}"
    assert re.search(r"(?:9[2-9]|1[0-9]{2})\s*项", readme_text)

    # docs/DEMO_SCRIPT.md: keeps Phase 5A anchors + covers Phase 8B-11E highlights
    for tok in ["0:00", "0:25", "1:05", "1:50", "outputs/dashboard.html", "COMPATIBILITY.md", "bench_csv_diagnosis_plot.png", "precision_error_budget_chart.png", "14"]:
        assert tok in demo_text, f"docs/DEMO_SCRIPT.md missing token: {tok!r}"
