"""End-to-end regression tests for AFE-Pilot v2.0 Phase 10A:
  1. Ecosystem Doctor (`engine/afe_doctor.py`): Python/deps/ngspice/optional lceda-pro graceful degrade
     + live stdio subprocess handshake verifying all 14 frozen MCP tools.
  2. Multi-client MCP config generator: Claude Desktop, Cursor, Cline, Cherry Studio, Antigravity
     (verified in isolated `tmp_path`, both portable sanitized and local executable modes).
  3. Cross-vendor JSON Schema Linter (`engine/mcp_schema_linter.py`): 0 ERROR across all 14 frozen
     tools and all 7 vendor ecosystems (Gemini, Claude, OpenAI, DeepSeek, Qwen, Kimi, GLM/Doubao).
  4. 7-Vendor Zero-Quota Preflight (`tests/run_benchmark_case.py --dry-run-prompt --budget-check`)
     & `CircuitBreakerGuard` hard abort tests (zero network, zero fake benchmark JSON written).
  5. Strict zero local absolute path leak scan + zero pollution of formal memory/whitelist/COMPATIBILITY.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys

import pytest

from engine.afe_doctor import generate_client_configs, run_doctor
from engine.calc_afe import DEFAULT_PARTS_PATH, PROJECT_ROOT
from engine.mcp_schema_linter import (
    DEFAULT_SCHEMA_REPORT_JSON,
    FROZEN_TOOL_COUNT,
    export_vendor_tool_schemas,
    lint_mcp_tool_schemas,
)
from engine.mcp_server import list_tool_descriptors
from engine.memory_store import DEFAULT_MEMORY_PATH
from tests.run_benchmark_case import (
    BENCHMARK_VENDOR_PROFILES,
    DEFAULT_BENCHMARKS_DIR,
    DEFAULT_COMPATIBILITY_MD,
    CircuitBreakerGuard,
    CircuitBreakerTripped,
    build_zero_quota_preflight,
)

LEAK_PATTERNS = [
    re.compile(r"[A-Za-z]:[/\\]Users[/\\]", re.IGNORECASE),
    re.compile(r"[A-Za-z]:[/\\]ProgramData[/\\]", re.IGNORECASE),
    re.compile("file:" + "///", re.IGNORECASE),
]


def _assert_no_path_leaks(text: str, label: str) -> None:
    for pat in LEAK_PATTERNS:
        m = pat.search(text)
        assert m is None, f"Local absolute path leak in {label}: {m.group(0)!r}"


def test_afe_doctor_health_check_and_real_mcp_14_tool_handshake() -> None:
    """Verify live `afe_doctor` checks Python/deps/ngspice/JLCEDA + live 14-tool stdio MCP handshake."""
    rep = run_doctor(timeout_s=15.0)
    assert rep["overall_status"] in ("PASS", "PASS_OFFLINE_ONLY")
    chks = rep["checks"]
    assert chks["python_and_deps"]["status"] == "PASS"
    assert chks["ngspice"]["status"] == "PASS"
    assert "ngspice" in str(chks["ngspice"]["version"]).lower()
    assert chks["jlceda_cli"]["status"] in ("PASS", "WARN")

    mcp = chks["mcp_stdio_handshake"]
    assert mcp["status"] == "PASS"
    assert mcp["tool_count"] == FROZEN_TOOL_COUNT == 14
    assert mcp["schema_lint_status"] == "PASS"
    assert mcp["schema_lint_errors"] == 0
    assert mcp["latency_ms"] < 10_000.0

    # Verify graceful degradation when JLCEDA Pro CLI is absent
    rep_offline = run_doctor(timeout_s=15.0, force_missing_eda=True)
    assert rep_offline["overall_status"] == "PASS_OFFLINE_ONLY"
    assert rep_offline["checks"]["jlceda_cli"]["status"] == "WARN"
    assert "离线" in rep_offline["checks"]["jlceda_cli"]["message"]

    # JSON output must contain zero local user paths
    _assert_no_path_leaks(json.dumps(rep, ensure_ascii=False), "afe_doctor JSON report")


def test_afe_doctor_generates_5_client_configs_isolated_and_sanitized(tmp_path: Path) -> None:
    """Verify all 5 mainstream MCP client configs generate cleanly in `tmp_path` (portable & local modes)."""
    expected_clients = {
        "claude_desktop": "claude_desktop_config.json",
        "cursor": "cursor_mcp.json",
        "cline": "cline_mcp_settings.json",
        "cherry_studio": "cherry_studio_mcp.json",
        "antigravity": "antigravity_mcp_config.json",
    }

    # 1. Portable placeholder mode -> strictly 0 local absolute path leaks
    port_dir = tmp_path / "portable_configs"
    idx_port = generate_client_configs(port_dir, portable_placeholders=True)
    assert idx_port["tool_count_frozen"] == 14
    assert set(idx_port["clients"].keys()) == set(expected_clients.keys())
    for ckey, fname in expected_clients.items():
        fp = port_dir / fname
        assert fp.exists(), f"Missing generated config {fname}"
        raw = fp.read_text(encoding="utf-8")
        _assert_no_path_leaks(raw, f"portable/{fname}")
        data = json.loads(raw)
        srv = data["mcpServers"]["afe-pilot"]
        assert srv["args"] == ["-m", "engine.mcp_server"]
        assert "<PROJECT_ROOT>" in srv["command"]
        if ckey == "cherry_studio":
            assert srv["type"] == "stdio"
        if ckey == "cline":
            assert "query_engineering_memory" in srv["autoApprove"]

    # 2. Local ready-to-use mode -> populates actual executable & project root
    local_dir = tmp_path / "local_configs"
    generate_client_configs(local_dir, portable_placeholders=False)
    for fname in expected_clients.values():
        data = json.loads((local_dir / fname).read_text(encoding="utf-8"))
        srv = data["mcpServers"]["afe-pilot"]
        assert Path(srv["command"]).exists()
        assert Path(srv["cwd"]).resolve() == PROJECT_ROOT.resolve()


def test_mcp_schema_linter_14_tools_zero_errors_across_all_vendors() -> None:
    """Audit all 14 frozen MCP tools across 7 vendor ecosystems and verify negative defect detection."""
    tools = list_tool_descriptors()
    assert len(tools) == 14

    rep = lint_mcp_tool_schemas(tools, enforce_frozen_count=14)
    assert rep["status"] == "PASS"
    assert rep["tool_count"] == 14
    assert rep["frozen_tool_count_ok"] is True
    assert rep["error_count"] == 0
    assert rep["warning_count"] == 0
    assert len(rep["vendor_compatibility_matrix"]) == 7
    for vkey, vinfo in rep["vendor_compatibility_matrix"].items():
        assert vinfo["compatible"] is True, f"Vendor {vkey} failed compatibility: {vinfo}"
        assert vinfo["tool_count"] == 14

    # Verify Gemini export cleanly strips additionalProperties recursively
    gemini_tools = export_vendor_tool_schemas(tools, "google_gemini")
    assert '"additionalProperties"' not in json.dumps(gemini_tools)

    # Negative check: linter MUST catch bare object, missing items, combinator, and bad required
    bad_tool = [
        {
            "name": "broken_tool",
            "description": "",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "bare_obj": {"type": "object", "description": "bare"},
                    "bad_arr": {"type": "array", "description": "no items"},
                    "bad_union": {"anyOf": [{"type": "string"}, {"type": "number"}], "description": "union"},
                },
                "required": ["missing_key"],
            },
        }
    ]
    bad_rep = lint_mcp_tool_schemas(bad_tool, enforce_frozen_count=14)
    assert bad_rep["status"] == "FAIL"
    bad_rules = {f["rule_id"] for f in bad_rep["findings"] if f["severity"] == "ERROR"}
    for expected_rule in (
        "TOOL_COUNT_FROZEN_14",
        "EMPTY_DESCRIPTION",
        "BARE_OBJECT_NO_PROPERTIES",
        "ARRAY_MISSING_ITEMS",
        "UNSUPPORTED_COMBINATOR",
        "REQUIRED_NOT_IN_PROPERTIES",
    ):
        assert expected_rule in bad_rules

    # Committed audit report exists and leaks zero paths
    assert DEFAULT_SCHEMA_REPORT_JSON.exists()
    _assert_no_path_leaks(DEFAULT_SCHEMA_REPORT_JSON.read_text(encoding="utf-8"), "outputs/mcp_schema_audit_report.json")


def test_benchmark_7_vendor_dry_run_prompt_budget_and_circuit_breaker(tmp_path: Path) -> None:
    """Verify `--dry-run-prompt --budget-check --vendor all` uses 0 network, writes 0 fake logs, and checks fuse."""
    before_logs = sorted(p.name for p in DEFAULT_BENCHMARKS_DIR.glob("bench_*.json")) if DEFAULT_BENCHMARKS_DIR.exists() else []

    proc = subprocess.run(
        [
            sys.executable,
            "tests/run_benchmark_case.py",
            "--dry-run-prompt",
            "--budget-check",
            "--vendor",
            "all",
            "--suite",
            "v2_showcase",
            "--max-tool-rounds",
            "6",
            "--call-timeout-s",
            "60",
            "--output-dir",
            str(tmp_path / "bench_out"),
        ],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"Dry-run preflight failed:\n{proc.stdout}\n{proc.stderr}"
    data = json.loads(proc.stdout)
    assert data["mode"] == "zero_quota_dry_run_preflight"
    assert data["network_calls_made"] == 0
    assert data["benchmark_logs_written"] == 0
    assert data["overall_status"] == "PASS"
    assert data["safety_limits"]["max_tool_rounds"] == 6
    assert data["mcp_tools_summary"]["frozen_tool_count"] == 14
    assert len(data["vendors"]) == len(BENCHMARK_VENDOR_PROFILES) == 7
    assert all(v["preflight_status"] == "PASS" and v["within_budget"] for v in data["vendors"])

    # Strictly zero fake logs written either in tmp_path or repo outputs/benchmarks
    assert not (tmp_path / "bench_out").exists()
    after_logs = sorted(p.name for p in DEFAULT_BENCHMARKS_DIR.glob("bench_*.json")) if DEFAULT_BENCHMARKS_DIR.exists() else []
    assert before_logs == after_logs

    # Direct unit test of CircuitBreakerGuard hard fuses
    guard = CircuitBreakerGuard(max_tool_rounds=2, call_timeout_s=10.0, max_input_tokens=8000)
    guard.check_round(round_input_tokens=4000, elapsed_s=1.5)
    guard.check_round(round_input_tokens=4500, elapsed_s=2.0)
    with pytest.raises(CircuitBreakerTripped) as exc_rounds:
        guard.check_round(round_input_tokens=4500, elapsed_s=1.0)
    assert exc_rounds.value.code == "BUDGET_ABORT_MAX_ROUNDS"

    guard_tok = CircuitBreakerGuard(max_tool_rounds=6, call_timeout_s=10.0, max_input_tokens=5000)
    with pytest.raises(CircuitBreakerTripped) as exc_tok:
        guard_tok.check_round(round_input_tokens=6200, elapsed_s=0.5)
    assert exc_tok.value.code == "BUDGET_ABORT_INPUT_TOKENS"

    guard_time = CircuitBreakerGuard(max_tool_rounds=6, call_timeout_s=5.0, max_input_tokens=32000)
    with pytest.raises(CircuitBreakerTripped) as exc_time:
        guard_time.check_round(round_input_tokens=2000, elapsed_s=6.2)
    assert exc_time.value.code == "BUDGET_ABORT_TIMEOUT"


def test_phase10a_zero_path_leaks_and_zero_memory_whitelist_pollution() -> None:
    """Scan all Phase 10A files for local absolute paths and confirm formal memory/whitelist/COMPATIBILITY unchanged."""
    mem_before = hashlib.sha256(DEFAULT_MEMORY_PATH.read_bytes()).hexdigest()
    wl_before = hashlib.sha256(DEFAULT_PARTS_PATH.read_bytes()).hexdigest()
    compat_before = hashlib.sha256(DEFAULT_COMPATIBILITY_MD.read_bytes()).hexdigest()

    # Exercise preflight API directly to confirm zero side effects
    res = build_zero_quota_preflight(vendor="google", max_tool_rounds=6)
    assert res["overall_status"] == "PASS"

    scan_files = [
        "engine/afe_doctor.py",
        "engine/mcp_schema_linter.py",
        "engine/mcp_server.py",
        "outputs/mcp_schema_audit_report.json",
        "tests/run_benchmark_case.py",
        "tests/test_v3_phase10a_doctor_and_schema_lint.py",
    ]
    for rel in scan_files:
        txt = (PROJECT_ROOT / rel).read_text(encoding="utf-8")
        _assert_no_path_leaks(txt, rel)

    assert hashlib.sha256(DEFAULT_MEMORY_PATH.read_bytes()).hexdigest() == mem_before
    assert hashlib.sha256(DEFAULT_PARTS_PATH.read_bytes()).hexdigest() == wl_before
    assert hashlib.sha256(DEFAULT_COMPATIBILITY_MD.read_bytes()).hexdigest() == compat_before
