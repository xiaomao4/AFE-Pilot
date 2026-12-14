"""Phase 5A regression tests: Offline HTML Dashboard, Final README, COMPATIBILITY.md & Demo Script."""

from __future__ import annotations

import json
from pathlib import Path
import re

from engine.dashboard_gen import DEFAULT_OUTPUT_HTML, PROJECT_ROOT, generate_dashboard
from tests.run_benchmark_case import DEFAULT_COMPATIBILITY_MD, render_compatibility_markdown

ABS_LEAK_PATTERNS = [
    re.compile(r"[A-Za-z]:[\\/]+Users[\\/]", re.IGNORECASE),
    re.compile(r"file:///", re.IGNORECASE),
]


def _assert_no_local_abs_leaks(text: str, label: str) -> None:
    for pat in ABS_LEAK_PATTERNS:
        m = pat.search(text)
        assert m is None, f"Local absolute path leak in {label}: matched {m.group(0)!r}"


def test_dashboard_gen_offline_html_metrics_assets_and_sanitization(tmp_path: Path) -> None:
    """Verify `outputs/dashboard.html` is zero-CDN, leak-free, data-accurate, and all relative PNGs exist."""
    # 1. Regenerate to tmp_path and check default repo dashboard
    tmp_html = generate_dashboard(out_html=tmp_path / "dashboard.html", embed_images=False)
    assert tmp_html.exists() and tmp_html.stat().st_size > 12000
    assert DEFAULT_OUTPUT_HTML.exists() and DEFAULT_OUTPUT_HTML.stat().st_size > 12000

    html_text = DEFAULT_OUTPUT_HTML.read_text(encoding="utf-8")

    # Zero external CDN scripts/stylesheets (must work 100% offline)
    assert re.search(r'<script[^>]+src=["\']https?://', html_text, re.IGNORECASE) is None
    assert re.search(r'<link[^>]+href=["\']https?://', html_text, re.IGNORECASE) is None

    # Zero local absolute path leaks
    _assert_no_local_abs_leaks(html_text, "outputs/dashboard.html")

    # Key real v3.0.0 metrics & 3 core killer charts must be present
    for token in [
        "MCP6002",
        "OPA2376",
        "0xC0E3",
        "0.010%",
        "96.0%",
        "100/100",
        "TP_VOUT",
        "audit_before_after.png",
        "precision_error_budget_chart.png",
        "s2_stability_r_iso_comparison.png",
        "PENDING",
    ]:
        assert token in html_text, f"Expected real metric/token {token!r} missing from dashboard.html"

    # S7 subtraction: strictly 3 core killer <img src="..."> elements, each resolving to a valid PNG
    img_srcs = [s for s in re.findall(r'<img[^>]+src="([^"]*)"', html_text) if s]
    assert len(img_srcs) == 3, f"Expected 3 killer charts in v3.0.0 dashboard, got {len(img_srcs)}: {img_srcs}"
    for src in img_srcs:
        assert not src.startswith("http"), f"Dashboard image should be local relative, got {src}"
        resolved = (DEFAULT_OUTPUT_HTML.parent / src).resolve()
        assert resolved.exists(), f"Broken dashboard image link: {src} -> {resolved}"
        assert resolved.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"

    # 2. Verify optional --embed-images standalone mode encodes base64 PNGs cleanly
    emb_html = generate_dashboard(out_html=tmp_path / "standalone_dashboard.html", embed_images=True)
    emb_text = emb_html.read_text(encoding="utf-8")
    assert "data:image/png;base64," in emb_text
    _assert_no_local_abs_leaks(emb_text, "standalone_dashboard.html")


