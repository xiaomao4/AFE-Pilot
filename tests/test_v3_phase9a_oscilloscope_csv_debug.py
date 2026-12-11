"""End-to-end regression tests for AFE-Pilot v2.0 Phase 9A:
  1. Multi-vendor oscilloscope CSV parser (Rigol / Tektronix / Keysight / generic + SI unit scaling + HF oscillation)
  2. Real ngspice-47 waveform CSV -> FFT THD / clipping -> Bench-to-SPICE inversion across 3 faults + healthy baseline
  3. Separate per-probe CSV file ingestion (`probe_csvs={TP_VBIAS, TP_S1, TP_VOUT}`)
  4. Default Phase 9A deliverables (`outputs/bench_csv_diagnosis_report.json` & `.png`) + SKILL/AGENTS zero path leaks
  5. Live stdio MCP Server 13-tool handshake & Tool #13 `diagnose_oscilloscope_csv` invocation
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

import numpy as np

from engine.bench_debugger import (
    DEFAULT_CSV_PLOT_PATH,
    DEFAULT_CSV_REPORT_PATH,
    diagnose_from_oscilloscope_csv,
    export_hypothesis_waveform_to_csv,
)
from engine.oscilloscope_parser import analyze_waveform_channel, parse_oscilloscope_csv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LEAK_PATTERNS = [
    re.compile(r"[A-Za-z]:[/\\]Users[/\\]", re.IGNORECASE),
    re.compile(r"[A-Za-z]:[/\\]ProgramData[/\\]", re.IGNORECASE),
    re.compile(r"file:///", re.IGNORECASE),
]


def _assert_no_path_leaks(text: str, label: str) -> None:
    for pat in LEAK_PATTERNS:
        m = pat.search(text)
        assert m is None, f"Local absolute path leak in {label}: {m.group(0)!r}"


def _send_ndjson(proc: subprocess.Popen[bytes], payload: dict[str, Any], *, expect_reply: bool = True) -> dict[str, Any] | None:
    assert proc.stdin is not None and proc.stdout is not None
    raw = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    proc.stdin.write(raw)
    proc.stdin.flush()
    if not expect_reply:
        return None
    line = proc.stdout.readline()
    assert line, "MCP server closed stdout unexpectedly"
    return json.loads(line.decode("utf-8"))


def test_oscilloscope_parser_rigol_tektronix_keysight_and_units(tmp_path: Path) -> None:
    """Verify Rigol, Tektronix, Keysight (ms/mV), and HF oscillation detection all work accurately."""
    # 1. Rigol / Tektronix / Keysight exports generated from real ngspice-47 NOMINAL_HEALTHY
    for fmt in ("rigol", "tektronix", "keysight"):
        csv_p = tmp_path / f"healthy_{fmt}.csv"
        export_hypothesis_waveform_to_csv("NOMINAL_HEALTHY", csv_p, vendor_format=fmt, seed=11)
        parsed = parse_oscilloscope_csv(csv_p)
        assert parsed["format_detected"] == fmt
        assert parsed["sample_count"] == 1600
        assert set(parsed["channel_names"]) == {"TP_VBIAS", "TP_S1", "TP_VOUT"}

        an_out = analyze_waveform_channel(parsed["time_s"], parsed["channels"]["TP_VOUT"], expected_freq_hz=100.0)
        assert abs(an_out["dc_v"] - 2.5) < 0.12
        assert 3.8 < an_out["vpp_v"] < 4.5
        assert abs(an_out["fundamental_hz"] - 100.0) < 2.0
        assert an_out["thd_pct"] < 1.0
        assert an_out["clipping_top"] is False
        assert an_out["clipping_bottom"] is False
        assert an_out["high_freq_oscillation"] is False

    # 2. High-frequency parasitic oscillation detection (100Hz carrier + 12kHz oscillation burst)
    fs = 100_000.0
    t = np.arange(0, 4000) / fs
    v_osc = 2.5 + 1.0 * np.sin(2.0 * math.pi * 100.0 * t) + 0.35 * np.sin(2.0 * math.pi * 12_000.0 * t)
    an_hf = analyze_waveform_channel(t, v_osc, expected_freq_hz=100.0)
    assert an_hf["high_freq_oscillation"] is True
    assert an_hf["hf_energy_ratio"] >= 0.04


def test_bench_csv_inversion_three_real_faults_and_healthy(tmp_path: Path) -> None:
    """Run real ngspice-47 CSV exports through FFT parser & Bench-to-SPICE inversion for 3 faults + healthy."""
    mem_path = PROJECT_ROOT / "memory" / "lessons_learned.json"
    parts_path = PROJECT_ROOT / "configs" / "jlc_basic_parts.json"
    mem_before = mem_path.read_bytes()
    parts_before = parts_path.read_bytes()

    cases = [
        ("WRONG_OPAMP_NON_R2R_CLIPPING", "rigol", True, False, 15.0),
        ("VBIAS_DIVIDER_FAULT_LOW", "tektronix", False, True, 5.0),
        ("GAIN_RESISTOR_WRONG_DECADE_LOW", "keysight", False, False, 0.0),
        ("NOMINAL_HEALTHY", "generic", False, False, 0.0),
    ]

    for hyp_id, fmt, exp_clip_top, exp_clip_bot, min_thd in cases:
        cdir = tmp_path / hyp_id
        csv_p = cdir / f"capture_{fmt}.csv"
        export_hypothesis_waveform_to_csv(hyp_id, csv_p, vendor_format=fmt, seed=42)
        out_json = cdir / "diag.json"
        out_png = cdir / "diag.png"

        res = diagnose_from_oscilloscope_csv(
            csv_path=csv_p,
            vcc_v=5.0,
            vin_pp_v=0.084,
            freq_hz=100.0,
            work_dir=cdir / "sim_work",
            out_json=out_json,
            out_png=out_png,
        )

        assert out_json.exists() and out_json.stat().st_size > 1000
        assert out_png.exists() and out_png.stat().st_size > 20_000
        assert res["top_diagnosis"]["hypothesis_id"] == hyp_id, (
            f"Expected {hyp_id} ({fmt}), got {res['top_diagnosis']}"
        )

        vo = res["waveform_analysis"]["TP_VOUT"]
        assert vo["clipping_top"] is exp_clip_top
        assert vo["clipping_bottom"] is exp_clip_bot
        if min_thd > 0:
            assert vo["thd_pct"] >= min_thd
        if hyp_id == "NOMINAL_HEALTHY":
            assert vo["thd_pct"] < 1.0
            assert res["top_diagnosis"]["is_healthy"] is True

    # Strict isolation: repo memory and parts catalog untouched
    assert mem_path.read_bytes() == mem_before
    assert parts_path.read_bytes() == parts_before


def test_per_probe_separate_csv_files_inversion(tmp_path: Path) -> None:
    """Verify separate per-probe CSV ingestion (`probe_csvs`) merges channels and inverts accurately."""
    multi_csv = tmp_path / "lm358_multi.csv"
    export_hypothesis_waveform_to_csv("WRONG_OPAMP_NON_R2R_CLIPPING", multi_csv, vendor_format="generic", seed=7)
    parsed = parse_oscilloscope_csv(multi_csv)
    t_arr = parsed["time_s"]

    probe_files: dict[str, Path] = {}
    for tp in ("TP_VBIAS", "TP_S1", "TP_VOUT"):
        p = tmp_path / f"{tp.lower()}.csv"
        lines = [f"Time (ms),{tp} (V)"]
        v_arr = parsed["channels"][tp]
        for tv, vv in zip(t_arr, v_arr):
            lines.append(f"{tv*1e3:.6f},{vv:.6f}")
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        probe_files[tp] = p

    res = diagnose_from_oscilloscope_csv(
        probe_csvs=probe_files,
        vcc_v=5.0,
        vin_pp_v=0.084,
        freq_hz=100.0,
        work_dir=tmp_path / "work",
    )
    assert res["top_diagnosis"]["hypothesis_id"] == "WRONG_OPAMP_NON_R2R_CLIPPING"
    assert res["waveform_analysis"]["TP_VOUT"]["clipping_top"] is True


def test_default_phase9a_deliverables_and_zero_path_leaks() -> None:
    """Verify default Phase 9A JSON/PNG deliverables and updated SKILL.md / AGENTS.md have zero path leaks."""
    assert DEFAULT_CSV_REPORT_PATH.exists() and DEFAULT_CSV_REPORT_PATH.stat().st_size > 1500
    assert DEFAULT_CSV_PLOT_PATH.exists() and DEFAULT_CSV_PLOT_PATH.stat().st_size > 25_000

    rep_txt = DEFAULT_CSV_REPORT_PATH.read_text(encoding="utf-8")
    _assert_no_path_leaks(rep_txt, "outputs/bench_csv_diagnosis_report.json")
    rep = json.loads(rep_txt)
    assert rep["top_diagnosis"]["hypothesis_id"] == "WRONG_OPAMP_NON_R2R_CLIPPING"
    assert rep["waveform_analysis"]["TP_VOUT"]["clipping_top"] is True
    assert rep["waveform_analysis"]["TP_VOUT"]["thd_pct"] > 15.0

    for doc_name in ("SKILL.md", "AGENTS.md"):
        doc_txt = (PROJECT_ROOT / doc_name).read_text(encoding="utf-8")
        _assert_no_path_leaks(doc_txt, doc_name)
        assert "diagnose_oscilloscope_csv" in doc_txt
        m_cnt = re.search(r"(\d+)\s*个", doc_txt)
        assert m_cnt is not None and int(m_cnt.group(1)) >= 13


def test_mcp_server_13_tools_and_phase9a_stdio_call(tmp_path: Path) -> None:
    """Start real stdio MCP server, confirm 13 tools registered, and invoke Tool #13 end-to-end."""
    sample_csv = tmp_path / "rigol_fault.csv"
    export_hypothesis_waveform_to_csv("WRONG_OPAMP_NON_R2R_CLIPPING", sample_csv, vendor_format="rigol", seed=99)

    proc = subprocess.Popen(
        [sys.executable, "-m", "engine.mcp_server"],
        cwd=str(PROJECT_ROOT),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        init_resp = _send_ndjson(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "pytest", "version": "1.0"}},
            },
        )
        assert init_resp is not None and "result" in init_resp

        list_resp = _send_ndjson(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert list_resp is not None
        tools = list_resp["result"]["tools"]
        names = {t["name"] for t in tools}
        assert len(tools) >= 13
        assert "diagnose_oscilloscope_csv" in names

        call_resp = _send_ndjson(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "diagnose_oscilloscope_csv",
                    "arguments": {
                        "csv_path": str(sample_csv),
                        "vcc_v": 5.0,
                        "vin_pp_v": 0.084,
                        "freq_hz": 100.0,
                        "output_dir": str(tmp_path / "mcp_out"),
                    },
                },
            },
        )
        assert call_resp is not None and "result" in call_resp
        assert call_resp["result"].get("isError") is False
        payload = json.loads(call_resp["result"]["content"][0]["text"])
        assert payload["top_diagnosis"]["hypothesis_id"] == "WRONG_OPAMP_NON_R2R_CLIPPING"
        assert payload["waveform_analysis"]["TP_VOUT"]["clipping_top"] is True
        assert (tmp_path / "mcp_out" / "bench_csv_diagnosis_plot.png").exists()
    finally:
        if proc.stdin:
            proc.stdin.close()
        proc.wait(timeout=10)
