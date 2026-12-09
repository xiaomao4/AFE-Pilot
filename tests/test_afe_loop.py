"""End-to-end closed-loop self-healing tests for engine/run_sim.py, verify_sim.py, and afe_loop.py."""

from __future__ import annotations

from pathlib import Path

from engine.afe_loop import run_afe_loop
from engine.calc_afe import AFESpec


def test_self_heal_lm358_rail_clipping_to_mcp6002(tmp_path: Path) -> None:
    """5V / 4.2Vpp case: LM358 must fail Iter 1 with high-rail clipping, then heal via MCP6002 in Iter 2."""
    spec = AFESpec(
        vin_pp_v=0.084,
        f_sig_min_hz=100.0,
        f_sig_max_hz=100.0,
        f_test_hz=100.0,
        target_gain_vv=50.0,
        target_fc_hz=1000.0,
        vcc_v=5.0,
        target_vbias_v=2.5,
        opamp="LM358",
    )
    res = run_afe_loop(
        initial_spec=spec,
        work_dir=tmp_path / "work",
        outputs_dir=tmp_path / "outputs",
        max_iters=5,
    )
    assert res["final_status"] == "PASS"
    assert res["total_iterations"] == 2

    iter1 = res["history"][0]
    iter2 = res["history"][1]
    assert iter1["status"] == "FAIL"
    assert iter1["opamp"] == "LM358"
    assert "CLIPPING_HIGH_RAIL" in iter1["failure_codes"]
    assert iter1["metrics"]["thd_pct"] > 10.0

    assert iter2["status"] == "PASS"
    assert iter2["opamp"] == "MCP6002"
    assert iter2["metrics"]["thd_pct"] < 1.0
    assert 4.0 <= iter2["metrics"]["vout_pp_v"] <= 4.35
    assert (tmp_path / "outputs" / "bode_plot.png").stat().st_size > 10_000
    assert (tmp_path / "outputs" / "transient_plot.png").stat().st_size > 10_000
    assert (tmp_path / "outputs" / "sim_report.json").exists()


def test_self_heal_asymmetric_bias_recentering(tmp_path: Path) -> None:
    """MCP6002 with off-center Vbias=3.7V clips high rail -> auto-recenters Vbias to 2.5V -> PASS."""
    spec = AFESpec(
        vin_pp_v=0.06,
        f_sig_min_hz=100.0,
        f_sig_max_hz=100.0,
        f_test_hz=100.0,
        target_gain_vv=50.0,
        target_fc_hz=1000.0,
        vcc_v=5.0,
        target_vbias_v=3.7,
        opamp="MCP6002",
    )
    res = run_afe_loop(
        initial_spec=spec,
        work_dir=tmp_path / "work",
        outputs_dir=tmp_path / "outputs",
        max_iters=5,
    )
    assert res["final_status"] == "PASS"
    assert res["history"][0]["status"] == "FAIL"
    assert "CLIPPING_HIGH_RAIL" in res["history"][0]["failure_codes"]
    assert abs(res["history"][-1]["metrics"]["v_out_dc_v"] - 2.5) < 0.05


def test_self_heal_excessive_gain_reduction_on_5v_rail(tmp_path: Path) -> None:
    """Demanding 10Vpp on a 5V rail with MCP6002 -> auto-reduces gain to fit safe swing -> PASS."""
    spec = AFESpec(
        vin_pp_v=0.20,
        f_sig_min_hz=100.0,
        f_sig_max_hz=100.0,
        f_test_hz=100.0,
        target_gain_vv=50.0,
        target_fc_hz=1000.0,
        vcc_v=5.0,
        target_vbias_v=2.5,
        opamp="MCP6002",
    )
    res = run_afe_loop(
        initial_spec=spec,
        work_dir=tmp_path / "work",
        outputs_dir=tmp_path / "outputs",
        max_iters=5,
    )
    assert res["final_status"] == "PASS"
    assert res["history"][0]["status"] == "FAIL"
    assert res["history"][-1]["metrics"]["gain_out_pb_vv"] < 25.0
    assert res["history"][-1]["metrics"]["thd_pct"] < 1.0
