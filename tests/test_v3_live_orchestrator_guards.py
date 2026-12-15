"""Unit tests for live-mode orchestration guards in `engine/agent_runner.py`.

Covers (100% offline via monkeypatched `_post_openai_chat`, zero network calls):
  1. Direct 0-tool replies always persist a valid `decisions.jsonl` (both direct unverified response
     and `[CLARIFICATION_REQUIRED]` stop with extracted clarification questions).
  2. Real OpenAI/Ollama `usage` (`prompt_tokens`, `completion_tokens`, `total_tokens`) and sanitized
     truncated tool call arguments are logged into `trace.jsonl` and aggregated in `run_summary.json`.
  3. Tool parameter errors (`KeyError` / `InvalidParamsError` / invalid JSON args) return structured
     `error_guidance` to the model so it can self-correct without crashing.
  4. Consecutive PASS repetition injects an `orchestrator_hint`, and exhausting `max_tool_rounds`
     always produces a non-empty `[MAX_TOOL_ROUNDS_REACHED]` summary in `run_summary.json`.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from engine import agent_runner
from engine.agent_runner import STATIC_SYSTEM_PROMPT_PREFIX, run_agent_task
from engine.decision_ledger import validate_decision_ledger


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


def test_live_zero_tool_direct_reply_persists_ledger_and_logs_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """0-tool direct reply without [CLARIFICATION_REQUIRED] must still emit valid decisions.jsonl + server usage."""

    def _fake_chat(**kwargs: Any) -> dict[str, Any]:
        return {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "请提供供电电压、输入幅度与目标带宽信息。",
                    }
                }
            ],
            "usage": {"prompt_tokens": 6120, "completion_tokens": 18, "total_tokens": 6138},
        }

    monkeypatch.setattr(agent_runner, "_post_openai_chat", _fake_chat)

    res = run_agent_task(
        {"task_id": "live_direct_no_tag", "prompt": "帮我设计一个电桥放大电路"},
        work_dir=tmp_path / "run_direct",
        mode="live",
        memory_mode="off",
        max_tool_rounds=4,
    )
    assert res["stopped_for_clarification"] is False
    assert res["ledger_validation"]["valid"] is True
    assert res["ledger_validation"]["entry_count"] == 1
    assert res["ledger_validation"]["rejected_count"] == 1
    assert res["server_token_usage"] == {
        "prompt_tokens": 6120,
        "completion_tokens": 18,
        "total_tokens": 6138,
        "rounds_reported": 1,
    }
    trace = _read_jsonl(tmp_path / "run_direct" / "trace.jsonl")
    llm_rounds = [e for e in trace if e.get("event") == "llm_round"]
    assert len(llm_rounds) == 1
    assert llm_rounds[0]["usage"] == {"prompt_tokens": 6120, "completion_tokens": 18, "total_tokens": 6138}


def test_live_clarification_tag_extracts_questions_and_records_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[CLARIFICATION_REQUIRED] on first line must populate clarification_questions and STOPPED_FOR_CLARIFICATION."""

    def _fake_chat(**kwargs: Any) -> dict[str, Any]:
        return {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": (
                            "[CLARIFICATION_REQUIRED]\n"
                            "- 供电电压 Vcc 是多少（如 3.3V 或 5V 单电源）？\n"
                            "- 输入电桥满量程差分信号幅度是多少 mVpp？\n"
                            "- 目标信号带宽或低通截止频率是多少 Hz？"
                        ),
                    }
                }
            ],
            "usage": {"prompt_tokens": 6200, "completion_tokens": 45, "total_tokens": 6245},
        }

    monkeypatch.setattr(agent_runner, "_post_openai_chat", _fake_chat)

    res = run_agent_task(
        {"task_id": "live_clarify_tag", "prompt": "帮我做个应变片电桥前端"},
        work_dir=tmp_path / "run_clarify",
        mode="live",
        memory_mode="off",
    )
    assert res["stopped_for_clarification"] is True
    assert len(res["clarification_questions"]) == 3
    assert res["ledger_validation"]["valid"] is True
    assert res["ledger_validation"]["clarification_stop_count"] == 1
    assert "[CLARIFICATION_REQUIRED]" in STATIC_SYSTEM_PROMPT_PREFIX


