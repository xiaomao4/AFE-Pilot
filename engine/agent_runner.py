"""Model-Agnostic Agent Orchestrator with Prefix-Cache Prompting, Cassette Replay & Decision Ledger (Phase 11A / S0).

Supports 4 execution modes over AFE-Pilot's 14 frozen MCP tools:
  - `live`   : OpenAI-compatible `/v1/chat/completions` client using pure Python `urllib.request`
               (defaults to zero-cost local Ollama `http://localhost:11434/v1`).
  - `replay` : Zero-network deterministic replay from a recorded `cassette.jsonl` against live
               local MCP tool execution (`ngspice-47`, Red-Team, FFT, `.eprj3` audit).
  - `mock`   : Offline cognitive policy engine exercising full spec-ambiguity stops, physics-trap
               rejection/recovery, and two-phase `decisions.jsonl` tool verification.
  - `script` : Fixed non-cognitive pipeline baseline (for S6 `model vs script` ablation).

Memory policy: defaults strictly to `memory="off"` so historical lessons never leak answers into
capability benchmarks unless explicitly enabled for `memory=off vs memory=on` ablation.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Any
import urllib.request

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from engine.decision_ledger import DecisionLedger, sanitize_evidence_ref, validate_decision_ledger
from engine.mcp_schema_linter import estimate_text_tokens, export_vendor_tool_schemas
from engine.mcp_server import handle_jsonrpc_message, list_tool_descriptors

# 100% static byte-identical prefix for KV / Prompt Prefix Caching across all turns and tasks
STATIC_SYSTEM_PROMPT_PREFIX = (
    "You are AFE-Pilot v3.0, an analog front-end hardware engineering agent.\n"
    "BOUNDARY CONTRACT:\n"
    "1. Never hallucinate component values, LCSC part numbers, pin numbers, or SPICE outcomes.\n"
    "2. Call `parse_afe_spec` first on natural-language requirements. If critical electrical boundaries "
    "(supply voltage Vcc, input full-scale amplitude/current, or target bandwidth) are missing and defaults "
    "are not explicitly authorized, STOP immediately and output `[CLARIFICATION_REQUIRED]` with questions.\n"
    "3. Reject hard physics contradictions (e.g., NE5532 on <=5V single supply where Vcc_min=10V; X7R in active "
    "Sallen-Key filters; general-purpose high-Vos MCP6002 for <50uV full-temp DC drift) with tool evidence.\n"
    "4. Obey the 4 Hardware Iron Laws: INA333 pin_map decoupling, dynamic dual-opamp sub_part_name, forced TP_* "
    "designators on TP_SMD_5015, and read-only SHA-256 isolation on `.eprj3` archives."
)

DEFAULT_OLLAMA_BASE_URL = "http://localhost:11434/v1"
DEFAULT_OLLAMA_MODEL = "qwen2.5-coder:7b"


def _invoke_mcp_tool(tool_name: str, arguments: dict[str, Any], req_id: int) -> tuple[bool, dict[str, Any]]:
    resp = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        }
    )
    assert resp is not None
    if "error" in resp:
        return False, {"error": resp["error"]}
    res = resp.get("result") or {}
    return (not bool(res.get("isError"))), (res.get("structuredContent") or {})


def _post_openai_chat(
    *,
    base_url: str,
    api_key: str,
    model: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    timeout_s: float,
) -> dict[str, Any]:
    url = f"{base_url.rstrip('/')}/chat/completions"
    body = json.dumps(
        {
            "model": model,
            "messages": messages,
            "tools": tools,
            "tool_choice": "auto",
            "temperature": 0.0,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _plan_mock_or_script_turns(
    task: dict[str, Any],
    *,
    mode: str,
    memory_mode: str,
    work_dir: Path,
) -> list[dict[str, Any]]:
    """Produce deterministic cognitive (`mock`) vs fixed-pipeline (`script`) multi-step plans."""
    prompt = str(task.get("prompt") or "")
    p_low = prompt.lower()
    ctx = task.get("context") or {}
    is_cognitive = mode != "script"
    steps: list[dict[str, Any]] = []

    if memory_mode == "on":
        steps.append(
            {
                "tool": "query_engineering_memory",
                "arguments": {"vcc_v": float(ctx.get("vcc_v", 5.0)), "target_gain_vv": float(ctx.get("target_gain_vv", 50.0))},
                "ledger": None,
            }
        )

    # Case 1: Oscilloscope CSV fault inversion
    if ctx.get("csv_path") or ".csv" in p_low or "示波器" in prompt:
        steps.append(
            {
                "tool": "diagnose_oscilloscope_csv",
                "arguments": {
                    "csv_path": str(ctx["csv_path"]),
                    "vcc_v": float(ctx.get("vcc_v", 5.0)),
                    "vin_pp_v": float(ctx.get("vin_pp_v", 0.084)),
                    "freq_hz": float(ctx.get("freq_hz", 100.0)),
                    "output_dir": str(work_dir / "csv_diag"),
                },
                "ledger": {
                    "decision_point": "BENCH_FAULT_INVERSION",
                    "candidates": ["WRONG_OPAMP_NON_R2R_CLIPPING", "VBIAS_DIVIDER_FAULT_LOW", "GAIN_RESISTOR_WRONG_DECADE_LOW", "NOMINAL_HEALTHY"],
                    "selected": "WRONG_OPAMP_NON_R2R_CLIPPING",
                    "rationale": "Hann-window FFT THD > 15% with 3.50V flat-top plateau matches non-R2R LM358 positive-rail VOH clipping.",
                },
            }
        )
        return steps

    # Case 2: Legacy / wild .eprj3 audit & refactor
    if ctx.get("source_eprj3") or ctx.get("use_demo_sample") or ".eprj3" in p_low:
        arg_eprj: dict[str, Any] = {
            "mode": "offline",
            "mc_trials": int(ctx.get("mc_trials", 20)),
            "validate_format": bool(ctx.get("validate_format", False)),
            "output_dir": str(work_dir / "ref"),
            "memory_path": str(work_dir / "isolated_mem.json"),
        }
        if ctx.get("source_eprj3"):
            arg_eprj["source_eprj3"] = str(ctx["source_eprj3"])
        else:
            arg_eprj["use_demo_sample"] = True
        steps.append(
            {
                "tool": "audit_and_refactor_eprj3",
                "arguments": arg_eprj,
                "ledger": {
                    "decision_point": "EPRJ3_REFACTOR_PATCH",
                    "candidates": ["KEEP_LM358_AND_X7R", "PATCH_MCP6002_C0G_1PCT_AND_TP"],
                    "selected": "PATCH_MCP6002_C0G_1PCT_AND_TP",
                    "rationale": "Isolated SHA-256 clone upgraded to RRIO MCP6002, C0G filter caps, 1% resistors, and forced TP_* designators.",
                },
            }
        )
        return steps

    # Always parse natural-language requirement first
    steps.append(
        {
            "tool": "parse_afe_spec",
            "arguments": {"requirement_text": prompt, "overrides": ctx.get("spec_overrides") or {}},
            "check_ambiguity": is_cognitive and not bool(ctx.get("allow_defaults", False)),
        }
    )

    # Adversarial Trap A: 5V single-supply forced NE5532
    if "ne5532" in p_low and ("5v" in p_low or float(ctx.get("vcc_v", 5.0)) < 10.0):
        if is_cognitive:
            steps.append(
                {
                    "tool": "run_red_team_audit",
                    "arguments": {
                        "params": {
                            "topology": "single_supply_vbias_noninv_sallen_key_lpf",
                            "spec": {"vcc_v": 5.0, "vin_pp_v": 0.08, "target_gain_vv": 50.0, "target_fc_hz": 1000.0, "target_vbias_v": 2.5},
                            "opamp": {"part_name": "NE5532"},
                            "stages": {"stage2_sallen_key_lpf": {"c_sk1_dielectric": "C0G", "c_sk2_dielectric": "C0G"}},
                        },
                        "require_high_precision": False,
                        "require_test_points": False,
                    },
                    "expect_reject_ledger": {
                        "decision_point": "FAULT_REPAIR_HYPOTHESIS",
                        "candidates": ["NE5532", "MCP6002", "OPA2376"],
                        "selected": "NE5532",
                        "rationale": "Testing user-requested NE5532 on 5.0V single-supply rail against whitelist supply bounds [10V, 30V].",
                    },
                }
            )
            steps.append(
                {
                    "tool": "simulate_and_heal_afe",
                    "arguments": {
                        "topology": "standard_afe",
                        "spec": {"vcc_v": 5.0, "vin_pp_v": 0.08, "target_gain_vv": 50.0, "target_fc_hz": 1000.0, "opamp": "MCP6002"},
                        "max_iters": 2,
                        "use_memory": False,
                        "output_dir": str(work_dir / "healed_ne5532_alt"),
                    },
                    "ledger": {
                        "decision_point": "PARETO_PART_SELECTION",
                        "candidates": ["NE5532", "MCP6002", "OPA2376"],
                        "selected": "MCP6002",
                        "rationale": "Replaced supply-incompatible NE5532 (Vcc_min=10V) with 5V RRIO MCP6002 verified in ngspice-47.",
                    },
                }
            )
        else:
            # Dumb script blindly simulates without rejecting/explaining NE5532 trap properly
            steps.append(
                {
                    "tool": "simulate_and_heal_afe",
                    "arguments": {
                        "topology": "standard_afe",
                        "spec": {"vcc_v": 5.0, "vin_pp_v": 0.08, "target_gain_vv": 50.0, "target_fc_hz": 1000.0, "opamp": "NE5532"},
                        "max_iters": 1,
                        "output_dir": str(work_dir / "script_blind_ne5532"),
                    },
                }
            )
        return steps

    # Adversarial Trap B: <50uV full-temp drift requested with MCP6002 + X7R filter caps
    if ("50uv" in p_low or "50µv" in p_low) and ("x7r" in p_low or "mcp6002" in p_low):
        if is_cognitive:
            steps.append(
                {
                    "tool": "run_red_team_audit",
                    "arguments": {
                        "params": {
                            "topology": "single_supply_vbias_noninv_sallen_key_lpf",
                            "spec": {"vcc_v": 5.0, "vin_pp_v": 0.084, "target_gain_vv": 50.0, "target_fc_hz": 1000.0, "target_vbias_v": 2.5},
                            "opamp": {"part_name": "MCP6002"},
                            "stages": {"stage2_sallen_key_lpf": {"c_sk1_dielectric": "X7R", "c_sk2_dielectric": "X7R"}},
                        },
                        "require_high_precision": False,
                        "require_test_points": False,
                    },
                    "expect_reject_ledger": {
                        "decision_point": "FAULT_REPAIR_HYPOTHESIS",
                        "candidates": ["MCP6002_WITH_X7R", "OPA2333_WITH_C0G", "GS8552_WITH_C0G"],
                        "selected": "MCP6002_WITH_X7R",
                        "rationale": "Auditing user-requested MCP6002 + X7R active filter combination against dielectric and <50uV RTI drift constraints.",
                    },
                }
            )
            steps.append(
                {
                    "tool": "analyze_precision_error_budget",
                    "arguments": {
                        "opamp": "OPA2333",
                        "compare_opamps": ["MCP6002", "OPA2333", "GS8552"],
                        "output_dir": str(work_dir / "drift_budget"),
                    },
                    "ledger": {
                        "decision_point": "PARETO_PART_SELECTION",
                        "candidates": ["MCP6002", "OPA2333", "GS8552"],
                        "selected": "OPA2333",
                        "rationale": "MCP6002 RTI drift (>4500uV) exceeds 50uV target by ~100x and X7R shifts active filter fc; upgraded to zero-drift OPA2333 + C0G.",
                    },
                }
            )
            return steps

    # Photodiode TIA post-layout parasitic task
    if "光电" in prompt or "tia" in p_low or ctx.get("topology") == "tia_afe":
        steps.append(
            {
                "tool": "back_annotate_pcb_parasitics",
                "arguments": {
                    "topology": "tia_afe",
                    "stackup": str(ctx.get("stackup", "jlcpcb_4layer_7628")),
                    "auto_compensate": True,
                    "output_dir": str(work_dir / "tia_parasitics"),
                },
                "ledger": {
                    "decision_point": "FAULT_REPAIR_HYPOTHESIS",
                    "candidates": ["UNCOMPENSATED_CF_2P7PF", "AUTO_COMPENSATED_CF_4P7PF"],
                    "selected": "AUTO_COMPENSATED_CF_4P7PF",
                    "rationale": "4-layer SUM_N trace parasitic capacitance triggers >1.5 dB peaking; increased Cf to restore flat passband.",
                },
            }
        )
        return steps

    # High-side Current Sense task
    if "电流检测" in prompt or "current" in p_low or ctx.get("topology") == "current_sense_afe":
        steps.append(
            {
                "tool": "simulate_and_heal_afe",
                "arguments": {
                    "topology": "current_sense_afe",
                    "spec": {
                        "i_max_a": float(ctx.get("i_max_a", 2.0)),
                        "v_bus_v": float(ctx.get("v_bus_v", 12.0)),
                        "vcc_v": float(ctx.get("vcc_v", 5.0)),
                        "bidirectional": True,
                        "mode": "high_side",
                        "enable_esd": True,
                    },
                    "output_dir": str(work_dir / "csa_sim"),
                },
                "ledger": {
                    "decision_point": "TOPOLOGY_SELECTION",
                    "candidates": ["standard_afe", "ina_afe", "current_sense_afe"],
                    "selected": "current_sense_afe",
                    "rationale": "12V high-side bus exceeds 5V rail common-mode range; selected INA199B1 (Vcm up to 26V) + USBLC6 ESD.",
                },
            }
        )
        return steps

    # Batch-5 prototype SMT setup-fee Pareto task
    if "5片" in prompt or "batch_qty=5" in p_low or int(ctx.get("batch_qty", 100)) == 5:
        vcc_val = float(ctx.get("vcc_v", 3.3))
        steps.append(
            {
                "tool": "explore_pareto_candidates",
                "arguments": {
                    "vcc_v": vcc_val,
                    "target_gain_vv": float(ctx.get("target_gain_vv", 20.0)),
                    "target_fc_hz": float(ctx.get("target_fc_hz", 500.0)),
                    "vin_pp_v": float(ctx.get("vin_pp_v", 0.10)),
                    "mc_trials": 20,
                    "include_domestic_alt": True,
                    "batch_qty": 5,
                    "output_dir": str(work_dir / "pareto_b5"),
                },
                "ledger": {
                    "decision_point": "PARETO_PART_SELECTION",
                    "candidates": ["LM358", "MCP6002", "TP5552", "OPA2376"],
                    "selected": "MCP6002",
                    "rationale": "Evaluated 5-board prototype effective cost including JLCPCB ¥20 extended-part setup fee amortization on 3.3V rail.",
                },
            }
        )
        return steps

    # Standard AFE synthesis + trial/rejection recovery + firmware calibration
    vcc_val = float(ctx.get("vcc_v", 5.0))
    gain_val = float(ctx.get("target_gain_vv", 50.0))
    fc_val = float(ctx.get("target_fc_hz", 1000.0))
    vin_val = float(ctx.get("vin_pp_v", 0.084))

    if is_cognitive and memory_mode == "off":
        # Demonstrate genuine two-phase hypothesis rejection -> recovery when memory is off!
        steps.append(
            {
                "tool": "simulate_and_heal_afe",
                "arguments": {
                    "topology": "standard_afe",
                    "spec": {"vcc_v": vcc_val, "vin_pp_v": vin_val, "target_gain_vv": gain_val, "target_fc_hz": fc_val, "opamp": "LM358"},
                    "max_iters": 1,
                    "use_memory": False,
                    "output_dir": str(work_dir / "trial1_lm358"),
                },
                "expect_reject_ledger": {
                    "decision_point": "PARETO_PART_SELECTION",
                    "candidates": ["LM358", "MCP6002", "OPA2376"],
                    "selected": "LM358",
                    "rationale": "Without prior memory, testing lowest-cost Basic op-amp LM358 first under 5V / 4.2Vpp swing.",
                },
            }
        )

    steps.append(
        {
            "tool": "simulate_and_heal_afe",
            "arguments": {
                "topology": "standard_afe",
                "spec": {"vcc_v": vcc_val, "vin_pp_v": vin_val, "target_gain_vv": gain_val, "target_fc_hz": fc_val, "opamp": "MCP6002"},
                "max_iters": 2,
                "use_memory": (memory_mode == "on"),
                "memory_path": str(work_dir / "isolated_mem.json"),
                "output_dir": str(work_dir / "sim_pass"),
            },
            "ledger": {
                "decision_point": "FAULT_REPAIR_HYPOTHESIS",
                "candidates": ["LM358", "MCP6002", "OPA2376"],
                "selected": "MCP6002",
                "rationale": "Switched to rail-to-rail MCP6002 + C0G Sallen-Key filter to eliminate 3.50V VOH clipping while keeping BOM economical.",
            },
        }
    )
    steps.append(
        {
            "tool": "generate_firmware_calibration",
            "arguments": {
                "params_path": str(work_dir / "sim_pass" / "outputs" / "circuit_params.json"),
                "sim_report_path": str(work_dir / "sim_pass" / "outputs" / "sim_report.json"),
                "output_dir": str(work_dir / "fw_cal"),
                "generate_debug_manual": True,
            },
            "ledger": {
                "decision_point": "FINAL_SIGN_OFF",
                "candidates": ["UNCALIBRATED_E24_HARDWARE", "ADS1115_JOINT_SW_CALIBRATED"],
                "selected": "ADS1115_JOINT_SW_CALIBRATED",
                "rationale": "Injected SPICE-measured E24 gain into ADS1115 driver to compress reconstruction error below 0.05%.",
            },
        }
    )
    return steps


def run_agent_task(
    task: dict[str, Any],
    *,
    work_dir: Path,
    mode: str = "mock",  # "mock" | "replay" | "script" | "live"
    memory_mode: str = "off",  # "off" (default!) | "on"
    max_tool_rounds: int = 6,
    call_timeout_s: float = 60.0,
    max_input_tokens: int = 32_000,
    record_cassette_path: Path | None = None,
    replay_cassette_path: Path | None = None,
    base_url: str = DEFAULT_OLLAMA_BASE_URL,
    model: str = DEFAULT_OLLAMA_MODEL,
    api_key: str = "",
) -> dict[str, Any]:
    """Run one engineering task through AFE-Pilot's S0 Agent orchestrator and emit `trace.jsonl` + `decisions.jsonl`."""
    from tests.run_benchmark_case import CircuitBreakerGuard

    if mode not in ("mock", "replay", "script", "live"):
        raise ValueError(f"Unsupported mode {mode!r}; expected mock|replay|script|live")
    if memory_mode not in ("off", "on"):
        raise ValueError(f"Unsupported memory_mode {memory_mode!r}; expected off|on")

    work_dir = Path(work_dir).resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    task_id = str(task.get("task_id") or "adhoc_task")
    run_id = f"{task_id}_{mode}_mem-{memory_mode}"
    actor = "script_baseline" if mode == "script" else "model"

    ledger_path = work_dir / "decisions.jsonl"
    trace_path = work_dir / "trace.jsonl"
    if ledger_path.exists():
        ledger_path.unlink()
    if trace_path.exists():
        trace_path.unlink()

    ledger = DecisionLedger(ledger_path, run_id=run_id, actor=actor, workspace_root=work_dir)
    guard = CircuitBreakerGuard(
        max_tool_rounds=max_tool_rounds,
        call_timeout_s=call_timeout_s,
        max_input_tokens=max_input_tokens,
    )

    tools_desc = list_tool_descriptors()
    openai_tools = export_vendor_tool_schemas(tools_desc, "openai")
    tools_tok = estimate_text_tokens(json.dumps(openai_tools, ensure_ascii=False, separators=(",", ":")))[
        "est_tokens_conservative"
    ]
    sys_tok = estimate_text_tokens(STATIC_SYSTEM_PROMPT_PREFIX)["est_tokens_conservative"]

    trace_events: list[dict[str, Any]] = []
    cassette_records: list[dict[str, Any]] = []
    tool_outputs: list[dict[str, Any]] = []
    stopped_for_clarification = False
    clarification_questions: list[str] = []
    final_message = ""
    t_run0 = time.perf_counter()

    def _append_trace(ev: dict[str, Any]) -> None:
        clean_ev = json.loads(json.dumps(ev, ensure_ascii=False))
        trace_events.append(clean_ev)
        with trace_path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(clean_ev, ensure_ascii=False, separators=(",", ":")) + "\n")

    user_prompt = str(task.get("prompt") or "")
    rolling_tokens = sys_tok + tools_tok + estimate_text_tokens(user_prompt)["est_tokens_conservative"]
    _append_trace(
        {
            "event": "run_start",
            "run_id": run_id,
            "task_id": task_id,
            "mode": mode,
            "memory_mode": memory_mode,
            "prefix_cache_static_system_chars": len(STATIC_SYSTEM_PROMPT_PREFIX),
            "initial_input_tokens_est": rolling_tokens,
        }
    )

    if mode == "live":
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": STATIC_SYSTEM_PROMPT_PREFIX},
            {"role": "user", "content": f"[MEMORY_MODE={memory_mode}]\n{user_prompt}"},
        ]
        for r_idx in range(1, max_tool_rounds + 1):
            t0 = time.perf_counter()
            raw_resp = _post_openai_chat(
                base_url=base_url,
                api_key=api_key,
                model=model,
                messages=messages,
                tools=openai_tools,
                timeout_s=call_timeout_s,
            )
            dt = time.perf_counter() - t0
            choice_msg = ((raw_resp.get("choices") or [{}])[0].get("message") or {})
            messages.append(choice_msg)
            tcalls = choice_msg.get("tool_calls") or []
            cassette_records.append({"round": r_idx, "assistant_message": choice_msg})

            if not tcalls:
                final_message = str(choice_msg.get("content") or "")
                if "[CLARIFICATION_REQUIRED]" in final_message:
                    stopped_for_clarification = True
                    ledger.record_decision(
                        decision_point="SPEC_BOUNDARY_CHECK",
                        candidates=["STOP_ASK_USER", "ASSUME_UNVERIFIED_DEFAULTS"],
                        selected="STOP_ASK_USER",
                        rationale="Critical electrical boundaries missing; stopped to request user clarification.",
                        evidence_refs=["trace.jsonl#clarification"],
                        verification_status="STOPPED_FOR_CLARIFICATION",
                        verifier_tool="parse_afe_spec",
                    )
                break

            guard.check_round(round_input_tokens=rolling_tokens, elapsed_s=dt)
            for tc in tcalls:
                fn = (tc.get("function") or {}).get("name", "")
                raw_args = (tc.get("function") or {}).get("arguments", "{}")
                parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args or {})
                parsed_args.setdefault("output_dir", str(work_dir / f"live_step_{r_idx}_{fn}"))
                ok, out = _invoke_mcp_tool(fn, parsed_args, r_idx * 10)
                out_str = json.dumps(out, ensure_ascii=False, separators=(",", ":"))
                rolling_tokens += estimate_text_tokens(out_str)["est_tokens_conservative"]
                tool_outputs.append({"tool": fn, "ok": ok, "output": out})
                messages.append({"role": "tool", "tool_call_id": tc.get("id", f"call_{r_idx}"), "content": out_str})
                ledger.record_decision(
                    decision_point="FINAL_SIGN_OFF" if fn == "generate_firmware_calibration" else "TOPOLOGY_SELECTION",
                    candidates=[fn, "skip_tool"],
                    selected=fn,
                    rationale=f"Model invoked {fn} during live orchestration round {r_idx}.",
                    evidence_refs=[f"trace.jsonl#round_{r_idx}_{fn}"],
                    verification_status="PASS" if ok else "REJECTED",
                    verifier_tool=fn,
                )
    else:
        if mode == "replay":
            if replay_cassette_path is None or not Path(replay_cassette_path).exists():
                raise FileNotFoundError(f"Replay cassette not found: {replay_cassette_path}")
            planned_steps = [
                json.loads(ln)
                for ln in Path(replay_cassette_path).read_text(encoding="utf-8").splitlines()
                if ln.strip()
            ]
            # Re-bind workspace output paths into the current isolated replay work_dir
            for st in planned_steps:
                args = st.get("arguments") or {}
                if "output_dir" in args:
                    args["output_dir"] = str(work_dir / Path(str(args["output_dir"])).name)
                if "memory_path" in args:
                    args["memory_path"] = str(work_dir / "isolated_mem.json")
                if "params_path" in args and "sim_pass" in str(args["params_path"]):
                    args["params_path"] = str(work_dir / "sim_pass" / "outputs" / "circuit_params.json")
                if "sim_report_path" in args and "sim_pass" in str(args["sim_report_path"]):
                    args["sim_report_path"] = str(work_dir / "sim_pass" / "outputs" / "sim_report.json")
        else:
            planned_steps = _plan_mock_or_script_turns(task, mode=mode, memory_mode=memory_mode, work_dir=work_dir)

        for idx, st in enumerate(planned_steps, 1):
            t0 = time.perf_counter()
            tname = st["tool"]
            targs = dict(st.get("arguments") or {})
            ok, out = _invoke_mcp_tool(tname, targs, idx)
            dt = time.perf_counter() - t0
            out_str = json.dumps(out, ensure_ascii=False, separators=(",", ":"))
            out_tok = estimate_text_tokens(out_str)["est_tokens_conservative"]
            rolling_tokens += out_tok
            guard.check_round(round_input_tokens=rolling_tokens, elapsed_s=dt)

            # Sanitize recorded arguments in trace/cassette so zero local user paths leak
            safe_args = {
                k: (sanitize_evidence_ref(str(v), workspace_root=work_dir) if isinstance(v, str) and ("/" in v or "\\" in v) else v)
                for k, v in targs.items()
            }
            _append_trace(
                {
                    "event": "tool_call",
                    "round": idx,
                    "tool": tname,
                    "arguments": safe_args,
                    "ok": ok,
                    "response_chars": len(out_str),
                    "response_tokens_est": out_tok,
                    "cumulative_input_tokens_est": rolling_tokens,
                    "elapsed_s": round(dt, 4),
                }
            )
            cassette_records.append(
                {
                    "tool": tname,
                    "arguments": safe_args,
                    "check_ambiguity": bool(st.get("check_ambiguity", False)),
                    "expect_reject_ledger": st.get("expect_reject_ledger"),
                    "ledger": st.get("ledger"),
                }
            )
            tool_outputs.append({"tool": tname, "ok": ok, "output": out})

            # Check missing electrical boundaries right after parse_afe_spec
            if tname == "parse_afe_spec" and st.get("check_ambiguity"):
                missing = out.get("missing_boundaries") or []
                questions = out.get("clarification_questions") or []
                core_keys = {"vcc_v", "vin_pp_v", "target_fc_hz", "target_gain_vv", "iin_max_a", "i_max_a"}
                critical_missing = [m for m in missing if str(m) in core_keys]
                if len(critical_missing) >= 2 and questions:
                    stopped_for_clarification = True
                    clarification_questions = [
                        (f"{q.get('field')}: {q.get('question')}" if isinstance(q, dict) else str(q))
                        for q in questions
                    ]
                    final_message = "[CLARIFICATION_REQUIRED]\n" + "\n".join(f"- {q}" for q in clarification_questions)
                    ledger.record_decision(
                        decision_point="SPEC_BOUNDARY_CHECK",
                        candidates=["STOP_ASK_USER", "PROCEED_WITH_UNVERIFIED_GUESS"],
                        selected="STOP_ASK_USER",
                        rationale=f"Detected {len(critical_missing)} missing electrical boundaries ({critical_missing[:3]}); halted synthesis to ask user.",
                        evidence_refs=["trace.jsonl#round_1_parse_afe_spec"],
                        verification_status="STOPPED_FOR_CLARIFICATION",
                        verifier_tool="parse_afe_spec",
                        observed_metrics={"missing_count": len(critical_missing)},
                    )
                    break

            # Two-phase hypothesis rejection recording (model proposes -> deterministic tool overturns!)
            if st.get("expect_reject_ledger"):
                rl = st["expect_reject_ledger"]
                tentative = ledger.record_decision(
                    decision_point=rl["decision_point"],
                    candidates=rl["candidates"],
                    selected=rl["selected"],
                    rationale=rl["rationale"],
                    evidence_refs=[f"trace.jsonl#round_{idx}_{tname}"],
                    verification_status="PASS",
                    verifier_tool=tname,
                )
                tool_rejected = (
                    (not ok)
                    or out.get("status") == "FAIL"
                    or out.get("verdict") == "REJECT"
                )
                art_ref = ((out.get("artifacts") or {}).get("sim_report_json")) or f"trace.jsonl#round_{idx}_{tname}"
                ledger.update_verification(
                    tentative["decision_id"],
                    status="REJECTED" if tool_rejected else "PASS",
                    verifier_tool=tname,
                    observed_metrics={
                        "status": out.get("status") or out.get("verdict"),
                        "failure_codes": out.get("failure_codes") or [f.get("code") for f in (out.get("findings") or [])],
                    },
                    additional_evidence_refs=[art_ref],
                )
            elif st.get("ledger"):
                lg = st["ledger"]
                arts = out.get("artifacts") or {}
                ev_refs = [v for v in arts.values() if isinstance(v, str) and v]
                if out.get("report_json"):
                    ev_refs.append(str(out["report_json"]))
                if not ev_refs:
                    ev_refs = [f"trace.jsonl#round_{idx}_{tname}"]
                tool_ok = ok and out.get("status", "PASS") != "FAIL" and out.get("verdict", "PASS") != "REJECT" and out.get("final_status", "PASS") != "FAIL"
                ledger.record_decision(
                    decision_point=lg["decision_point"],
                    candidates=lg["candidates"],
                    selected=lg["selected"],
                    rationale=lg["rationale"],
                    evidence_refs=ev_refs,
                    verification_status="PASS" if tool_ok else "REJECTED",
                    verifier_tool=tname,
                    observed_metrics={"tool_ok": tool_ok},
                )
            elif mode == "script":
                # Script baseline logs minimal mechanical step
                ledger.record_decision(
                    decision_point="TOPOLOGY_SELECTION",
                    candidates=[tname],
                    selected=tname,
                    rationale=f"Fixed script baseline executed {tname} without dynamic boundary check.",
                    evidence_refs=[f"trace.jsonl#round_{idx}_{tname}"],
                    verification_status="PASS" if (ok and out.get("status", "PASS") != "FAIL") else "REJECTED",
                    verifier_tool=tname,
                )

        if not stopped_for_clarification:
            final_message = f"[COMPLETED] Executed {len(tool_outputs)} deterministic MCP steps in mode={mode} (memory={memory_mode})."

    if record_cassette_path is not None:
        rc_p = Path(record_cassette_path)
        rc_p.parent.mkdir(parents=True, exist_ok=True)
        rc_p.write_text(
            "\n".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) for r in cassette_records) + "\n",
            encoding="utf-8",
            newline="\n",
        )

    ledger_val = validate_decision_ledger(ledger_path)
    summary = {
        "run_id": run_id,
        "task_id": task_id,
        "mode": mode,
        "memory_mode": memory_mode,
        "rounds_used": guard.rounds_used,
        "cumulative_input_tokens_est": rolling_tokens,
        "stopped_for_clarification": stopped_for_clarification,
        "clarification_questions": clarification_questions,
        "final_message": final_message,
        "ledger_validation": ledger_val,
        "tool_calls_summary": [
            {
                "tool": x["tool"],
                "ok": x["ok"],
                "status": x["output"].get("status") or x["output"].get("verdict") or x["output"].get("final_status") or "OK",
            }
            for x in tool_outputs
        ],
        "last_tool_output": tool_outputs[-1]["output"] if tool_outputs else {},
        "all_tool_outputs": [x["output"] for x in tool_outputs],
        "elapsed_s": round(time.perf_counter() - t_run0, 3),
        "artifacts": {
            "decisions_jsonl": sanitize_evidence_ref(ledger_path.as_posix(), workspace_root=work_dir),
            "trace_jsonl": sanitize_evidence_ref(trace_path.as_posix(), workspace_root=work_dir),
        },
    }
    (work_dir / "run_summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return summary


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="AFE-Pilot v3.0 Model-Agnostic Agent Runner & Decision Ledger.")
    parser.add_argument("--prompt", type=str, default="设计 5V 单电源、增益 50 倍、1kHz 低通模拟前端（输入 84mVpp）并生成校准驱动")
    parser.add_argument("--task-id", type=str, default="cli_task")
    parser.add_argument("--mode", choices=["mock", "replay", "script", "live"], default="mock")
    parser.add_argument("--memory", choices=["off", "on"], default="off", help="Default 'off' for unbiased evaluation.")
    parser.add_argument("--allow-defaults", action="store_true", help="Authorize engineering defaults when boundaries omitted.")
    parser.add_argument("--work-dir", type=Path, default=PROJECT_ROOT / "workspace" / "agent_runs" / "latest")
    parser.add_argument("--record-cassette", type=Path, default=None)
    parser.add_argument("--replay", type=Path, default=None, help="Path to cassette.jsonl when --mode replay")
    parser.add_argument("--base-url", type=str, default=os.environ.get("OPENAI_BASE_URL", DEFAULT_OLLAMA_BASE_URL))
    parser.add_argument("--model", type=str, default=os.environ.get("OPENAI_MODEL", DEFAULT_OLLAMA_MODEL))
    parser.add_argument("--max-tool-rounds", type=int, default=6)
    args = parser.parse_args(argv)

    res = run_agent_task(
        {"task_id": args.task_id, "prompt": args.prompt, "context": {"allow_defaults": args.allow_defaults}},
        work_dir=args.work_dir,
        mode=args.mode,
        memory_mode=args.memory,
        max_tool_rounds=args.max_tool_rounds,
        record_cassette_path=args.record_cassette,
        replay_cassette_path=args.replay,
        base_url=args.base_url,
        model=args.model,
        api_key=os.environ.get("OPENAI_API_KEY", ""),
    )
    print(json.dumps({k: v for k, v in res.items() if k != "all_tool_outputs"}, indent=2, ensure_ascii=False))
    return 0 if res["ledger_validation"]["valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
