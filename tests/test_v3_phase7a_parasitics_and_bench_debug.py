"""Phase 7A regression tests: PCB high-Z parasitic back-annotation + ngspice-47 post-layout self-healing,
Bench-to-SPICE 9-hypothesis physical fault inversion, and MCP Server tools #10 & #11 (total 11 tools)."""

from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

from engine.bench_debugger import DEFAULT_PARAMS_PATH, diagnose_bench_measurements
from engine.calc_afe import DEFAULT_PARTS_PATH, PROJECT_ROOT
from engine.memory_store import DEFAULT_MEMORY_PATH
from engine.parasitic_backannotator import (
    DEFAULT_PCB_META_PATH,
    STACKUP_PRESETS,
    extract_net_parasitics,
    run_full_parasitic_backannotation,
    run_standard_afe_post_layout,
    run_tia_post_layout_self_heal,
)

LOCAL_ABS_LEAK_PATTERNS = [
    re.compile(r"[A-Za-z]:[\\/]+Users[\\/]", re.IGNORECASE),
    re.compile(r"D:[\\/]+vscode[\\/]", re.IGNORECASE),
    re.compile(r"file:///", re.IGNORECASE),
]


def test_parasitic_extractor_reads_real_pcb_layout_meta() -> None:
    """Extract high-Z node parasitics directly from real 50x40mm PCB metadata and verify 4L > 2L capacitance."""
    pcb_meta = json.loads(DEFAULT_PCB_META_PATH.read_text(encoding="utf-8"))
    nets = ["S1_INN", "S1_INP", "SK_MID", "S2_INP"]

    ext_2l = extract_net_parasitics(pcb_meta, target_nets=nets, stackup=STACKUP_PRESETS["jlcpcb_2layer_1p6mm"])
    ext_4l = extract_net_parasitics(pcb_meta, target_nets=nets, stackup=STACKUP_PRESETS["jlcpcb_4layer_7628"])

    assert set(ext_2l["nodes"].keys()) == set(nets)
    for n in nets:
        n2 = ext_2l["nodes"][n]
        n4 = ext_4l["nodes"][n]
        assert n2["pad_count"] == 3
        assert n2["effective_trace_mm"] > 5.0
        assert 0.2 < n2["c_par_total_pf"] < 5.0
        assert n4["c_par_total_pf"] > n2["c_par_total_pf"] * 2.0


def test_parasitic_backannotation_tia_peaking_detection_and_auto_heal(tmp_path: Path) -> None:
    """Verify real ngspice-47 detects TIA post-layout peaking (>1.5 dB) and auto-heals via C_f compensation."""
    res = run_tia_post_layout_self_heal(
        stackup=STACKUP_PRESETS["jlcpcb_4layer_7628"],
        auto_compensate=True,
        work_dir=tmp_path / "tia_work",
    )
    assert res["extraction"]["nodes"]["SUM_N"]["c_par_total_pf"] > 15.0
    assert res["pre_layout"]["peaking_db"] < 1.5
    assert res["post_layout"]["peaking_db"] > 1.5
    assert res["peaking_alert_triggered"] is True
    assert res["self_heal_status"] == "HEALED"
    assert res["compensated"] is not None
    assert res["compensated"]["cf_pf"] > res["pre_layout"]["cf_pf"]
    assert res["compensated"]["peaking_db"] < 1.5
    assert res["compensated"]["step_overshoot_pct"] < res["post_layout"]["step_overshoot_pct"]
    assert res["mitigation_recommendations"]["max_recommended_trace_mm"] > 0.0

    # Full report + Bode PNG generation in tmp_path
    full_rep = run_full_parasitic_backannotation(
        topology="both",
        out_json=tmp_path / "par_report.json",
        out_png=tmp_path / "par_bode.png",
        work_dir=tmp_path / "full_work",
    )
    assert full_rep["standard_afe_post_layout"]["status"] == "PASS"
    assert full_rep["tia_post_layout"]["self_heal_status"] == "HEALED"
    assert (tmp_path / "par_report.json").exists()
    assert (tmp_path / "par_bode.png").exists() and (tmp_path / "par_bode.png").stat().st_size > 20_000


