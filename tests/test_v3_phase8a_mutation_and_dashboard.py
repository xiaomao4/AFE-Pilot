"""End-to-end tests for AFE-Pilot v2.0 Phase 8A:
  1. 24-Mutant Analog Circuit Fault-Injection Recall Benchmark (isolated in tmp_path, 24/24 = 100%)
  2. 7-Tab Full-Stack Offline Dashboard (`outputs/dashboard.html`) Phase 6B-8A assets & zero leaks
  3. Root `ACCEPTANCE.md` (14 rows + 6 runnable cases) & `README.md` completeness + link audit
"""

from __future__ import annotations

import json
from pathlib import Path
import re

from engine.dashboard_gen import generate_dashboard
from engine.mutation_benchmark import CATEGORY_LABELS, run_mutation_benchmark

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LEAK_PATTERNS = [
    re.compile(r"[A-Za-z]:[/\\]Users[/\\]", re.IGNORECASE),
    re.compile(r"[A-Za-z]:[/\\]ProgramData[/\\]", re.IGNORECASE),
    re.compile(r"file:///", re.IGNORECASE),
]
MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
IMG_SRC_RE = re.compile(r'<img\s+[^>]*src="([^"]+)"', re.IGNORECASE)
EXT_ASSET_RE = re.compile(r'<(?:script|link)\b[^>]*(?:src|href)\s*=\s*"https?://', re.IGNORECASE)


def _assert_no_path_leaks(text: str, label: str) -> None:
    for pat in LEAK_PATTERNS:
        m = pat.search(text)
        assert m is None, f"Local absolute path leak in {label}: {m.group(0)!r}"


def _assert_md_links_exist(md_path: Path) -> None:
    text = md_path.read_text(encoding="utf-8")
    _assert_no_path_leaks(text, md_path.name)
    for raw_target in MD_LINK_RE.findall(text):
        target = raw_target.strip()
        if not target or target.startswith(("http://", "https://", "#", "mailto:")):
            continue
        clean = target.split("#", 1)[0]
        resolved = (md_path.parent / clean).resolve()
        assert resolved.exists(), f"Broken relative link in {md_path.name}: {raw_target!r} -> {resolved}"


def test_mutation_benchmark_24_mutants_100pct_recall_isolated(tmp_path: Path) -> None:
    """Run all 24 real physical fault mutants in tmp_path without mutating repo memory or parts catalog."""
    mem_path = PROJECT_ROOT / "memory" / "lessons_learned.json"
    parts_path = PROJECT_ROOT / "configs" / "jlc_basic_parts.json"
    mem_before = mem_path.read_bytes()
    parts_before = parts_path.read_bytes()

    out_json = tmp_path / "mutation_recall_report.json"
    out_png = tmp_path / "mutation_recall_chart.png"
    rep = run_mutation_benchmark(
        work_dir=tmp_path / "mut_work",
        out_json=out_json,
        out_png=out_png,
    )

    assert out_json.exists() and out_json.stat().st_size > 2000
    assert out_png.exists() and out_png.stat().st_size > 20_000
    assert rep["total_mutants"] == 24
    assert rep["detected_count"] == 24
    assert rep["healed_or_blocked_count"] == 24
    assert rep["recall_pct"] == 100.0
    assert rep["healed_or_blocked_pct"] == 100.0

    for cat in CATEGORY_LABELS:
        cs = rep["category_summary"][cat]
        assert cs["total"] == 4
        assert cs["detected"] == 4
        assert cs["healed_or_blocked"] == 4

    # Strict isolation: official memory and parts catalog must remain byte-for-byte unchanged
    assert mem_path.read_bytes() == mem_before
    assert parts_path.read_bytes() == parts_before

    # Verify committed outputs artifact exists and reports 24/24
    prod_json = PROJECT_ROOT / "outputs" / "mutation_recall_report.json"
    prod_png = PROJECT_ROOT / "outputs" / "mutation_recall_chart.png"
    assert prod_json.exists() and prod_png.exists()
    prod_rep = json.loads(prod_json.read_text(encoding="utf-8"))
    assert prod_rep["detected_count"] == 24
    assert prod_rep["healed_or_blocked_count"] == 24
    assert prod_rep["recall_pct"] == 100.0


