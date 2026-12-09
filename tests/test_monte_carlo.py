"""Unit & ngspice integration tests for Stage-5 .noise/SNR analysis and Monte Carlo Cost-vs-Yield optimizer."""

from __future__ import annotations

import json
import math
from pathlib import Path

from engine.calc_afe import AFESpec, design_afe
from engine.monte_carlo import optimize_production_yield, run_monte_carlo
from engine.netlist_gen import generate_netlist_text
from engine.verify_sim import run_verify_and_plot


def test_noise_analysis_and_snr_in_sim_report(tmp_path: Path) -> None:
    spec = AFESpec(
        vin_pp_v=0.084,
        f_sig_min_hz=100.0,
        f_sig_max_hz=100.0,
        f_test_hz=100.0,
        target_gain_vv=50.0,
        target_fc_hz=1000.0,
        vcc_v=5.0,
        target_vbias_v=2.5,
        opamp="MCP6002",
    )
    params = design_afe(spec)
    cir_path = tmp_path / "afe_noise.cir"
    cir_path.write_text(generate_netlist_text(params), encoding="utf-8")

    report = run_verify_and_plot(
        params=params,
        cir_path=cir_path,
        report_path=tmp_path / "sim_report.json",
        bode_png_path=tmp_path / "bode.png",
        tran_png_path=tmp_path / "tran.png",
    )
    assert report["status"] == "PASS"
    noise = report["noise"]
    assert math.isfinite(noise["v_noise_out_total_rms_uv"]) and noise["v_noise_out_total_rms_uv"] > 10.0
    assert math.isfinite(noise["passband_noise_out_rms_uv"]) and noise["passband_noise_out_rms_uv"] > 5.0
    assert math.isfinite(noise["snr_total_db"]) and 40.0 < noise["snr_total_db"] < 120.0
    assert report["metrics"]["snr_total_db"] == noise["snr_total_db"]


def test_monte_carlo_sensitivity_and_cost_yield_optimization(tmp_path: Path) -> None:
    spec = AFESpec(
        vin_pp_v=0.084,
        f_sig_min_hz=100.0,
        f_sig_max_hz=100.0,
        f_test_hz=100.0,
        target_gain_vv=50.0,
        target_fc_hz=1000.0,
        vcc_v=5.0,
        target_vbias_v=2.5,
        opamp="MCP6002",
    )
    params = design_afe(spec)

    hist_png = tmp_path / "mc_yield_hist.png"
    rep_json = tmp_path / "mc_cost_yield_report.json"
    rep = optimize_production_yield(
        params,
        target_yield_pct=95.0,
        n_runs=60,
        seed=42,
        hist_png_path=hist_png,
        report_path=rep_json,
    )

    assert rep["status"] == "PASS"
    tbl = rep["comparison_table"]
    assert tbl["baseline_low_cost"]["joint_yield_pct"] < 95.0
    assert tbl["optimized_selective_1pct"]["joint_yield_pct"] >= 95.0
    # Selective upgrade must cost strictly less than brute-force all-1%
    assert tbl["optimized_selective_1pct"]["passive_bom_cny"] < tbl["brute_force_all_1pct_ref"]["passive_bom_cny"]
    assert hist_png.exists() and hist_png.stat().st_size > 10_000
    assert rep_json.exists()