def test_parasitic_backannotation_standard_afe_real_board(tmp_path: Path) -> None:
    """Run real ngspice-47 Pre-Layout vs Post-Layout check on the actual 50x40mm AFE board."""
    pcb_meta = json.loads(DEFAULT_PCB_META_PATH.read_text(encoding="utf-8"))
    params = json.loads(DEFAULT_PARAMS_PATH.read_text(encoding="utf-8"))
    res = run_standard_afe_post_layout(
        pcb_meta,
        params,
        stackup=STACKUP_PRESETS["jlcpcb_2layer_1p6mm"],
        work_dir=tmp_path / "std_work",
    )
    assert res["status"] == "PASS"
    assert res["post_layout_alert"] is False
    assert abs(res["deltas"]["delta_fc_pct"]) < 1.0
    assert res["post_layout"]["fc_hz"] > 900.0
    assert res["post_layout"]["peaking_db"] < 0.5


def test_bench_debugger_inverts_three_distinct_real_faults_and_healthy(tmp_path: Path) -> None:
    """Verify Bench-to-SPICE real ngspice-47 fault inversion achieves 4/4 Top-1 accuracy across distinct bench scenarios."""
    scenarios = [
        (
            "WRONG_OPAMP_NON_R2R_CLIPPING",
            {
                "stimulus": {"vcc_v": 5.0, "vin_pp_v": 0.084, "freq_hz": 100.0},
                "probes": {
                    "TP_VBIAS": {"dc_v": 2.50},
                    "TP_S1": {"dc_v": 2.50, "vpp_v": 3.05, "vmax_v": 3.49, "vmin_v": 0.44, "clipping_top": True, "clipping_bottom": False},
                    "TP_VOUT": {"dc_v": 2.50, "vpp_v": 3.04, "vmax_v": 3.49, "vmin_v": 0.45, "clipping_top": True, "clipping_bottom": False},
                },
                "symptoms": ["flat_top_clipping"],
            },
        ),
        (
            "VBIAS_DIVIDER_FAULT_LOW",
            {
                "stimulus": {"vcc_v": 5.0, "vin_pp_v": 0.084, "freq_hz": 100.0},
                "probes": {
                    "TP_VBIAS": {"dc_v": 0.46},
                    "TP_S1": {"dc_v": 0.46, "vpp_v": 2.45, "vmax_v": 2.48, "vmin_v": 0.03, "clipping_top": False, "clipping_bottom": True},
                    "TP_VOUT": {"dc_v": 0.46, "vpp_v": 2.42, "vmax_v": 2.45, "vmin_v": 0.03, "clipping_top": False, "clipping_bottom": True},
                },
                "symptoms": ["bottom_clipping"],
            },
        ),
        (
            "GAIN_RESISTOR_WRONG_DECADE_LOW",
            {
                "stimulus": {"vcc_v": 5.0, "vin_pp_v": 0.084, "freq_hz": 100.0},
                "probes": {
                    "TP_VBIAS": {"dc_v": 2.50},
                    "TP_S1": {"dc_v": 2.50, "vpp_v": 0.49, "vmax_v": 2.75, "vmin_v": 2.25, "clipping_top": False, "clipping_bottom": False},
                    "TP_VOUT": {"dc_v": 2.50, "vpp_v": 0.49, "vmax_v": 2.75, "vmin_v": 2.25, "clipping_top": False, "clipping_bottom": False},
                },
                "symptoms": ["gain_too_low"],
            },
        ),
        (
            "NOMINAL_HEALTHY",
            {
                "stimulus": {"vcc_v": 5.0, "vin_pp_v": 0.084, "freq_hz": 100.0},
                "probes": {
                    "TP_VBIAS": {"dc_v": 2.50},
                    "TP_S1": {"dc_v": 2.50, "vpp_v": 4.16, "vmax_v": 4.58, "vmin_v": 0.42, "clipping_top": False, "clipping_bottom": False},
                    "TP_VOUT": {"dc_v": 2.50, "vpp_v": 4.16, "vmax_v": 4.58, "vmin_v": 0.42, "clipping_top": False, "clipping_bottom": False},
                },
            },
        ),
    ]

    for expected_id, meas in scenarios:
        diag = diagnose_bench_measurements(meas, top_k=3, work_dir=tmp_path / expected_id)
        assert diag["hypotheses_evaluated"] == 9
        assert diag["simulator"] == "ngspice-47"
        top = diag["top_diagnosis"]
        assert top["hypothesis_id"] == expected_id, f"Expected {expected_id}, got {top}"
        assert top["confidence_pct"] > 40.0
        assert len(top["next_probe_verification"]) > 10
        assert len(top["rework_action"]) > 10
        assert len(diag["ranked_candidates"]) == 3


