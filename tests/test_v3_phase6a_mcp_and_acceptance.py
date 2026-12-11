"""Phase 6A regression tests: Zero-dependency MCP Server (stdio JSON-RPC 2.0), SKILL.md, AGENTS.md & ACCEPTANCE.md."""

from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

from engine.calc_afe import PROJECT_ROOT
from engine.memory_store import DEFAULT_MEMORY_PATH

EXPECTED_MCP_TOOLS = {
    "query_engineering_memory",
    "parse_afe_spec",
    "explore_pareto_candidates",
    "simulate_and_heal_afe",
    "run_red_team_audit",
    "audit_and_refactor_eprj3",
    "generate_firmware_calibration",
    "build_afe_in_jlceda",
    "onboard_custom_part",
    "back_annotate_pcb_parasitics",
    "diagnose_bench_measurements",
    "design_adc_kickback_filter",
    "diagnose_oscilloscope_csv",
    "analyze_precision_error_budget",
}

LOCAL_ABS_LEAK_PATTERNS = [
    re.compile(r"[A-Za-z]:[\\/]+Users[\\/]", re.IGNORECASE),
    re.compile(r"D:[\\/]+vscode[\\/]", re.IGNORECASE),
    re.compile(r"file:///", re.IGNORECASE),
]


def _assert_no_abs_leaks(text: str, label: str) -> None:
    for pat in LOCAL_ABS_LEAK_PATTERNS:
        m = pat.search(text)
        assert m is None, f"Local absolute path leak in {label}: matched {m.group(0)!r}"


def _assert_all_md_relative_links_exist(md_path: Path) -> None:
    content = md_path.read_text(encoding="utf-8")
    raw_targets = re.findall(r"!?\[[^\]]*\]\(([^)\s]+)\)", content)
    local_targets = [
        t.split("#", 1)[0]
        for t in raw_targets
        if not t.startswith(("http://", "https://", "mailto:", "#"))
    ]
    for rel in local_targets:
        resolved = (md_path.parent / rel).resolve()
        assert resolved.exists(), f"Broken relative link in {md_path.name}: {rel} -> {resolved}"


def _send_ndjson(proc: subprocess.Popen[bytes], payload: dict[str, Any], *, expect_reply: bool = True) -> dict[str, Any] | None:
    assert proc.stdin is not None and proc.stdout is not None
    raw = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    proc.stdin.write(raw)
    proc.stdin.flush()
    if not expect_reply:
        return None
    line = proc.stdout.readline()
    assert line, f"MCP server closed stdout unexpectedly; stderr={proc.stderr.read().decode('utf-8', 'ignore') if proc.stderr else ''}"
    return json.loads(line.decode("utf-8"))


def test_mcp_server_stdio_initialize_list_and_error_handling() -> None:
    """Spawn real `engine.mcp_server` subprocess and verify MCP JSON-RPC 2.0 protocol + error codes."""
    proc = subprocess.Popen(
        [sys.executable, "-m", "engine.mcp_server"],
        cwd=str(PROJECT_ROOT),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        # 1. initialize
        init_resp = _send_ndjson(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "pytest", "version": "1.0"}},
            },
        )
        assert init_resp is not None
        assert init_resp["id"] == 1
        assert init_resp["result"]["serverInfo"]["name"] == "afe-pilot-mcp"
        assert "tools" in init_resp["result"]["capabilities"]

        # 2. notifications/initialized (must produce no response)
        _send_ndjson(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"}, expect_reply=False)

        # 3. ping
        ping_resp = _send_ndjson(proc, {"jsonrpc": "2.0", "id": 2, "method": "ping"})
        assert ping_resp is not None and ping_resp["result"] == {}

        # 4. tools/list -> all 8 cohesive tools with valid inputSchema
        list_resp = _send_ndjson(proc, {"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        assert list_resp is not None
        tools = list_resp["result"]["tools"]
        names = {t["name"] for t in tools}
        assert names == EXPECTED_MCP_TOOLS
        for t in tools:
            assert isinstance(t["description"], str) and len(t["description"]) > 20
            schema = t["inputSchema"]
            assert schema["type"] == "object"
            assert isinstance(schema["properties"], dict)

        # 5. Error handling: unknown method (-32601)
        err_method = _send_ndjson(proc, {"jsonrpc": "2.0", "id": 4, "method": "nonexistent/method"})
        assert err_method is not None and err_method["error"]["code"] == -32601

        # 6. Error handling: unknown tool (-32602)
        err_tool = _send_ndjson(
            proc,
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "fake_tool", "arguments": {}}},
        )
        assert err_tool is not None and err_tool["error"]["code"] == -32602

        # 7. Error handling: missing required argument on parse_afe_spec (-32602)
        err_arg = _send_ndjson(
            proc,
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "parse_afe_spec", "arguments": {}}},
        )
        assert err_arg is not None and err_arg["error"]["code"] == -32602

        # 8. Error handling: malformed JSON (-32700) without crashing server
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(b"{not valid json}\n")
        proc.stdin.flush()
        parse_err = json.loads(proc.stdout.readline().decode("utf-8"))
        assert parse_err["error"]["code"] == -32700

        # 9. Content-Length framing compatibility + server still healthy
        body = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "ping"}).encode("utf-8")
        proc.stdin.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
        proc.stdin.flush()
        hdr = proc.stdout.readline().decode("ascii").strip()
        assert hdr.lower().startswith("content-length:")
        clen = int(hdr.split(":", 1)[1].strip())
        assert proc.stdout.readline() in (b"\r\n", b"\n")
        cl_resp = json.loads(proc.stdout.read(clen).decode("utf-8"))
        assert cl_resp["id"] == 7 and cl_resp["result"] == {}
    finally:
        if proc.stdin:
            proc.stdin.close()
        proc.wait(timeout=10)
        assert proc.returncode == 0


