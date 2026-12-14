"""Phase 11E (S4 + S5 + S7) regression suite: Confidence Layer, 3-Min Offline Golden Demo & v3.0.0 Freeze.

Verifies:
  1. `python -m engine.afe_demo golden` runs offline in << 180s, emits self-contained
     `golden_demo_report.html` + valid `decisions.jsonl` + explicit `REPLAY_RECORDED_SESSION`.
  2. S4 confidence layer enforces valid `evidence_type` & `confidence_tier`, downgrades domestic
     behavioral proxies (`GS8552`/`TP5552`), and mandates `bench_verification_required` items.
  3. S4 missing-boundary guard outputs deterministic `clarification_checklist` & blocks blind synthesis.
  4. S7 subtraction: `outputs/dashboard.html` embeds strictly 3 killer comparison charts, zero CDN,
     v3.0.0 branding, and zero local path leaks.
  5. S7 documentation unification: `README.md` line 1 hashtag, Known Limitations section, <=3 hero
     propositions, zero `AFE-Pilot v2.0` title remnants, honest `COMPATIBILITY.md` PENDING rows,
     `requirements-lock.txt` pins, and 0 broken relative Markdown links.
  6. Frozen 14 MCP tools (7-vendor 0 Error / 0 Warning, S4 `confidence_envelope` attached),
     40 frozen whitelist parts, byte-immutable memory, and 0 local absolute path leaks.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys

from engine.afe_demo import DEFAULT_GOLDEN_HTML, DEFAULT_RECORDING_PATH
from engine.calc_afe import DEFAULT_PARTS_PATH, PROJECT_ROOT, load_parts_catalog
from engine.confidence_layer import (
    CONFIDENCE_TIERS,
    EVIDENCE_TYPES,
    build_bench_verification_manifest,
    build_claim,
    build_confidence_envelope,
    evaluate_spec_completeness,
    validate_claim_annotation,
)
from engine.dashboard_gen import CORE_KILLER_CHARTS, DEFAULT_OUTPUT_HTML, generate_dashboard
from engine.decision_ledger import validate_decision_ledger
from engine.mcp_schema_linter import lint_mcp_tool_schemas
from engine.mcp_server import handle_jsonrpc_message, list_tool_descriptors
from engine.memory_store import DEFAULT_MEMORY_PATH
from engine.spec_parser import parse_fuzzy_requirement

LEAK_PATTERNS = (
    re.compile(r"[A-Za-z]:[/\\]+Users[/\\]", re.IGNORECASE),
    re.compile(r"[A-Za-z]:[/\\]+ProgramData[/\\]", re.IGNORECASE),
    re.compile("file:" + "///", re.IGNORECASE),
)
EXT_CDN_RE = re.compile(r"""<(?:script|link)\b[^>]*(?:src|href)\s*=\s*["']https?://""", re.IGNORECASE)
IMG_SRC_RE = re.compile(r"""<img[^>]+src=["']([^"']+)["']""", re.IGNORECASE)
MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)\)")

PHASE11E_FILES = (
    PROJECT_ROOT / "engine" / "confidence_layer.py",
    PROJECT_ROOT / "engine" / "afe_demo.py",
    PROJECT_ROOT / "engine" / "spec_parser.py",
    PROJECT_ROOT / "engine" / "mcp_server.py",
    PROJECT_ROOT / "engine" / "dashboard_gen.py",
    DEFAULT_RECORDING_PATH,
    DEFAULT_GOLDEN_HTML,
    DEFAULT_OUTPUT_HTML,
    PROJECT_ROOT / "requirements-lock.txt",
    PROJECT_ROOT / "README.md",
    PROJECT_ROOT / "ACCEPTANCE.md",
    PROJECT_ROOT / "SKILL.md",
    PROJECT_ROOT / "AGENTS.md",
    PROJECT_ROOT / "docs" / "DEMO_SCRIPT.md",
    PROJECT_ROOT / "COMPATIBILITY.md",
    Path(__file__).resolve(),
)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _assert_no_leaks(text: str, label: str) -> None:
    for pat in LEAK_PATTERNS:
        m = pat.search(text)
        assert m is None, f"Local absolute path leak in {label}: {m.group(0)!r}"