def _send_ndjson(proc: subprocess.Popen[bytes], payload: dict[str, Any]) -> dict[str, Any]:
    assert proc.stdin is not None and proc.stdout is not None
    proc.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
    proc.stdin.flush()
    line = proc.stdout.readline()
    assert line, "MCP server closed stdout unexpectedly"
    return json.loads(line.decode("utf-8"))


def test_mcp_server_11_tools_and_phase7a_stdio_calls(tmp_path: Path) -> None:
    """Spawn real engine.mcp_server over stdio, verify 11 tools, invoke #10 & #11 in tmp_path, and verify zero leaks/mutation."""
    mem_before = DEFAULT_MEMORY_PATH.read_bytes() if DEFAULT_MEMORY_PATH.exists() else None
    wl_before = DEFAULT_PARTS_PATH.read_bytes()

    proc = subprocess.Popen(
        [sys.executable, "-m", "engine.mcp_server"],
        cwd=str(PROJECT_ROOT),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        _send_ndjson(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        list_resp = _send_ndjson(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = list_resp["result"]["tools"]
        names = {t["name"] for t in tools}
        assert len(tools) >= 11
        assert "back_annotate_pcb_parasitics" in names
        assert "diagnose_bench_measurements" in names

        # Tool #10: back_annotate_pcb_parasitics
        r10 = _send_ndjson(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "back_annotate_pcb_parasitics",
                    "arguments": {"topology": "both", "output_dir": str(tmp_path / "mcp_par")},
                },
            },
        )
        assert r10["result"]["isError"] is False
        s10 = r10["result"]["structuredContent"]
        assert s10["tia_post_layout"]["self_heal_status"] == "HEALED"
        assert s10["standard_afe_post_layout"]["status"] == "PASS"

        # Tool #11: diagnose_bench_measurements
        r11 = _send_ndjson(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "diagnose_bench_measurements",
                    "arguments": {
                        "measurements": {
                            "stimulus": {"vcc_v": 5.0, "vin_pp_v": 0.084, "freq_hz": 100.0},
                            "probes": {
                                "TP_VBIAS": {"dc_v": 2.50},
                                "TP_S1": {"dc_v": 2.50, "vpp_v": 3.05, "vmax_v": 3.49, "vmin_v": 0.44, "clipping_top": True},
                                "TP_VOUT": {"dc_v": 2.50, "vpp_v": 3.04, "vmax_v": 3.49, "vmin_v": 0.45, "clipping_top": True},
                            },
                        },
                        "output_dir": str(tmp_path / "mcp_bench"),
                    },
                },
            },
        )
        assert r11["result"]["isError"] is False
        s11 = r11["result"]["structuredContent"]
        assert s11["top_diagnosis"]["hypothesis_id"] == "WRONG_OPAMP_NON_R2R_CLIPPING"
    finally:
        if proc.stdin:
            proc.stdin.close()
        proc.wait(timeout=15)
        assert proc.returncode == 0

    # Strict isolation: repo memory & whitelist byte-for-byte untouched
    if mem_before is not None:
        assert DEFAULT_MEMORY_PATH.read_bytes() == mem_before
    assert DEFAULT_PARTS_PATH.read_bytes() == wl_before

    # Zero local path leaks in updated Phase 7A files
    for rel in (
        "SKILL.md",
        "AGENTS.md",
        "engine/parasitic_backannotator.py",
        "engine/bench_debugger.py",
        "engine/mcp_server.py",
    ):
        txt = (PROJECT_ROOT / rel).read_text(encoding="utf-8")
        for pat in LOCAL_ABS_LEAK_PATTERNS:
            assert pat.search(txt) is None, f"Absolute path leak in {rel}"