def test_live_tool_error_feedback_allows_self_correction_and_logs_tool_args(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tool error (e.g., missing fields in diagnose_bench_measurements) must return structured error_guidance."""
    seen_tool_messages: list[dict[str, Any]] = []
    call_idx = {"n": 0}

    def _fake_chat(*, messages: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
        call_idx["n"] += 1
        if call_idx["n"] == 1:
            return {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "call_err_1",
                                    "type": "function",
                                    "function": {
                                        "name": "diagnose_bench_measurements",
                                        "arguments": json.dumps({"measurements": {"symptoms": ["clipping"]}}),
                                    },
                                }
                            ],
                        }
                    }
                ],
                "usage": {"prompt_tokens": 6000, "completion_tokens": 25, "total_tokens": 6025},
            }
        if call_idx["n"] == 2:
            # Capture the error feedback sent back by agent_runner
            for m in messages:
                if m.get("role") == "tool":
                    seen_tool_messages.append(json.loads(m["content"]))
            return {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "call_fix_2",
                                    "type": "function",
                                    "function": {
                                        "name": "parse_afe_spec",
                                        "arguments": json.dumps(
                                            {"requirement_text": "5V单电源供电，输入84mVpp，放大50倍，1kHz低通 " + ("x" * 320)}
                                        ),
                                    },
                                }
                            ],
                        }
                    }
                ],
                "usage": {"prompt_tokens": 6400, "completion_tokens": 30, "total_tokens": 6430},
            }
        return {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "已完成参数解析并纠正前一步误用工具的错误。",
                    }
                }
            ],
            "usage": {"prompt_tokens": 6700, "completion_tokens": 20, "total_tokens": 6720},
        }

    monkeypatch.setattr(agent_runner, "_post_openai_chat", _fake_chat)

    res = run_agent_task(
        {"task_id": "live_err_recover", "prompt": "5V单电源，输入84mVpp，增益50倍，1kHz"},
        work_dir=tmp_path / "run_err",
        mode="live",
        memory_mode="off",
        max_tool_rounds=4,
    )
    assert len(seen_tool_messages) == 1
    guidance = seen_tool_messages[0].get("error_guidance") or {}
    assert guidance.get("tool") == "diagnose_bench_measurements"
    assert guidance.get("exception_type") in ("KeyError", "InvalidParamsError", "ToolError")
    assert "parse_afe_spec" in str(guidance.get("hint") or "")

    assert res["ledger_validation"]["valid"] is True
    assert res["ledger_validation"]["rejected_count"] == 1
    assert res["ledger_validation"]["pass_count"] == 1
    assert res["server_token_usage"] == {
        "prompt_tokens": 19100,
        "completion_tokens": 75,
        "total_tokens": 19175,
        "rounds_reported": 3,
    }

    trace = _read_jsonl(tmp_path / "run_err" / "trace.jsonl")
    tool_events = [e for e in trace if e.get("event") == "tool_call"]
    assert len(tool_events) == 2
    assert tool_events[0]["ok"] is False
    assert tool_events[1]["ok"] is True
    assert str(tool_events[1]["arguments"]["requirement_text"]).endswith("...[truncated]")


def test_live_anti_repetition_hint_and_max_rounds_nonempty_final_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Repeating a PASS tool >=2 times must inject orchestrator_hint, and round exhaustion fills final_message."""
    call_idx = {"n": 0}
    last_messages_snapshot: list[dict[str, Any]] = []

    def _fake_chat(*, messages: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
        call_idx["n"] += 1
        last_messages_snapshot.clear()
        last_messages_snapshot.extend(messages)
        return {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": f"call_rep_{call_idx['n']}",
                                "type": "function",
                                "function": {
                                    "name": "parse_afe_spec",
                                    "arguments": json.dumps({"requirement_text": "5V单电源，输入84mVpp，增益50倍，1kHz低通"}),
                                },
                            }
                        ],
                    }
                }
            ],
            "usage": {"prompt_tokens": 6100, "completion_tokens": 16, "total_tokens": 6116},
        }

    monkeypatch.setattr(agent_runner, "_post_openai_chat", _fake_chat)

    res = run_agent_task(
        {"task_id": "live_repeat_exhaust", "prompt": "5V单电源，输入84mVpp，增益50倍，1kHz"},
        work_dir=tmp_path / "run_repeat",
        mode="live",
        memory_mode="off",
        max_tool_rounds=3,
    )
    assert res["rounds_used"] == 3
    assert "[MAX_TOOL_ROUNDS_REACHED]" in res["final_message"]
    assert "parse_afe_spec" in res["final_message"]
    assert res["ledger_validation"]["valid"] is True
    assert validate_decision_ledger(tmp_path / "run_repeat" / "decisions.jsonl")["entry_count"] == 3

    # On call 3, the tool message from round 2 (2nd consecutive PASS) must carry orchestrator_hint
    tool_msgs = [json.loads(m["content"]) for m in last_messages_snapshot if m.get("role") == "tool"]
    assert len(tool_msgs) == 2
    assert "orchestrator_hint" not in tool_msgs[0]
    assert "orchestrator_hint" in tool_msgs[1]
    assert "2 times consecutively" in tool_msgs[1]["orchestrator_hint"]
