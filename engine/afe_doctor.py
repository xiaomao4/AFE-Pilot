"""AFE-Pilot v2.0 Ecosystem Doctor & Multi-Client MCP Config Generator (Phase 10A).

Provides one-command environment diagnostics & plug-and-play MCP client onboarding:
  1. Checks Python version (>= 3.10) & scientific dependencies (numpy, scipy, matplotlib, pytest)
  2. Checks real `ngspice` executable & version
  3. Checks optional local `lceda-pro` CLI (gracefully degrades to WARN when absent, explaining
     that offline SPICE simulation, Pareto, CSV FFT inversion, noise/drift budget & .eprj3 audit
     remain 100% operational)
  4. Launches a live stdio subprocess of `python -m engine.mcp_server`, runs `initialize` +
     `notifications/initialized` + `tools/list`, measures round-trip latency, and verifies all
     14 frozen tools + zero cross-vendor schema errors
  5. Generates ready-to-use MCP config JSON files for Claude Desktop, Cursor, Cline, Cherry
     Studio, and Antigravity (`--generate-configs <dir>`).
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import importlib
import json
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import time
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from engine.mcp_schema_linter import FROZEN_TOOL_COUNT, lint_mcp_tool_schemas

SAFE_AUTO_APPROVE_TOOLS = [
    "query_engineering_memory",
    "parse_afe_spec",
    "run_red_team_audit",
    "analyze_precision_error_budget",
]


def _sanitize_path_display(p: Path | str | None) -> str:
    """Display repo-relative path or basename only so JSON reports never leak local user directories."""
    if not p:
        return "—"
    path_obj = Path(p)
    try:
        return path_obj.resolve().relative_to(PROJECT_ROOT.resolve()).as_posix()
    except Exception:
        return path_obj.name


def check_python_and_deps() -> dict[str, Any]:
    ver_ok = sys.version_info >= (3, 10)
    ver_str = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    required_pkgs = ("numpy", "scipy", "matplotlib", "pytest")
    pkgs: dict[str, dict[str, Any]] = {}
    missing: list[str] = []
    for name in required_pkgs:
        try:
            mod = importlib.import_module(name)
            pkgs[name] = {"installed": True, "version": str(getattr(mod, "__version__", "unknown"))}
        except Exception as exc:
            pkgs[name] = {"installed": False, "error": str(exc)}
            missing.append(name)
    ok = ver_ok and len(missing) == 0
    return {
        "status": "PASS" if ok else "FAIL",
        "python_version": ver_str,
        "platform": platform.system(),
        "in_venv": sys.prefix != sys.base_prefix,
        "executable_hint": _sanitize_path_display(sys.executable),
        "packages": pkgs,
        "missing_packages": missing,
    }


def check_ngspice() -> dict[str, Any]:
    exe = shutil.which("ngspice")
    if not exe:
        return {
            "status": "FAIL",
            "available": False,
            "version": None,
            "message": "ngspice executable not found in PATH. Install ngspice (v42+) to run physical SPICE simulations.",
        }
    try:
        proc = subprocess.run(
            [exe, "-v"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
        raw = (proc.stdout + "\n" + proc.stderr).strip()
        first_line = next((ln.strip() for ln in raw.splitlines() if "ngspice" in ln.lower()), raw.splitlines()[0] if raw else "")
        ok = proc.returncode == 0 and bool(first_line)
        return {
            "status": "PASS" if ok else "FAIL",
            "available": ok,
            "executable_name": Path(exe).name,
            "version": first_line,
        }
    except Exception as exc:
        return {
            "status": "FAIL",
            "available": False,
            "version": None,
            "message": f"Failed to execute ngspice -v: {exc}",
        }


def check_jlceda_cli(*, force_missing: bool = False) -> dict[str, Any]:
    """Check optional local JLCEDA Pro CLI; degrades gracefully to WARN when unavailable."""
    graceful_note = (
        "未检测到本地嘉立创 EDA 专业版 CLI（lceda-pro），但离线 SPICE 仿真、帕累托寻优、"
        "示波器 .csv FFT 反演、精密噪声/温漂误差预算与 .eprj3 离线反向体检仍可 100% 完整运行。"
    )
    if force_missing:
        return {
            "status": "WARN",
            "optional": True,
            "available": False,
            "version": None,
            "message": graceful_note,
        }
    try:
        from engine.jlc_cli import resolve_cli_executable

        exe = resolve_cli_executable()
        proc = subprocess.run(
            [exe, "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
        raw_out = (proc.stdout + "\n" + proc.stderr).strip()
        ver_str = next((ln.strip() for ln in raw_out.splitlines() if ln.strip()), "detected")
        return {
            "status": "PASS",
            "optional": True,
            "available": True,
            "executable_name": Path(exe).name,
            "version": ver_str,
        }
    except Exception as exc:
        return {
            "status": "WARN",
            "optional": True,
            "available": False,
            "version": None,
            "detail": str(exc),
            "message": graceful_note,
        }


def check_mcp_stdio_handshake(*, timeout_s: float = 15.0) -> dict[str, Any]:
    """Spawn a live `python -m engine.mcp_server` stdio subprocess and run initialize + tools/list."""
    t0 = time.perf_counter()
    proc = subprocess.Popen(
        [sys.executable, "-m", "engine.mcp_server"],
        cwd=str(PROJECT_ROOT),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        assert proc.stdin is not None and proc.stdout is not None
        reqs = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "afe-doctor", "version": "1.0.0"},
                },
            },
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        ]
        payload = ("\n".join(json.dumps(r, separators=(",", ":")) for r in reqs) + "\n").encode("utf-8")
        out_bytes, err_bytes = proc.communicate(input=payload, timeout=timeout_s)
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        lines = [ln.strip() for ln in out_bytes.decode("utf-8", errors="replace").splitlines() if ln.strip()]
        responses = [json.loads(ln) for ln in lines]
        by_id = {r.get("id"): r for r in responses if isinstance(r, dict)}

        init_res = (by_id.get(1) or {}).get("result") or {}
        list_res = (by_id.get(2) or {}).get("result") or {}
        tools = list_res.get("tools") or []
        tool_names = [str(t.get("name", "")) for t in tools if isinstance(t, dict)]

        lint = lint_mcp_tool_schemas(tools, enforce_frozen_count=FROZEN_TOOL_COUNT)
        ok = (
            proc.returncode == 0
            and init_res.get("serverInfo", {}).get("name") == "afe-pilot-mcp"
            and len(tools) == FROZEN_TOOL_COUNT
            and lint["status"] == "PASS"
        )
        return {
            "status": "PASS" if ok else "FAIL",
            "latency_ms": latency_ms,
            "server_info": init_res.get("serverInfo") or {},
            "protocol_version": init_res.get("protocolVersion"),
            "tool_count": len(tools),
            "expected_frozen_tool_count": FROZEN_TOOL_COUNT,
            "tool_names": tool_names,
            "schema_lint_status": lint["status"],
            "schema_lint_errors": lint["error_count"],
            "est_tools_tokens_conservative": lint["token_budget"]["est_tokens_conservative"],
            "stderr_bytes": len(err_bytes),
        }
    except Exception as exc:
        proc.kill()
        return {
            "status": "FAIL",
            "error": str(exc),
            "tool_count": 0,
            "expected_frozen_tool_count": FROZEN_TOOL_COUNT,
        }


def build_client_config_payloads(
    *,
    portable_placeholders: bool = False,
    project_root: Path = PROJECT_ROOT,
    python_executable: str | Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Build ready-to-use MCP config payloads for 5 mainstream clients."""
    if portable_placeholders:
        cmd_str = "<PROJECT_ROOT>/.venv/Scripts/python.exe"
        cwd_str = "<PROJECT_ROOT>"
    else:
        py_path = Path(python_executable) if python_executable else Path(sys.executable)
        cmd_str = py_path.resolve().as_posix()
        cwd_str = project_root.resolve().as_posix()

    base_server = {
        "command": cmd_str,
        "args": ["-m", "engine.mcp_server"],
        "cwd": cwd_str,
        "env": {"PYTHONUTF8": "1"},
    }

    return {
        "claude_desktop": {
            "filename": "claude_desktop_config.json",
            "display_name": "Claude Desktop",
            "target_hint": "%APPDATA%/Claude/claude_desktop_config.json (Windows) or ~/Library/Application Support/Claude/claude_desktop_config.json (macOS)",
            "payload": {"mcpServers": {"afe-pilot": dict(base_server)}},
        },
        "cursor": {
            "filename": "cursor_mcp.json",
            "display_name": "Cursor",
            "target_hint": "<PROJECT_ROOT>/.cursor/mcp.json or ~/.cursor/mcp.json",
            "payload": {"mcpServers": {"afe-pilot": dict(base_server)}},
        },
        "cline": {
            "filename": "cline_mcp_settings.json",
            "display_name": "Cline / Roo Code",
            "target_hint": "cline_mcp_settings.json / .roo/mcp.json",
            "payload": {
                "mcpServers": {
                    "afe-pilot": {
                        **base_server,
                        "disabled": False,
                        "autoApprove": list(SAFE_AUTO_APPROVE_TOOLS),
                    }
                }
            },
        },
        "cherry_studio": {
            "filename": "cherry_studio_mcp.json",
            "display_name": "Cherry Studio",
            "target_hint": "Cherry Studio -> Settings -> MCP Servers -> Import JSON",
            "payload": {
                "mcpServers": {
                    "afe-pilot": {
                        "type": "stdio",
                        "isActive": True,
                        **base_server,
                    }
                }
            },
        },
        "antigravity": {
            "filename": "antigravity_mcp_config.json",
            "display_name": "Antigravity",
            "target_hint": "~/.gemini/antigravity/mcp_config.json",
            "payload": {"mcpServers": {"afe-pilot": dict(base_server)}},
        },
    }


