"""Reusable Python wrapper for JLCEDA Pro CLI (lceda-pro v4.1.126+).

Follows AGENTS.md rules:
- Always parses the unified JSON envelope and checks top-level `ok`.
- Passes JavaScript via `--code-file` (never long inline `--code`) with forward-slash paths.
- Tracks only CLI-created sessions and always closes them with `--destroy`.
- Never touches `origin: "user"` sessions and never invokes `stop` or `session abort`.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CLI_FALLBACK = Path("D:/vscode/jialichuang/lceda-pro/lceda-pro.exe")


class JlcCliError(RuntimeError):
    """Raised when a lceda-pro CLI call fails or returns ok=false."""

    def __init__(
        self,
        message: str,
        *,
        code: Optional[str] = None,
        raw: Optional[dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.raw = raw


def resolve_cli_executable() -> str:
    """Resolve the lceda-pro executable path using forward slashes."""
    found = shutil.which("lceda-pro") or shutil.which("lceda-pro.exe")
    if found:
        return Path(found).resolve().as_posix()
    if DEFAULT_CLI_FALLBACK.exists():
        return DEFAULT_CLI_FALLBACK.resolve().as_posix()
    raise FileNotFoundError(
        "Could not locate `lceda-pro` on PATH or at default path "
        f"{DEFAULT_CLI_FALLBACK.as_posix()}."
    )


def _extract_json_envelope(stdout: str, stderr: str, cmd: list[str]) -> dict[str, Any]:
    """Parse JSON envelope from CLI stdout (tolerating any leading noise lines)."""
    text = stdout.strip()
    if not text:
        raise JlcCliError(
            f"Empty stdout from lceda-pro command: {cmd!r}; stderr={stderr.strip()!r}"
        )
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end == -1 or end <= start:
            raise JlcCliError(
                f"Non-JSON output from lceda-pro: stdout={text[:400]!r}; stderr={stderr.strip()[:400]!r}"
            )
        data = json.loads(text[start : end + 1])

    if not isinstance(data, dict) or "ok" not in data:
        raise JlcCliError(f"Unexpected CLI envelope shape: {data!r}")
    return data


def run_cli(
    args: list[str],
    *,
    timeout_s: float = 90.0,
    check_ok: bool = True,
    executable: Optional[str] = None,
) -> dict[str, Any]:
    """Run a `lceda-pro` CLI command and return the parsed JSON envelope."""
    exe = executable or resolve_cli_executable()
    cmd = [exe, *args]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_s,
    )
    envelope = _extract_json_envelope(proc.stdout, proc.stderr, cmd)
    if check_ok and not envelope.get("ok"):
        err = envelope.get("error") or {}
        code = err.get("code", "UNKNOWN_ERROR")
        msg = err.get("message", json.dumps(err, ensure_ascii=False))
        raise JlcCliError(
            f"lceda-pro {args[0] if args else ''} failed [{code}]: {msg}",
            code=code,
            raw=envelope,
        )
    return envelope


def doctor(executable: Optional[str] = None) -> dict[str, Any]:
    return run_cli(["doctor"], timeout_s=30.0, executable=executable)["value"]


def mode_query(executable: Optional[str] = None) -> dict[str, Any]:
    return run_cli(["mode", "query"], timeout_s=30.0, executable=executable)["value"]


def session_list(executable: Optional[str] = None) -> list[dict[str, Any]]:
    return run_cli(["session", "list"], timeout_s=30.0, executable=executable)["value"]


def open_session(
    *,
    project_path: Optional[Path | str] = None,
    headless: bool = True,
    timeout_s: float = 90.0,
    executable: Optional[str] = None,
) -> dict[str, Any]:
    args = ["open", "--headless", "true" if headless else "false"]
    if project_path is not None:
        args.extend(["--path", Path(project_path).resolve().as_posix()])
    return run_cli(args, timeout_s=timeout_s, executable=executable)["value"]


def close_session(
    session_id: str,
    *,
    destroy: bool = True,
    timeout_s: float = 45.0,
    executable: Optional[str] = None,
) -> dict[str, Any]:
    args = ["session", "close", "--session", session_id]
    if destroy:
        args.append("--destroy")
    return run_cli(args, timeout_s=timeout_s, executable=executable)["value"]


def invoke_js(
    session_id: str,
    js_body: str,
    *,
    args_obj: Optional[dict[str, Any]] = None,
    timeout_ms: int = 60000,
    executable: Optional[str] = None,
) -> Any:
    """Execute an async JavaScript function body inside a session via `--code-file`.

    Returns `envelope["value"]`. Raises `JlcCliError` on CLI or JS execution error.
    """
    tmp_dir = PROJECT_ROOT / "workspace" / "_cli_tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix="invoke_", suffix=".js", dir=str(tmp_dir))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(js_body)
        cli_args = [
            "invoke",
            "--session",
            session_id,
            "--code-file",
            tmp_path.resolve().as_posix(),
            "--timeout",
            str(timeout_ms),
        ]
        if args_obj is not None:
            cli_args.extend(["--args", json.dumps(args_obj, ensure_ascii=False)])
        env = run_cli(
            cli_args,
            timeout_s=max(timeout_ms / 1000.0 + 30.0, 45.0),
            executable=executable,
        )
        return env.get("value")
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


class JlcSession:
    """Context manager for a CLI-owned JLCEDA Pro session (always `--destroy` on exit)."""

    def __init__(
        self,
        *,
        project_path: Optional[Path | str] = None,
        headless: bool = True,
        executable: Optional[str] = None,
    ) -> None:
        self.project_path = project_path
        self.headless = headless
        self.executable = executable or resolve_cli_executable()
        self.session_info: Optional[dict[str, Any]] = None
        self.session_id: Optional[str] = None
        self.closed: bool = False

    def __enter__(self) -> "JlcSession":
        self.session_info = open_session(
            project_path=self.project_path,
            headless=self.headless,
            executable=self.executable,
        )
        self.session_id = str(self.session_info["sessionId"])
        return self

    def invoke(
        self,
        js_body: str,
        *,
        args_obj: Optional[dict[str, Any]] = None,
        timeout_ms: int = 60000,
    ) -> Any:
        if not self.session_id:
            raise JlcCliError("Session is not open.")
        return invoke_js(
            self.session_id,
            js_body,
            args_obj=args_obj,
            timeout_ms=timeout_ms,
            executable=self.executable,
        )

    def close(self) -> Optional[dict[str, Any]]:
        if self.session_id and not self.closed:
            res = close_session(
                self.session_id, destroy=True, executable=self.executable
            )
            self.closed = True
            return res
        return None

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            self.close()
        except Exception:
            if exc_type is None:
                raise