def test_mcp_server_real_tool_calls_with_memory_isolation(tmp_path: Path) -> None:
    """Invoke 5 real MCP tools over stdio and confirm structured outputs + zero repo memory pollution."""
    mem_before = DEFAULT_MEMORY_PATH.read_bytes() if DEFAULT_MEMORY_PATH.exists() else None

    proc = subprocess.Popen(
        [sys.executable, "-m", "engine.mcp_server"],
        cwd=str(PROJECT_ROOT),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        _send_ndjson(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})

        # Tool 1: parse_afe_spec (bridge sensor)
        r1 = _send_ndjson(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "parse_afe_spec", "arguments": {"requirement_text": "测电桥微弱差分信号"}},
            },
        )
        assert r1 is not None and r1["result"]["isError"] is False
        s1 = r1["result"]["structuredContent"]
        assert s1["recommended_topology"] == "ina_afe"
        assert len(s1["clarification_questions"]) >= 1

        # Tool 2: query_engineering_memory
        r2 = _send_ndjson(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "query_engineering_memory",
                    "arguments": {"vcc_v": 5.0, "target_gain_vv": 50.0, "vin_pp_v": 0.084, "opamp": "LM358"},
                },
            },
        )
        assert r2 is not None and r2["result"]["isError"] is False
        s2 = r2["result"]["structuredContent"]
        assert s2["matched_count"] >= 1
        assert s2["recommended_overrides"].get("opamp") == "MCP6002"

        # Tool 3: run_red_team_audit (deliberate X7R filter capacitor defect)
        bad_params = json.loads((PROJECT_ROOT / "outputs" / "circuit_params.json").read_text(encoding="utf-8"))
        bad_params["stages"]["stage2_sallen_key_lpf"]["c_sk1_dielectric"] = "X7R"
        r3 = _send_ndjson(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "run_red_team_audit",
                    "arguments": {
                        "params": bad_params,
                        "require_test_points": False,
                        "require_high_precision": False,
                        "record_to_memory": False,
                    },
                },
            },
        )
        assert r3 is not None and r3["result"]["isError"] is False
        s3 = r3["result"]["structuredContent"]
        assert s3["verdict"] == "REJECT"
        assert any(f["code"] == "FILTER_CAP_DIELECTRIC_X7R" for f in s3["findings"])

        # Tool 4: build_afe_in_jlceda (safe dry_run=True default)
        r4 = _send_ndjson(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "build_afe_in_jlceda", "arguments": {"enable_test_points": True}},
            },
        )
        assert r4 is not None and r4["result"]["isError"] is False
        s4 = r4["result"]["structuredContent"]
        assert s4["mode"] == "dry_run"
        assert s4["schematic_layout_valid"] is True
        assert s4["pcb_layout_valid"] is True
        assert set(s4["tp_designators"]) == {"TP_GND", "TP_S1", "TP_VBIAS", "TP_VOUT"}

        # Tool 5: audit_and_refactor_eprj3 (real ngspice + isolated tmp_path memory & output)
        r5 = _send_ndjson(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "audit_and_refactor_eprj3",
                    "arguments": {
                        "use_demo_sample": True,
                        "mode": "offline",
                        "mc_trials": 20,
                        "output_dir": str(tmp_path / "mcp_audit"),
                        "memory_path": str(tmp_path / "mcp_mem.json"),
                    },
                },
            },
        )
        assert r5 is not None and r5["result"]["isError"] is False
        s5 = r5["result"]["structuredContent"]
        assert s5["source_immutable_verified"] is True
        assert s5["final_status"] == "PASS"
        assert s5["before_defects"] > 0
        assert s5["after_defects"] == 0
        assert s5["after_opamp"] == "MCP6002"
        assert s5["red_team_score"] == 100
        assert s5["visual_score"] == 100
        assert s5["format_validate_ok"] is True
        assert (tmp_path / "mcp_mem.json").exists()
    finally:
        if proc.stdin:
            proc.stdin.close()
        proc.wait(timeout=15)
        assert proc.returncode == 0

    # Strict memory isolation: repo `memory/lessons_learned.json` must be byte-for-byte untouched
    if mem_before is not None:
        assert DEFAULT_MEMORY_PATH.read_bytes() == mem_before