def test_dashboard_html_includes_phase6b_to_8a_assets_and_zero_leaks(tmp_path: Path) -> None:
    """Verify regenerated 7-Tab offline dashboard contains Phase 6B-8A artifacts, zero CDN, zero path leaks."""
    tmp_html = generate_dashboard(
        repo_root=PROJECT_ROOT,
        out_html=tmp_path / "dashboard.html",
        embed_images=False,
        pytest_passed_count=73,
    )
    assert tmp_html.exists() and tmp_html.stat().st_size > 30_000

    prod_html_path = PROJECT_ROOT / "outputs" / "dashboard.html"
    assert prod_html_path.exists()
    html_text = prod_html_path.read_text(encoding="utf-8")

    _assert_no_path_leaks(html_text, "outputs/dashboard.html")
    assert EXT_ASSET_RE.search(html_text) is None, "Offline dashboard must not reference external http(s) scripts/CSS"

    required_tokens = [
        "TP5552",
        "pareto_frontier_domestic_smt.png",
        "post_layout_parasitic_bode.png",
        "adc_kickback_settling.png",
        "mutation_recall_chart.png",
        "24 / 24",
        "40 料号",
        "onboard_custom_part",
        "back_annotate_pcb_parasitics",
        "diagnose_bench_measurements",
        "design_adc_kickback_filter",
    ]
    for tok in required_tokens:
        assert tok in html_text, f"Missing Phase 6B-8A token in outputs/dashboard.html: {tok!r}"

    m_tools = re.search(r"(\d+)\s*工具", html_text)
    assert m_tools is not None and int(m_tools.group(1)) >= 12, "Expected >= 12 MCP tools in outputs/dashboard.html"
    m_pass = re.search(r"(\d+)\s*/\s*(\d+)\s*PASS", html_text)
    assert m_pass is not None and int(m_pass.group(1)) >= 73 and m_pass.group(1) == m_pass.group(2)

    # Verify every <img src="..."> in outputs/dashboard.html resolves to an existing file
    imgs = [s for s in IMG_SRC_RE.findall(html_text) if not s.startswith("data:")]
    assert len(imgs) >= 10
    for src in imgs:
        resolved = (prod_html_path.parent / src).resolve()
        assert resolved.exists(), f"Broken image link in dashboard.html: {src!r} -> {resolved}"


def test_acceptance_and_readme_phase8a_completeness_and_links() -> None:
    """Verify ACCEPTANCE.md (14+ targets & 6+ cases) and README.md (hashtag + Phase 8A+ metrics) have valid links."""
    acc_path = PROJECT_ROOT / "ACCEPTANCE.md"
    readme_path = PROJECT_ROOT / "README.md"

    acc_text = acc_path.read_text(encoding="utf-8")
    readme_text = readme_path.read_text(encoding="utf-8")

    _assert_md_links_exist(acc_path)
    _assert_md_links_exist(readme_path)

    # ACCEPTANCE.md checks
    for i in range(1, 7):
        assert f"案例 {i}：" in acc_text, f"ACCEPTANCE.md missing runnable 案例 {i}"
    for tok in [
        "test_v3_phase8a_mutation_and_dashboard.py",
        "24/24",
        "outputs/mutation_recall_chart.png",
        "outputs/post_layout_parasitic_bode.png",
        "outputs/adc_kickback_settling.png",
        "outputs/pareto_frontier_domestic_smt.png",
    ]:
        assert tok in acc_text, f"ACCEPTANCE.md missing token: {tok!r}"
    m_acc_tools = re.search(r"(\d+)\s*个[^\n]*工具", acc_text)
    assert m_acc_tools is not None and int(m_acc_tools.group(1)) >= 12

    # README.md checks
    first_line = readme_text.splitlines()[0].strip()
    assert first_line == "#嘉立创EDA AI生态热身赛", f"README.md line 1 altered: {first_line!r}"
    for tok in [
        "40 颗",
        "24/24",
        "outputs/mutation_recall_chart.png",
        "outputs/post_layout_parasitic_bode.png",
        "outputs/adc_kickback_settling.png",
        "outputs/pareto_frontier_domestic_smt.png",
    ]:
        assert tok in readme_text, f"README.md missing token: {tok!r}"
    m_rd_tests = re.search(r"(\d+)\s*项", readme_text)
    assert m_rd_tests is not None and int(m_rd_tests.group(1)) >= 73
    m_rd_tools = re.search(r"(\d+)\s*个[^\n]*MCP", readme_text)
    assert m_rd_tools is not None and int(m_rd_tools.group(1)) >= 12