def generate_client_configs(
    out_dir: Path,
    *,
    portable_placeholders: bool = False,
    project_root: Path = PROJECT_ROOT,
    python_executable: str | Path | None = None,
) -> dict[str, Any]:
    """Write all 5 client MCP config JSONs + index manifest into `out_dir`."""
    target = out_dir.resolve()
    target.mkdir(parents=True, exist_ok=True)
    configs = build_client_config_payloads(
        portable_placeholders=portable_placeholders,
        project_root=project_root,
        python_executable=python_executable,
    )
    written: dict[str, dict[str, str]] = {}
    for client_key, entry in configs.items():
        fp = target / entry["filename"]
        fp.write_text(json.dumps(entry["payload"], indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        written[client_key] = {
            "display_name": entry["display_name"],
            "file": entry["filename"],
            "target_hint": entry["target_hint"],
        }

    index_payload = {
        "schema_version": "1.0.0",
        "portable_placeholders": portable_placeholders,
        "tool_count_frozen": FROZEN_TOOL_COUNT,
        "clients": written,
    }
    index_fp = target / "mcp_clients_index.json"
    index_fp.write_text(json.dumps(index_payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return index_payload


def run_doctor(
    *,
    timeout_s: float = 15.0,
    generate_configs_dir: Path | None = None,
    portable_placeholders: bool = False,
    force_missing_eda: bool = False,
) -> dict[str, Any]:
    """Execute all 5 AFE-Pilot ecosystem checks and optionally emit client configs."""
    py_chk = check_python_and_deps()
    sp_chk = check_ngspice()
    eda_chk = check_jlceda_cli(force_missing=force_missing_eda)
    mcp_chk = check_mcp_stdio_handshake(timeout_s=timeout_s)

    core_ok = (
        py_chk["status"] == "PASS"
        and sp_chk["status"] == "PASS"
        and mcp_chk["status"] == "PASS"
    )
    overall = "PASS" if (core_ok and eda_chk["status"] == "PASS") else ("PASS_OFFLINE_ONLY" if core_ok else "FAIL")

    report: dict[str, Any] = {
        "schema_version": "1.0.0",
        "phase": "10A",
        "checked_at_utc": datetime.now(timezone.utc).isoformat(),
        "overall_status": overall,
        "checks": {
            "python_and_deps": py_chk,
            "ngspice": sp_chk,
            "jlceda_cli": eda_chk,
            "mcp_stdio_handshake": mcp_chk,
        },
    }
    if generate_configs_dir is not None:
        report["generated_configs"] = generate_client_configs(
            generate_configs_dir,
            portable_placeholders=portable_placeholders,
        )
    return report


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="AFE-Pilot v2.0 Ecosystem Doctor & MCP Client Config Generator.")
    parser.add_argument("--json", action="store_true", help="Print full structured JSON report to stdout.")
    parser.add_argument(
        "--generate-configs",
        type=Path,
        default=None,
        help="Directory to write ready-to-use MCP configs for Claude Desktop, Cursor, Cline, Cherry Studio, Antigravity.",
    )
    parser.add_argument(
        "--portable-placeholders",
        action="store_true",
        help="Use <PROJECT_ROOT> placeholders instead of local machine paths when generating client configs.",
    )
    parser.add_argument("--timeout-s", type=float, default=15.0, help="Timeout for live MCP stdio handshake (seconds).")
    args = parser.parse_args(argv)

    rep = run_doctor(
        timeout_s=args.timeout_s,
        generate_configs_dir=args.generate_configs,
        portable_placeholders=args.portable_placeholders,
    )
    if args.json:
        print(json.dumps(rep, indent=2, ensure_ascii=False))
    else:
        c = rep["checks"]
        print(f"[AFE-DOCTOR] Overall Status: {rep['overall_status']}")
        print(
            f"  1. Python & Deps : {c['python_and_deps']['status']} "
            f"(Python {c['python_and_deps']['python_version']}, in_venv={c['python_and_deps']['in_venv']})"
        )
        print(f"  2. ngspice       : {c['ngspice']['status']} ({c['ngspice'].get('version') or c['ngspice'].get('message')})")
        print(f"  3. JLCEDA CLI    : {c['jlceda_cli']['status']} ({c['jlceda_cli'].get('version') or c['jlceda_cli'].get('message')})")
        mcp = c["mcp_stdio_handshake"]
        print(
            f"  4. MCP Stdio     : {mcp['status']} "
            f"(tools={mcp.get('tool_count')}/{mcp.get('expected_frozen_tool_count')}, "
            f"latency={mcp.get('latency_ms')} ms, schema_errors={mcp.get('schema_lint_errors')})"
        )
        if rep.get("generated_configs"):
            clients = rep["generated_configs"]["clients"]
            print(f"  5. Client Configs: Generated {len(clients)} configs -> {', '.join(clients.keys())}")
    return 0 if rep["overall_status"] in ("PASS", "PASS_OFFLINE_ONLY") else 1


if __name__ == "__main__":
    raise SystemExit(main())