def test_phase6a_docs_mcp_configs_and_zero_path_leaks() -> None:
    """Verify SKILL.md, AGENTS.md, ACCEPTANCE.md, README.md, and MCP client configs have valid links & zero leaks."""
    skill_md = PROJECT_ROOT / "SKILL.md"
    agents_md = PROJECT_ROOT / "AGENTS.md"
    acceptance_md = PROJECT_ROOT / "ACCEPTANCE.md"
    readme_md = PROJECT_ROOT / "README.md"
    mcp_cfg = PROJECT_ROOT / "configs" / "mcp_client_examples.json"

    for p in (skill_md, agents_md, acceptance_md, readme_md, mcp_cfg):
        assert p.exists(), f"Missing required Phase 6A deliverable: {p}"
        _assert_no_abs_leaks(p.read_text(encoding="utf-8"), p.name)

    for md in (skill_md, agents_md, acceptance_md, readme_md):
        _assert_all_md_relative_links_exist(md)

    # SKILL.md YAML frontmatter + 4 hardware iron laws
    skill_txt = skill_md.read_text(encoding="utf-8")
    assert skill_txt.startswith("---\n")
    assert "name: afe-pilot" in skill_txt
    assert "description:" in skill_txt
    for token in ["INA333", "NE5532", "TP_SMD_5015", "SHA-256", "query_engineering_memory", "audit_and_refactor_eprj3"]:
        assert token in skill_txt, f"Missing {token!r} in SKILL.md"

    # AGENTS.md MCP-first + CLI norms
    agents_txt = agents_md.read_text(encoding="utf-8")
    for token in ["engine/mcp_server.py", "lceda-pro", "ngspice", "Claude Code", "Antigravity", "Trae"]:
        assert token in agents_txt, f"Missing {token!r} in AGENTS.md"

    # ACCEPTANCE.md target table + 4 runnable cases
    acc_txt = acceptance_md.read_text(encoding="utf-8")
    for token in ["案例 1", "案例 2", "案例 3", "案例 4", "outputs/acceptance_summary.md", "MCP6002", "NE5532", "INA333"]:
        assert token in acc_txt, f"Missing {token!r} in ACCEPTANCE.md"

    # README.md contest hashtag + new Phase 6A links
    readme_txt = readme_md.read_text(encoding="utf-8")
    assert readme_txt.splitlines()[0].strip() == "#嘉立创EDA AI生态热身赛"
    for token in ["ACCEPTANCE.md", "SKILL.md", "configs/mcp_client_examples.json", "engine/mcp_server.py"]:
        assert token in readme_txt, f"Missing {token!r} in README.md"

    # configs/mcp_client_examples.json schema
    cfg_data = json.loads(mcp_cfg.read_text(encoding="utf-8"))
    clients = cfg_data["clients"]
    for client_key in ("claude_code", "antigravity", "trae", "cline_or_roo_code"):
        assert client_key in clients
        srv = clients[client_key]["config"]["mcpServers"]["afe-pilot"]
        assert srv["args"] == ["-m", "engine.mcp_server"]