def test_golden_demo_cli_offline_under_3min_and_replay_disclosure(tmp_path: Path) -> None:
    """Run `python -m engine.afe_demo golden` into tmp_path and verify < 180s, HTML, ledger & REPLAY badge."""
    out_dir = tmp_path / "golden_out"
    proc = subprocess.run(
        [sys.executable, "-m", "engine.afe_demo", "golden", "--output-dir", str(out_dir), "--json"],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert proc.returncode == 0, f"Golden Demo CLI failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"

    # Extract JSON payload (ignoring any preceding [MC-OPT] stdout lines)
    j_start = proc.stdout.find("{")
    assert j_start >= 0
    payload = json.loads(proc.stdout[j_start:])
    assert payload["status"] == "PASS"
    assert payload["within_180s_budget"] is True
    assert payload["duration_s"] < 180.0
    assert payload["eda_execution_mode"] == "REPLAY_RECORDED_SESSION"
    assert payload["cli_session_replay"]["sha256_verified"] is True
    assert payload["native_closed_loop"]["semantic_netlist_diff"]["diff_pass"] is True
    assert payload["capacitive_stability"]["before_pm_deg"] < 30.0
    assert payload["capacitive_stability"]["after_pm_deg"] >= 50.0

    # Verify generated files in tmp_path
    html_p = out_dir / "golden_demo_report.html"
    ledger_p = out_dir / "decisions.jsonl"
    assert html_p.exists() and html_p.stat().st_size > 20_000
    assert ledger_p.exists()

    lval = validate_decision_ledger(ledger_p)
    assert lval["valid"] is True
    assert lval["pass_count"] >= 2 and lval["rejected_count"] >= 1

    html_txt = html_p.read_text(encoding="utf-8")
    assert "REPLAY_RECORDED_SESSION" in html_txt
    assert "data:image/png;base64," in html_txt
    assert "bench_verification_required" in html_txt
    assert EXT_CDN_RE.search(html_txt) is None
    _assert_no_leaks(html_txt, "tmp golden_demo_report.html")

    # Verify committed default deliverable exists & is clean
    assert DEFAULT_GOLDEN_HTML.exists() and DEFAULT_GOLDEN_HTML.stat().st_size > 20_000
    prod_html = DEFAULT_GOLDEN_HTML.read_text(encoding="utf-8")
    assert "REPLAY_RECORDED_SESSION" in prod_html
    _assert_no_leaks(prod_html, "outputs/golden_demo_report.html")


def test_s4_confidence_layer_tags_proxy_degradation_and_bench_required() -> None:
    """Verify S4 taxonomy validation, forced domestic proxy downgrade, and mandatory bench checklist."""
    c_mcp = build_claim("C1", "MCP6002 PM=60.4deg", evidence_type="simulation", opamp="MCP6002")
    assert validate_claim_annotation(c_mcp)["valid"] is True
    assert c_mcp["evidence_type"] in EVIDENCE_TYPES
    assert c_mcp["confidence_tier"] == "verified_physics"

    # Domestic proxy op-amp MUST downgrade even if caller optimistically passed verified_physics
    c_gs = build_claim(
        "C2", "GS8552 stability sim", evidence_type="simulation", confidence_tier="verified_physics", opamp="GS8552"
    )
    assert validate_claim_annotation(c_gs)["valid"] is True
    assert c_gs["confidence_tier"] == "proxy_degraded_confidence"

    # Invalid taxonomy rejected by validator
    bad = validate_claim_annotation({"statement": "x", "evidence_type": "magic", "confidence_tier": "trust_me"})
    assert bad["valid"] is False and len(bad["errors"]) == 2

    # Software-unverifiable physical items ALWAYS carry bench_verification_required
    manifest = build_bench_verification_manifest(opamp="TP5552")
    ids = {m["item_id"] for m in manifest}
    assert "PCB_THERMAL_RISE_AND_AIRFLOW_DRIFT" in ids
    assert "SILICON_1F_FLICKER_NOISE_AND_EMI_FLOOR" in ids
    assert "SOLDER_FLUX_LEAKAGE_PARASITICS_AND_2PT_CAL" in ids
    assert "PROXY_SILICON_VERIFICATION_TP5552" in ids
    assert all(m["confidence_tier"] == "bench_verification_required" for m in manifest)

    env = build_confidence_envelope(evidence_type="simulation", opamp="TP5552")
    assert env["confidence_tier"] == "proxy_degraded_confidence"
    assert env["confidence_tier"] in CONFIDENCE_TIERS
    assert len(env["bench_verification_required"]) >= 4


def test_s4_missing_parameters_emit_blocking_clarification_checklist() -> None:
    """Under-specified requirements must deterministically emit clarification_checklist and block blind synthesis."""
    res_bad = parse_fuzzy_requirement("帮我设计一个低噪声信号放大器", strict_completeness=True)
    assert res_bad["blocking_for_synthesis"] is True
    assert res_bad["resolved_spec"] is None
    missing = set(res_bad["missing_critical_fields"])
    assert {"vcc_v", "vin_pp_v", "target_fc_hz", "sensor_or_source_impedance"}.issubset(missing)
    assert len(res_bad["clarification_checklist"]) >= 4
    assert all(item["blocking"] is True for item in res_bad["clarification_checklist"])

    # Complete requirement unblocks synthesis cleanly
    res_ok = parse_fuzzy_requirement(
        "5V 单电源供电，源内阻 1kΩ 传感器输入 84mVpp，放大 50倍，1kHz 低通截止频率",
        strict_completeness=True,
    )
    assert res_ok["blocking_for_synthesis"] is False
    assert res_ok["resolved_spec"] is not None
    assert res_ok["clarification_checklist"] == []

    # Direct completeness check on dict spec missing vcc_v
    chk = evaluate_spec_completeness({"vin_pp_v": 0.05, "target_fc_hz": 1000.0})
    assert chk["blocking_for_synthesis"] is True
    assert "vcc_v" in chk["missing_critical_fields"]


def test_s7_dashboard_strictly_three_killer_charts_zero_cdn_zero_leaks(tmp_path: Path) -> None:
    """Verify `outputs/dashboard.html` strictly embeds the 3 killer charts with v3.0.0 branding & 0 leaks."""
    tmp_html = generate_dashboard(out_html=tmp_path / "dash_v3.html", embed_images=False, pytest_passed_count=128)
    assert tmp_html.exists()
    html_text = DEFAULT_OUTPUT_HTML.read_text(encoding="utf-8")

    _assert_no_leaks(html_text, "outputs/dashboard.html")
    assert EXT_CDN_RE.search(html_text) is None
    assert "AFE-Pilot v3.0.0" in html_text
    assert "AFE-Pilot v2.0" not in html_text

    imgs = [s for s in IMG_SRC_RE.findall(html_text) if s and not s.startswith("data:")]
    expected_names = [row[0] for row in CORE_KILLER_CHARTS]
    assert len(imgs) == 3, f"Dashboard must have strictly 3 core charts, got {imgs}"
    assert imgs == expected_names
    for src in imgs:
        p = (DEFAULT_OUTPUT_HTML.parent / src).resolve()
        assert p.exists() and p.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


def test_s7_readme_known_limitations_v3_unification_and_lockfile() -> None:
    """Verify v3.0.0 unification across docs, README Known Limitations & 3 hero props, and requirements-lock.txt."""
    readme_p = PROJECT_ROOT / "README.md"
    acc_p = PROJECT_ROOT / "ACCEPTANCE.md"
    skill_p = PROJECT_ROOT / "SKILL.md"
    agents_p = PROJECT_ROOT / "AGENTS.md"
    compat_p = PROJECT_ROOT / "COMPATIBILITY.md"
    lock_p = PROJECT_ROOT / "requirements-lock.txt"

    readme_txt = readme_p.read_text(encoding="utf-8")
    assert readme_txt.splitlines()[0].strip() == "#嘉立创EDA AI生态热身赛"
    assert "已知局限与工程边界" in readme_txt
    assert "三大核心工程主张" in readme_txt
    assert re.search(r"python(?:\.exe)?\s+-m\s+engine\.afe_demo\s+golden", readme_txt) is not None

    # Zero `AFE-Pilot v2.0` title/branding remnants across unified v3.0.0 docs
    for md_p in (readme_p, acc_p, skill_p, agents_p, compat_p):
        txt = md_p.read_text(encoding="utf-8")
        assert "AFE-Pilot v3.0.0" in txt, f"{md_p.name} not updated to AFE-Pilot v3.0.0"
        assert "AFE-Pilot v2.0" not in txt, f"{md_p.name} still contains stale 'AFE-Pilot v2.0'"
        _assert_no_leaks(txt, md_p.name)
        for target in MD_LINK_RE.findall(txt):
            if target.startswith(("http://", "https://", "mailto:", "#")):
                continue
            clean = target.split("#", 1)[0]
            resolved = (md_p.parent / clean).resolve()
            assert resolved.exists(), f"Broken link in {md_p.name}: {target!r} -> {resolved}"

    # COMPATIBILITY.md anti-fabrication preserved
    compat_txt = compat_p.read_text(encoding="utf-8")
    assert compat_txt.count("PENDING (待实测)") >= 4
    assert "bench_google_gemini-pro-antigravity_20261209_190813.json" in compat_txt

    # requirements-lock.txt pins Python 3.11.9, ngspice-47, JLCEDA Pro 4.1.126 and core wheels
    lock_txt = lock_p.read_text(encoding="utf-8")
    for tok in ("3.11.9", "ngspice-47", "4.1.126", "numpy==", "scipy==", "matplotlib==", "pytest=="):
        assert tok in lock_txt, f"Missing lockfile token: {tok!r}"


def test_v3_final_freeze_14_mcp_tools_40_parts_and_zero_leaks(tmp_path: Path) -> None:
    """Verify 14 frozen MCP tools (0 Schema errors), S4 MCP envelope, 40 frozen parts, and 0 path leaks."""
    mem_before = _sha256(DEFAULT_MEMORY_PATH)
    wl_before = _sha256(DEFAULT_PARTS_PATH)

    # 1. Frozen 40 whitelist parts
    cat = load_parts_catalog(DEFAULT_PARTS_PATH)
    total_parts = sum(len(v) for v in (cat.get("jlc_whitelist") or {}).values() if isinstance(v, dict))
    assert total_parts == 40

    # 2. Frozen 14 MCP tools & 7-vendor 0 Error / 0 Warning
    descs = list_tool_descriptors()
    assert len(descs) == 14
    lint_rep = lint_mcp_tool_schemas(descs, enforce_frozen_count=14)
    assert lint_rep["error_count"] == 0 and lint_rep["warning_count"] == 0

    # 3. MCP #2 returns S4 clarification_checklist & confidence_envelope cleanly
    r2 = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 201,
            "method": "tools/call",
            "params": {"name": "parse_afe_spec", "arguments": {"requirement_text": "设计一个放大器"}},
        }
    )
    assert r2 is not None and "error" not in r2
    d2 = json.loads(r2["result"]["content"][0]["text"])
    assert d2["blocking_for_synthesis"] is True
    assert len(d2["clarification_checklist"]) >= 4
    assert d2["confidence_envelope"]["evidence_type"] == "rule_check"

    # 4. Zero local absolute path leaks across all Phase 11E files & byte-immutable state
    for fp in PHASE11E_FILES:
        _assert_no_leaks(fp.read_text(encoding="utf-8"), fp.name)
    assert _sha256(DEFAULT_MEMORY_PATH) == mem_before
    assert _sha256(DEFAULT_PARTS_PATH) == wl_before