def test_readme_first_line_links_images_and_no_absolute_path_leak() -> None:
    """Verify final v2.0 README.md preserves contest tag, has zero dead links, and zero local path leaks."""
    readme_path = PROJECT_ROOT / "README.md"
    assert readme_path.exists()
    content = readme_path.read_text(encoding="utf-8")
    lines = content.splitlines()

    # Mandatory contest hashtag on line 1
    assert lines[0].strip() == "#嘉立创EDA AI生态热身赛"

    # Zero local absolute path leaks
    _assert_no_local_abs_leaks(content, "README.md")

    # Key v2.0 showcase images must be featured
    assert "outputs/audit_before_after.png" in content
    assert "outputs/pareto_frontier.png" in content
    assert "outputs/dashboard.html" in content
    assert "COMPATIBILITY.md" in content
    assert "docs/DEMO_SCRIPT.md" in content

    # Every Markdown relative link / image target must exist in repo
    raw_targets = re.findall(r"!?\[[^\]]*\]\(([^)\s]+)\)", content)
    local_targets = [
        t.split("#", 1)[0]
        for t in raw_targets
        if not t.startswith(("http://", "https://", "mailto:", "#"))
    ]
    assert len(local_targets) >= 12
    for rel in local_targets:
        target_path = (PROJECT_ROOT / rel).resolve()
        assert target_path.exists(), f"Broken relative link in README.md: {rel}"


def test_compatibility_md_anti_fabrication_and_demo_script(tmp_path: Path) -> None:
    """Verify COMPATIBILITY.md honesty/anti-fabrication logic and docs/DEMO_SCRIPT.md completeness."""
    assert DEFAULT_COMPATIBILITY_MD.exists()
    compat_text = DEFAULT_COMPATIBILITY_MD.read_text(encoding="utf-8")
    _assert_no_local_abs_leaks(compat_text, "COMPATIBILITY.md")

    # Must cite real Google benchmark JSON evidence and mark untested vendors as PENDING
    assert "bench_google_gemini-pro-antigravity_20261209_190813.json" in compat_text
    assert "PENDING (待实测)" in compat_text
    assert "v2_showcase" in compat_text
    assert "--sync-compatibility-md" in compat_text

    # Anti-fabrication test 1: empty benchmark dir -> ZERO fabricated PASS rows, all 5 vendors PENDING
    empty_md = render_compatibility_markdown(tmp_path / "empty_bench", repo_root=tmp_path)
    assert "| **PASS** |" not in empty_md
    assert empty_md.count("| `PENDING (待实测)` |") == 5

    # Anti-fabrication test 2: adding 1 real v2_showcase JSON populates exactly 1 PASS row & 4 PENDING
    one_dir = tmp_path / "one_bench"
    one_dir.mkdir(parents=True, exist_ok=True)
    sample_log = {
        "benchmark_version": "2.0.0",
        "suite": "v2_showcase",
        "vendor": "Anthropic",
        "model": "Claude-Sonnet-4",
        "overall_status": "PASS",
        "metrics": {
            "iterations": 1,
            "pareto_recommended_opamp": "MCP6002",
            "pareto_recommended_bom_cny": 2.14,
            "pareto_recommended_yield_pct": 96.0,
            "calibrated_max_err_pct": 0.01028,
            "audit_defects_before": 14,
            "audit_defects_after": 0,
            "audit_red_team_score": 100,
            "audit_format_validate_ok": True,
            "pareto_duration_s": 5.2,
            "audit_duration_s": 7.8,
            "total_duration_s": 13.0,
        },
    }
    (one_dir / "bench_anthropic_claude-sonnet-4_v2_20261210_200000.json").write_text(
        json.dumps(sample_log, indent=2), encoding="utf-8"
    )
    one_md = render_compatibility_markdown(one_dir, repo_root=tmp_path)
    assert "| **Anthropic** |" in one_md
    assert "| **PASS** |" in one_md
    assert one_md.count("| `PENDING (待实测)` |") == 4

    # Verify docs/DEMO_SCRIPT.md exists and covers all 4 timeline segments
    demo_script = PROJECT_ROOT / "docs" / "DEMO_SCRIPT.md"
    assert demo_script.exists()
    demo_text = demo_script.read_text(encoding="utf-8")
    _assert_no_local_abs_leaks(demo_text, "docs/DEMO_SCRIPT.md")
    for seg in ["0:00", "0:25", "1:05", "1:50", "outputs/dashboard.html", "COMPATIBILITY.md"]:
        assert seg in demo_text, f"Expected segment/asset {seg!r} missing from docs/DEMO_SCRIPT.md"
