"""Unit & ngspice behavioral verification tests for engine/calc_afe.py and engine/netlist_gen.py."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from engine.calc_afe import AFESpec, design_afe
from engine.netlist_gen import generate_netlist_text


def _find_ngspice() -> str:
    exe = shutil.which("ngspice")
    if exe:
        return exe
    fallback = Path.home() / "tools" / "Spice64" / "bin" / "ngspice.exe"
    if fallback.exists():
        return str(fallback)
    pytest.skip("ngspice executable not found")


def _run_cir(tmp_path: Path, cir_text: str, name: str = "test.cir") -> str:
    cir_path = tmp_path / name
    cir_path.write_text(cir_text, encoding="utf-8")
    proc = subprocess.run(
        [_find_ngspice(), "-b", name],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    assert proc.returncode == 0, f"ngspice failed (rc={proc.returncode}):\n{combined}"
    assert "error:" not in combined.lower(), f"ngspice error in output:\n{combined}"
    assert "stepping failed" not in combined.lower(), f"convergence stepping warning:\n{combined}"
    return combined


def _extract_metric(text: str, key: str) -> float:
    m = re.search(rf"{re.escape(key)}\s*=\s*([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)", text)
    assert m is not None, f"Metric `{key}` not found in ngspice output:\n{text}"
    return float(m.group(1))


def test_typical_afe_calculation_and_spice_loop(tmp_path: Path) -> None:
    spec = AFESpec(
        vin_pp_v=0.02,
        f_sig_min_hz=100.0,
        f_sig_max_hz=100.0,
        f_test_hz=100.0,
        target_gain_vv=50.0,
        target_fc_hz=1000.0,
        vcc_v=5.0,
        target_vbias_v=2.5,
        opamp="auto",
    )
    params = design_afe(spec)
    assert params["prechecks"]["overall_pass"] is True
    assert params["opamp"]["part_name"] == "MCP6002"
    assert abs(params["stages"]["stage1_noninv_amp"]["gain_error_pct"]) < 2.0
    assert abs(params["stages"]["stage2_sallen_key_lpf"]["fc_error_pct"]) < 2.0
    assert abs(params["stages"]["stage2_sallen_key_lpf"]["q_error_pct"]) < 2.0

    cir_text = generate_netlist_text(params)
    out = _run_cir(tmp_path, cir_text, "typical.cir")

    v_out_dc = _extract_metric(out, "v(out)")
    gain_out_db = _extract_metric(out, "gain_out_pb_db")
    f_3db_hz = _extract_metric(out, "f_3db_hz")
    vout_pp = _extract_metric(out, "vout_pp")

    assert abs(v_out_dc - 2.5) < 0.01
    assert abs(gain_out_db - params["stages"]["stage1_noninv_amp"]["gain_actual_db"]) < 0.2
    assert abs(f_3db_hz - 1000.0) / 1000.0 < 0.02
    assert 0.95 <= vout_pp <= 1.03


def test_lm358_exposes_real_positive_rail_clipping(tmp_path: Path) -> None:
    # 5V supply, Vbias=2.5V, expected 3.0 Vpp -> [1.0V, 4.0V]; LM358 VOH ~ 3.5V MUST clip!
    spec = AFESpec(
        vin_pp_v=0.06,
        f_sig_min_hz=100.0,
        f_sig_max_hz=100.0,
        f_test_hz=100.0,
        target_gain_vv=50.0,
        target_fc_hz=1000.0,
        vcc_v=5.0,
        target_vbias_v=2.5,
        opamp="LM358",
    )
    params = design_afe(spec)
    assert params["prechecks"]["swing"]["clipping_risk"] is True
    assert params["prechecks"]["overall_pass"] is False

    cir_text = generate_netlist_text(params)
    out = _run_cir(tmp_path, cir_text, "lm358_clip.cir")

    vout_max = _extract_metric(out, "vout_max")
    vout_min = _extract_metric(out, "vout_min")
    # Real LM358 clips near Vcc - 1.5V = 3.5V instead of reaching 4.0V
    assert vout_max <= 3.55, f"Expected LM358 clipping <= 3.55V, got {vout_max}V"
    assert vout_min <= 1.15


def test_gbw_precheck_and_real_bandwidth_rolloff(tmp_path: Path) -> None:
    # Gain=200x with 1 MHz GBW -> Stage-1 f_cl = 5 kHz, insufficient for fc=5 kHz target
    spec = AFESpec(
        vin_pp_v=0.005,
        f_sig_min_hz=100.0,
        f_sig_max_hz=5000.0,
        f_test_hz=100.0,
        target_gain_vv=200.0,
        target_fc_hz=5000.0,
        vcc_v=5.0,
        target_vbias_v=2.5,
        opamp="MCP6002",
    )
    params = design_afe(spec)
    assert params["prechecks"]["gbw"]["ok"] is False
    assert params["prechecks"]["overall_pass"] is False

    cir_text = generate_netlist_text(params)
    out = _run_cir(tmp_path, cir_text, "gbw_rolloff.cir")

    # Because Stage-1 rolls off around ~5 kHz AND Stage-2 Butterworth is at 5 kHz,
    # combined -3dB cutoff must drop well below 5 kHz (around ~3.5-4.0 kHz)
    f_3db_hz = _extract_metric(out, "f_3db_hz")
    assert f_3db_hz < 4300.0, f"Expected real GBW rolloff pulling f_3db < 4300 Hz, got {f_3db_hz} Hz"
