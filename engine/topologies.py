"""Multi-topology deterministic AFE synthesis & real ngspice-47 verification engine (v2.0).

Supports 3 specialized professional analog topologies (without altering v1.0 calc_afe/netlist_gen):
  1. `ina_afe`    : INA333 single-chip instrumentation amplifier + REF3025 / divider bias + optional LPF,
                    with explicit logical-SPICE-port <-> physical-JLC-pin_map decoupling.
  2. `tia_afe`    : Single-supply rail-to-rail photodiode transimpedance amplifier (Rf + Cf phase
                    compensation) with real `.ac` closed-loop peaking & stability verification.
  3. `notch_50hz` : Active bootstrapped Twin-T 50Hz mains notch filter using symmetric E24/0805 parts,
                    verified via dense `.ac` sweep (depth >= 20 dB at 50Hz) and `.tran` rejection.
"""

from __future__ import annotations

import json
import math
import re
import subprocess
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np

from engine.calc_afe import (
    DEFAULT_PARTS_PATH,
    PROJECT_ROOT,
    build_e24_resistor_table,
    format_spice_value,
    load_parts_catalog,
    select_bias_divider,
    snap_capacitor_up,
    snap_resistor,
)
from engine.run_sim import resolve_ngspice

OPAMP_MODELS_LIB = PROJECT_ROOT / "models" / "opamp_models.lib"
INA_MODELS_LIB = PROJECT_ROOT / "models" / "ina_models.lib"
AUX_MODELS_LIB = PROJECT_ROOT / "models" / "afe_aux_models.lib"


def _sp(val: float) -> str:
    return format_spice_value(val, unit="")


def _run_ngspice_batch(cir_text: str, work_dir: Path, cir_name: str = "sim.cir", timeout_s: int = 30) -> tuple[str, str]:
    work_dir.mkdir(parents=True, exist_ok=True)
    cir_path = work_dir / cir_name
    cir_path.write_text(cir_text, encoding="utf-8")
    ng = resolve_ngspice()
    proc = subprocess.run([ng, "-b", str(cir_path)], cwd=str(work_dir), capture_output=True, text=True, timeout=timeout_s)
    if proc.returncode != 0:
        raise RuntimeError(f"ngspice exited with code {proc.returncode}:\n{proc.stderr}\n{proc.stdout[-1200:]}")
    combined = proc.stdout + "\n" + proc.stderr
    for fatal in ("singular matrix", "timestep too small", "Fatal error"):
        if fatal.lower() in combined.lower():
            raise RuntimeError(f"ngspice convergence/fatal error ({fatal}):\n{combined[-1200:]}")
    return proc.stdout, proc.stderr


def _parse_kv(stdout: str, key: str) -> float:
    m = re.search(rf"^\s*{re.escape(key)}\s*=\s*([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)", stdout, re.M)
    if not m:
        raise ValueError(f"Measurement {key!r} not found in ngspice output:\n{stdout[-1000:]}")
    return float(m.group(1))


def _load_wrdata(path: Path) -> np.ndarray:
    arr = np.loadtxt(path, skiprows=1)
    if arr.ndim == 1:
        arr = arr.reshape(1, -1)
    return arr


def _compute_thd_from_wave(t: np.ndarray, y: np.ndarray, f_fund_hz: float) -> float:
    """Compute harmonic distortion (%) via uniform resampling + Hann-windowed FFT."""
    if len(t) < 64:
        return 0.0
    t_span = float(t[-1] - t[0])
    if t_span <= 0:
        return 0.0
    n_pts = 4096
    t_u = np.linspace(t[0], t[-1], n_pts, endpoint=False)
    y_u = np.interp(t_u, t, y)
    y_ac = y_u - np.mean(y_u)
    if np.max(np.abs(y_ac)) < 1e-12:
        return 0.0
    dt = t_span / n_pts
    spec = np.abs(np.fft.rfft(y_ac * np.hanning(n_pts)))
    freqs = np.fft.rfftfreq(n_pts, d=dt)

    def _bin_power(f_hz: float) -> float:
        idx = int(np.argmin(np.abs(freqs - f_hz)))
        lo = max(1, idx - 2)
        hi = min(len(spec) - 1, idx + 2)
        return float(np.sum(spec[lo : hi + 1] ** 2))

    p1 = _bin_power(f_fund_hz)
    if p1 <= 1e-30:
        return 0.0
    p_harm = sum(_bin_power(h * f_fund_hz) for h in range(2, 10) if h * f_fund_hz < freqs[-1])
    return float(math.sqrt(max(0.0, p_harm) / p1) * 100.0)


# ============================================================================
# 1. Instrumentation Amplifier Topology (`ina_afe`)
# ============================================================================


@dataclass(frozen=True)
class INASpec:
    vin_diff_pp_v: float = 0.020
    target_gain_vv: float = 100.0
    vcc_v: float = 5.0
    target_vref_v: float = 2.5
    target_fc_hz: float = 200.0
    f_test_hz: float = 20.0
    use_ref3025: bool = True
    enable_lpf: bool = True
    lpf_opamp: str = "MCP6002"
    r_load_ohm: float = 100_000.0


def build_ina333_pin_mapping(catalog: dict[str, Any]) -> dict[str, Any]:
    """Explicitly decouple INA333_AFE logical SPICE ports from physical JLCEDA pin_map."""
    ina_wl = catalog["jlc_whitelist"]["instrumentation_amps"]["INA333"]
    pm = ina_wl["pin_map"]
    pnames = pm["pin_names"]
    spice_port_order = ["inp", "inn", "rg1", "rg2", "vcc", "vee", "ref", "out"]
    logical_to_physical = {
        "inp": {"pin_number": pm["in_pos"], "pin_name": pnames[pm["in_pos"]]},
        "inn": {"pin_number": pm["in_neg"], "pin_name": pnames[pm["in_neg"]]},
        "rg1": {"pin_number": pm["rg1"], "pin_name": pnames[pm["rg1"]]},
        "rg2": {"pin_number": pm["rg2"], "pin_name": pnames[pm["rg2"]]},
        "vcc": {"pin_number": pm["vcc"], "pin_name": pnames[pm["vcc"]]},
        "vee": {"pin_number": pm["vee"], "pin_name": pnames[pm["vee"]]},
        "ref": {"pin_number": pm["ref"], "pin_name": pnames[pm["ref"]]},
        "out": {"pin_number": pm["out"], "pin_name": pnames[pm["out"]]},
    }
    return {
        "lcsc_part_id": ina_wl["lcsc_part_id"],
        "footprint_name": ina_wl["footprint_name"],
        "spice_subckt": catalog["instrumentation_amps"]["INA333"]["spice_subckt"],
        "spice_port_order": spice_port_order,
        "logical_to_physical_pin": logical_to_physical,
    }


def design_and_sim_ina_afe(
    spec: INASpec,
    *,
    work_dir: Path | None = None,
    parts_path: Path = DEFAULT_PARTS_PATH,
) -> dict[str, Any]:
    """Synthesize and verify an INA333 instrumentation amplifier AFE via ngspice-47."""
    catalog = load_parts_catalog(parts_path)
    ina_cfg = catalog["instrumentation_amps"]["INA333"]
    if not (float(ina_cfg["vcc_min_v"]) <= spec.vcc_v <= float(ina_cfg["vcc_max_v"])):
        raise ValueError(
            f"INA333 supply Vcc={spec.vcc_v}V out of valid range [{ina_cfg['vcc_min_v']}, {ina_cfg['vcc_max_v']}]V"
        )

    e24 = build_e24_resistor_table(catalog)
    caps = catalog["capacitors"]["standard_values_f"]

    # 1. Gain resistor R_G: G = 1 + 100k / R_G
    if spec.target_gain_vv <= 1.001:
        rg_ohm = None
        gain_actual_vv = 1.0
    else:
        rg_ideal = float(ina_cfg["gain_numerator_ohm"]) / (spec.target_gain_vv - 1.0)
        rg_ohm = snap_resistor(rg_ideal, e24)
        gain_actual_vv = 1.0 + float(ina_cfg["gain_numerator_ohm"]) / rg_ohm

    # 2. Reference source: REF3025 (2.500V) or resistor divider + buffer
    use_ref3025 = bool(spec.use_ref3025 and spec.vcc_v >= 2.8 and abs(spec.target_vref_v - 2.5) <= 0.15)
    bias_div = None if use_ref3025 else select_bias_divider(spec.vcc_v, spec.target_vref_v, e24)
    vref_actual_v = 2.500 if use_ref3025 else float(bias_div["vbias_actual_v"])

    # 3. Optional post-stage RC low-pass filter + unity buffer (C0G/X7R + E24)
    lpf_cfg: dict[str, Any] | None = None
    lpf_opamp_cfg = catalog["opamps"][spec.lpf_opamp]
    if spec.enable_lpf:
        best_lpf = None
        for c_item in caps:
            c_val = float(c_item["value_f"])
            if not (1e-9 <= c_val <= 1e-6):
                continue
            r_ideal = 1.0 / (2.0 * math.pi * spec.target_fc_hz * c_val)
            if not (1e3 <= r_ideal <= 200e3):
                continue
            r_snap = snap_resistor(r_ideal, e24)
            fc_act = 1.0 / (2.0 * math.pi * r_snap * c_val)
            err = abs(fc_act - spec.target_fc_hz) / spec.target_fc_hz
            # Prefer C0G caps when error is close
            penalty = err + (0.0 if c_item["dielectric"] == "C0G" else 0.015)
            if best_lpf is None or penalty < best_lpf["penalty"]:
                best_lpf = {
                    "r_lpf_ohm": r_snap,
                    "c_lpf_f": c_val,
                    "c_lpf_label": c_item["label"],
                    "c_lpf_dielectric": c_item["dielectric"],
                    "fc_actual_hz": round(fc_act, 3),
                    "fc_err_pct": round((fc_act - spec.target_fc_hz) / spec.target_fc_hz * 100.0, 3),
                    "buffer_opamp": spec.lpf_opamp,
                    "penalty": penalty,
                }
        assert best_lpf is not None, f"No standard RC LPF found for fc={spec.target_fc_hz} Hz"
        best_lpf.pop("penalty", None)
        lpf_cfg = best_lpf

    # 4. Generate ngspice netlist
    pin_mapping = build_ina333_pin_mapping(catalog)
    vin_amp = 0.5 * spec.vin_diff_pp_v
    f_test = spec.f_test_hz
    period = 1.0 / f_test
    t_step = period / 100.0
    t_start = 2.0 * period
    t_stop = 7.0 * period

    ref_lines = (
        [
            "* Precision 2.500V Reference (REF3025_AFE)",
            "Xref vcc vref 0 REF3025_AFE",
            "C_ref vref 0 1u",
        ]
        if use_ref3025
        else [
            "* Resistor Divider Reference + Buffer",
            f"R_ref1 vcc vref_raw {_sp(float(bias_div['r_bias1_ohm']))}",
            f"R_ref2 vref_raw 0 {_sp(float(bias_div['r_bias2_ohm']))}",
            "C_ref vref_raw 0 10u",
            f"Xrefbuf vref_raw vref vcc 0 vref {lpf_opamp_cfg['spice_subckt']}",
        ]
    )

    if lpf_cfg is not None:
        post_lines = [
            "* Post-Stage Low-Pass Filter + Unity Buffer",
            f"R_lpf ina_out lpf_n {_sp(lpf_cfg['r_lpf_ohm'])}",
            f"C_lpf lpf_n 0 {_sp(lpf_cfg['c_lpf_f'])}",
            f"Xbuf lpf_n out vcc 0 out {lpf_opamp_cfg['spice_subckt']}",
        ]
    else:
        post_lines = ["R_short ina_out out 1m"]

    rg_line = f"R_G rg1 rg2 {_sp(rg_ohm)}" if rg_ohm is not None else "* Open RG (G=1)"
    f_pb = min(f_test, spec.target_fc_hz * 0.15) if spec.enable_lpf else f_test
    f_pb = max(1.0, f_pb)

    cir_lines = [
        "* ============================================================================",
        "* AFE-Pilot v2.0 Instrumentation Amplifier Netlist (ina_afe)",
        f"* INA: INA333_AFE (G_target={spec.target_gain_vv}x -> G_actual={gain_actual_vv:.3f}x, Rg={rg_ohm})",
        "* ============================================================================",
        f'.include "{INA_MODELS_LIB.resolve().as_posix()}"',
        f'.include "{OPAMP_MODELS_LIB.resolve().as_posix()}"',
        f'.include "{AUX_MODELS_LIB.resolve().as_posix()}"',
        "",
        f"VCC vcc 0 DC {spec.vcc_v}",
        *ref_lines,
        "",
        "* Differential sensor input centered around Vcm = Vref",
        f"Vcm vcm 0 DC {vref_actual_v}",
        f"Vdiff_p inp vcm DC 0 AC 0.5 SIN(0 {vin_amp/2.0:.6g} {f_test:.6g})",
        f"Vdiff_n vcm inn DC 0 AC 0.5 SIN(0 {vin_amp/2.0:.6g} {f_test:.6g})",
        "",
        "* INA333 logical port order: inp inn rg1 rg2 vcc vee ref out",
        f"XINA inp inn rg1 rg2 vcc 0 vref ina_out {ina_cfg['spice_subckt']}",
        rg_line,
        *post_lines,
        f"R_load out vref {_sp(spec.r_load_ohm)}",
        "",
        ".control",
        "set noaskquit",
        "set wr_vecnames",
        "op",
        'echo "DC_VOUT=" $&v(out)',
        'echo "DC_VREF=" $&v(vref)',
        "ac dec 50 0.5 1Meg",
        "wrdata ac_ina.dat vm(out) vp(out)",
        f"noise v(out) Vdiff_p dec 40 1 {max(spec.target_fc_hz * 20.0, 10000.0):.6g}",
        "setplot noise2",
        'echo "ONOISE_TOTAL=" $&onoise_total',
        f"tran {t_step:.6g} {t_stop:.6g} {t_start:.6g}",
        "wrdata tran_ina.dat v(out) v(inp) v(inn)",
        "quit",
        ".endc",
        ".end",
    ]

    with tempfile.TemporaryDirectory(prefix="afe_ina_") as tmp_str:
        wdir = work_dir if work_dir is not None else Path(tmp_str)
        stdout, _ = _run_ngspice_batch("\n".join(cir_lines) + "\n", wdir, "ina_afe.cir")

        dc_vout = _parse_kv(stdout, "DC_VOUT")
        dc_vref = _parse_kv(stdout, "DC_VREF")
        # Vdiff_p has AC=0.5V (half differential source); multiply noise transfer by 1 (Vdiff_p is independent)
        onoise_rms_v = _parse_kv(stdout, "ONOISE_TOTAL")

        ac_arr = _load_wrdata(wdir / "ac_ina.dat")
        freqs = ac_arr[:, 0]
        vmag = ac_arr[:, 1]
        idx_pb = int(np.argmin(np.abs(freqs - f_pb)))
        gain_sim_vv = float(vmag[idx_pb])
        gain_sim_db = 20.0 * math.log10(max(gain_sim_vv, 1e-12))

        # Find -3dB frequency above passband
        target_3db = gain_sim_vv / math.sqrt(2.0)
        hi_mask = freqs >= f_pb
        f_hi, m_hi = freqs[hi_mask], vmag[hi_mask]
        below = np.where(m_hi <= target_3db)[0]
        if len(below) > 0 and below[0] > 0:
            i1 = int(below[0])
            f0, f1 = float(f_hi[i1 - 1]), float(f_hi[i1])
            m0, m1 = float(m_hi[i1 - 1]), float(m_hi[i1])
            frac = (m0 - target_3db) / max(m0 - m1, 1e-12)
            fc_sim_hz = f0 * ((f1 / f0) ** frac)
        else:
            fc_sim_hz = float(f_hi[-1])

        tr_arr = _load_wrdata(wdir / "tran_ina.dat")
        t_vec, vout_vec = tr_arr[:, 0], tr_arr[:, 1]
        vout_min = float(np.min(vout_vec))
        vout_max = float(np.max(vout_vec))
        vout_pp = vout_max - vout_min
        thd_pct = _compute_thd_from_wave(t_vec, vout_vec, f_test)

    voh = spec.vcc_v - float(ina_cfg["voh_drop_v"])
    vol = float(ina_cfg["vol_offset_v"])
    clipping = (vout_max >= voh - 0.02) or (vout_min <= vol + 0.02) or (thd_pct > 2.0)
    vout_rms_v = (vout_pp / 2.0) / math.sqrt(2.0)
    snr_db = 20.0 * math.log10(max(vout_rms_v, 1e-12) / max(onoise_rms_v, 1e-12))

    gain_err_pct = (gain_sim_vv - gain_actual_vv) / gain_actual_vv * 100.0
    fc_err_pct = (
        (fc_sim_hz - float(lpf_cfg["fc_actual_hz"])) / float(lpf_cfg["fc_actual_hz"]) * 100.0
        if lpf_cfg is not None
        else 0.0
    )

    fail_reasons: list[str] = []
    if abs(dc_vout - dc_vref) > 0.05:
        fail_reasons.append(f"DC bias mismatch: Vout={dc_vout:.4f}V vs Vref={dc_vref:.4f}V")
    if abs(gain_err_pct) > 3.0:
        fail_reasons.append(f"Differential gain error {gain_err_pct:+.2f}% exceeds +-3%")
    if lpf_cfg is not None and abs(fc_err_pct) > 10.0:
        fail_reasons.append(f"Post-LPF fc error {fc_err_pct:+.2f}% exceeds +-10%")
    if clipping:
        fail_reasons.append(f"Output rail clipping detected: [{vout_min:.3f}V, {vout_max:.3f}V], THD={thd_pct:.2f}%")

    return {
        "topology": "ina_afe",
        "spec": asdict(spec),
        "components": {
            "ina": "INA333",
            "rg_ohm": rg_ohm,
            "gain_actual_vv": round(gain_actual_vv, 4),
            "reference_mode": "REF3025" if use_ref3025 else "resistor_divider",
            "vref_actual_v": round(vref_actual_v, 4),
            "post_lpf": lpf_cfg,
        },
        "pin_mapping": pin_mapping,
        "sim_metrics": {
            "dc_vout_v": round(dc_vout, 5),
            "dc_vref_v": round(dc_vref, 5),
            "gain_sim_vv": round(gain_sim_vv, 4),
            "gain_sim_db": round(gain_sim_db, 3),
            "gain_err_vs_nominal_pct": round(gain_err_pct, 3),
            "fc_sim_hz": round(fc_sim_hz, 3),
            "vout_min_v": round(vout_min, 4),
            "vout_max_v": round(vout_max, 4),
            "vout_pp_v": round(vout_pp, 4),
            "thd_pct": round(thd_pct, 4),
            "clipping_detected": clipping,
            "onoise_rms_uv": round(onoise_rms_v * 1e6, 3),
            "snr_db": round(snr_db, 2),
        },
        "status": "PASS" if not fail_reasons else "FAIL",
        "fail_reasons": fail_reasons,
    }


# ============================================================================
# 2. Photodiode Transimpedance Amplifier Topology (`tia_afe`)
# ============================================================================


@dataclass(frozen=True)
class TIASpec:
    iin_max_a: float = 20e-6
    target_rf_ohm: float = 100_000.0
    c_pd_f: float = 20e-12
    vcc_v: float = 5.0
    vbias_v: float = 0.25
    r_shunt_ohm: float = 100_000_000.0
    opamp: str = "auto"  # "auto" | "MCP6002" | "OPA2376" | "OPA2333"
    f_test_hz: float = 1_000.0
    cf_override_f: float | None = None
    peaking_limit_db: float = 2.0


def design_and_sim_tia_afe(
    spec: TIASpec,
    *,
    work_dir: Path | None = None,
    parts_path: Path = DEFAULT_PARTS_PATH,
) -> dict[str, Any]:
    """Synthesize a phase-compensated photodiode TIA and verify stability/peaking in ngspice-47."""
    catalog = load_parts_catalog(parts_path)
    e24 = build_e24_resistor_table(catalog)
    c0g_caps = [c for c in catalog["capacitors"]["standard_values_f"] if str(c["dielectric"]).upper().startswith("C0G")]

    # Select single-supply R2R op-amp
    if spec.opamp == "auto":
        # Prefer OPA2376 (5.5 MHz, 7.5 nV/rtHz) for fast/low-noise TIA when Vcc in [2.2, 5.5]
        op_name = "OPA2376" if (2.2 <= spec.vcc_v <= 5.5) else "MCP6002"
    else:
        op_name = spec.opamp
    op_cfg = catalog["opamps"][op_name]
    if not (float(op_cfg["vcc_min_v"]) <= spec.vcc_v <= float(op_cfg["vcc_max_v"])):
        raise ValueError(f"Op-amp {op_name} does not support Vcc={spec.vcc_v}V")

    rf_ohm = snap_resistor(spec.target_rf_ohm, e24)
    gbw_hz = float(op_cfg["gbw_hz"])
    c_amp_in_f = 5e-12  # typical CMOS op-amp input capacitance
    c_in_total_f = spec.c_pd_f + c_amp_in_f

    # Exact Butterworth (Q=0.707) compensation capacitance formula:
    # Cf_butter = (1 + sqrt(1 + 8*pi*Rf*Cin*GBW)) / (4*pi*Rf*GBW)
    cf_butter_f = (1.0 + math.sqrt(1.0 + 8.0 * math.pi * rf_ohm * c_in_total_f * gbw_hz)) / (
        4.0 * math.pi * rf_ohm * gbw_hz
    )
    if spec.cf_override_f is not None:
        cf_f = float(spec.cf_override_f)
        cf_label = f"{_sp(cf_f)}F (override)"
    else:
        cf_item = snap_capacitor_up(cf_butter_f, c0g_caps)
        cf_f = float(cf_item["value_f"])
        cf_label = f"{cf_item['label']} C0G"

    fc_expected_hz = 1.0 / (2.0 * math.pi * rf_ohm * cf_f)
    # Approximate phase-margin damping check: zeta = (1/2) * sqrt(2*pi*GBW*Rf*Cf^2 / (Cin + Cf))
    f_p = 1.0 / (2.0 * math.pi * rf_ohm * (c_in_total_f + cf_f))
    f_z = 1.0 / (2.0 * math.pi * rf_ohm * cf_f)
    f_n = math.sqrt(gbw_hz * f_p)
    zeta_est = 0.5 * (f_n / f_z)

    # Photodiode current: DC = 0.5*iin_max + AC sine amplitude 0.45*iin_max (stays >= 0)
    i_dc = 0.5 * spec.iin_max_a
    i_amp = 0.45 * spec.iin_max_a
    period = 1.0 / spec.f_test_hz
    t_step = period / 100.0
    t_start = 2.0 * period
    t_stop = 6.0 * period

    cir_lines = [
        "* ============================================================================",
        "* AFE-Pilot v2.0 Photodiode Transimpedance Amplifier Netlist (tia_afe)",
        f"* Op-Amp: {op_name} (GBW={_sp(gbw_hz)}Hz), Rf={_sp(rf_ohm)}Ohm, Cf={_sp(cf_f)}F, Cpd={_sp(spec.c_pd_f)}F",
        "* ============================================================================",
        f'.include "{OPAMP_MODELS_LIB.resolve().as_posix()}"',
        "",
        f"VCC vcc 0 DC {spec.vcc_v}",
        f"Vbias vbias 0 DC {spec.vbias_v}",
        "",
        "* Photodiode model: current pulled out of inverting summing node -> Vout = Vbias + Ipd * Rf",
        f"I_pd sum_n 0 DC {i_dc:.6g} AC 1 SIN({i_dc:.6g} {i_amp:.6g} {spec.f_test_hz:.6g})",
        f"C_pd sum_n 0 {_sp(spec.c_pd_f)}",
        f"C_amp_in sum_n 0 {_sp(c_amp_in_f)}",
        f"R_shunt sum_n vbias {_sp(spec.r_shunt_ohm)}",
        "",
        f"XTIA vbias sum_n vcc 0 out {op_cfg['spice_subckt']}",
        f"R_f out sum_n {_sp(rf_ohm)}",
        f"C_f out sum_n {_sp(cf_f)}",
        "R_load out vbias 100k",
        "",
        ".control",
        "set noaskquit",
        "set wr_vecnames",
        "op",
        'echo "DC_VOUT=" $&v(out)',
        "ac dec 60 10 10Meg",
        "wrdata ac_tia.dat vm(out) vp(out)",
        f"noise v(out) I_pd dec 40 10 {max(fc_expected_hz * 10.0, 50000.0):.6g}",
        "setplot noise2",
        'echo "ONOISE_TOTAL=" $&onoise_total',
        'echo "INOISE_TOTAL=" $&inoise_total',
        f"tran {t_step:.6g} {t_stop:.6g} {t_start:.6g}",
        "wrdata tran_tia.dat v(out)",
        "quit",
        ".endc",
        ".end",
    ]

    with tempfile.TemporaryDirectory(prefix="afe_tia_") as tmp_str:
        wdir = work_dir if work_dir is not None else Path(tmp_str)
        stdout, _ = _run_ngspice_batch("\n".join(cir_lines) + "\n", wdir, "tia_afe.cir")

        dc_vout = _parse_kv(stdout, "DC_VOUT")
        onoise_rms_v = _parse_kv(stdout, "ONOISE_TOTAL")
        inoise_rms_a = _parse_kv(stdout, "INOISE_TOTAL")

        ac_arr = _load_wrdata(wdir / "ac_tia.dat")
        freqs = ac_arr[:, 0]
        zt_ohm = ac_arr[:, 1]  # |Vout| for AC Iin = 1 A -> transimpedance in Ohms
        idx_low = int(np.argmin(np.abs(freqs - 100.0)))
        zt_low_ohm = float(zt_ohm[idx_low])
        zt_max_ohm = float(np.max(zt_ohm))
        f_peak_hz = float(freqs[int(np.argmax(zt_ohm))])
        peaking_db = 20.0 * math.log10(max(zt_max_ohm, 1e-12) / max(zt_low_ohm, 1e-12))

        target_3db = zt_low_ohm / math.sqrt(2.0)
        below = np.where((freqs >= 100.0) & (zt_ohm <= target_3db))[0]
        if len(below) > 0 and below[0] > 0:
            i1 = int(below[0])
            f0, f1 = float(freqs[i1 - 1]), float(freqs[i1])
            m0, m1 = float(zt_ohm[i1 - 1]), float(zt_ohm[i1])
            frac = (m0 - target_3db) / max(m0 - m1, 1e-12)
            fc_sim_hz = f0 * ((f1 / f0) ** frac)
        else:
            fc_sim_hz = float(freqs[-1])

        tr_arr = _load_wrdata(wdir / "tran_tia.dat")
        t_vec, vout_vec = tr_arr[:, 0], tr_arr[:, 1]
        vout_min = float(np.min(vout_vec))
        vout_max = float(np.max(vout_vec))
        vout_pp = vout_max - vout_min
        thd_pct = _compute_thd_from_wave(t_vec, vout_vec, spec.f_test_hz)

    voh = spec.vcc_v - float(op_cfg["voh_drop_v"])
    vol = float(op_cfg["vol_offset_v"])
    clipping = (vout_max >= voh - 0.02) or (vout_min <= vol + 0.02) or (thd_pct > 2.0)
    zt_err_pct = (zt_low_ohm - rf_ohm) / rf_ohm * 100.0
    stable = peaking_db <= spec.peaking_limit_db

    fail_reasons: list[str] = []
    if abs(zt_err_pct) > 5.0:
        fail_reasons.append(f"Transimpedance error {zt_err_pct:+.2f}% exceeds +-5%")
    if not stable:
        fail_reasons.append(
            f"TIA closed-loop peaking {peaking_db:.2f} dB at {f_peak_hz:.0f} Hz exceeds stability limit {spec.peaking_limit_db:.1f} dB"
        )
    if clipping:
        fail_reasons.append(f"TIA output rail clipping detected: [{vout_min:.3f}V, {vout_max:.3f}V], THD={thd_pct:.2f}%")

    return {
        "topology": "tia_afe",
        "spec": asdict(spec),
        "components": {
            "opamp": op_name,
            "rf_ohm": rf_ohm,
            "cf_butterworth_f": cf_butter_f,
            "cf_actual_f": cf_f,
            "cf_label": cf_label,
            "c_in_total_f": c_in_total_f,
            "fc_expected_hz": round(fc_expected_hz, 2),
            "damping_zeta_est": round(zeta_est, 3),
        },
        "sim_metrics": {
            "dc_vout_v": round(dc_vout, 5),
            "zt_low_ohm": round(zt_low_ohm, 2),
            "zt_low_db_ohm": round(20.0 * math.log10(max(zt_low_ohm, 1e-12)), 3),
            "zt_err_pct": round(zt_err_pct, 3),
            "peaking_db": round(peaking_db, 3),
            "f_peak_hz": round(f_peak_hz, 2),
            "stable": stable,
            "fc_sim_hz": round(fc_sim_hz, 2),
            "vout_min_v": round(vout_min, 4),
            "vout_max_v": round(vout_max, 4),
            "vout_pp_v": round(vout_pp, 4),
            "thd_pct": round(thd_pct, 4),
            "clipping_detected": clipping,
            "onoise_rms_uv": round(onoise_rms_v * 1e6, 3),
            "inoise_rms_pa": round(inoise_rms_a * 1e12, 3),
        },
        "status": "PASS" if not fail_reasons else "FAIL",
        "fail_reasons": fail_reasons,
    }


# ============================================================================
# 3. 50Hz Active Bootstrapped Twin-T Notch Topology (`notch_50hz`)
# ============================================================================


@dataclass(frozen=True)
class Notch50HzSpec:
    f_notch_hz: float = 50.0
    notch_q: float = 4.0
    vcc_v: float = 5.0
    target_vbias_v: float = 2.5
    vin_pp_v: float = 1.0
    opamp: str = "MCP6002"
    min_notch_depth_db: float = 20.0


def design_and_sim_notch_50hz(
    spec: Notch50HzSpec,
    *,
    work_dir: Path | None = None,
    parts_path: Path = DEFAULT_PARTS_PATH,
) -> dict[str, Any]:
    """Synthesize a 50Hz active bootstrapped Twin-T notch filter and verify >=20dB rejection in ngspice-47."""
    catalog = load_parts_catalog(parts_path)
    e24 = build_e24_resistor_table(catalog)
    caps = catalog["capacitors"]["standard_values_f"]
    op_cfg = catalog["opamps"][spec.opamp]
    if not (float(op_cfg["vcc_min_v"]) <= spec.vcc_v <= float(op_cfg["vcc_max_v"])):
        raise ValueError(f"Op-amp {spec.opamp} does not support Vcc={spec.vcc_v}V")

    # Search exact (R_e24, C_std) pair minimizing |f0 - f_notch_hz| using symmetric 2:1 parallel legs
    best_rc = None
    for c_item in caps:
        c_val = float(c_item["value_f"])
        if not (10e-9 <= c_val <= 470e-9):
            continue
        r_ideal = 1.0 / (2.0 * math.pi * spec.f_notch_hz * c_val)
        if not (5e3 <= r_ideal <= 200e3):
            continue
        r_snap = snap_resistor(r_ideal, e24)
        f0 = 1.0 / (2.0 * math.pi * r_snap * c_val)
        err = abs(f0 - spec.f_notch_hz) / spec.f_notch_hz
        if best_rc is None or err < best_rc["err"]:
            best_rc = {
                "r_ohm": r_snap,
                "c_f": c_val,
                "c_label": c_item["label"],
                "f0_hz": f0,
                "err": err,
            }
    assert best_rc is not None, f"Could not solve Twin-T RC for f_notch={spec.f_notch_hz} Hz"

    # Q bootstrap divider: Q = 1 / (4 * (1 - k)) => k = 1 - 1 / (4 * Q), k = Rq2 / (Rq1 + Rq2)
    k_target = max(0.0, min(0.96, 1.0 - 1.0 / (4.0 * max(spec.notch_q, 0.3))))
    rq_candidates = [r for r in e24 if 1e3 <= r <= 100e3]
    best_q = None
    for rq1 in rq_candidates:
        for rq2 in rq_candidates:
            k_act = rq2 / (rq1 + rq2)
            q_act = 1.0 / (4.0 * (1.0 - k_act))
            err = abs(q_act - spec.notch_q) / spec.notch_q
            if best_q is None or err < best_q["err"]:
                best_q = {"rq1_ohm": rq1, "rq2_ohm": rq2, "k_actual": k_act, "q_actual": q_act, "err": err}
    assert best_q is not None

    r_val = best_rc["r_ohm"]
    c_val = best_rc["c_f"]
    f0_hz = best_rc["f0_hz"]
    vin_amp = 0.5 * spec.vin_pp_v

    # Transient test at exact 50 Hz (10 cycles -> settle + measure last 4 cycles)
    period_50 = 1.0 / spec.f_notch_hz
    t_step = period_50 / 100.0
    t_start = 10.0 * period_50
    t_stop = 15.0 * period_50

    cir_lines = [
        "* ============================================================================",
        "* AFE-Pilot v2.0 Active Bootstrapped Twin-T 50Hz Notch Filter (notch_50hz)",
        f"* R={_sp(r_val)}Ohm, C={_sp(c_val)}F (f0={f0_hz:.3f}Hz), Q={best_q['q_actual']:.2f}, OpAmp={spec.opamp}",
        "* Symmetric 2:1 legs built from identical parallel E24/0805 parts (R||R = R/2, C||C = 2C)",
        "* ============================================================================",
        f'.include "{OPAMP_MODELS_LIB.resolve().as_posix()}"',
        "",
        f"VCC vcc 0 DC {spec.vcc_v}",
        f"Vbias vbias 0 DC {spec.target_vbias_v}",
        f"Vin in vbias DC 0 AC 1 SIN(0 {vin_amp:.6g} {spec.f_notch_hz:.6g})",
        "",
        "* Twin-T Network (LPF T: R1, R2, C3=C||C ; HPF T: C1, C2, R3=R||R)",
        f"R1 in n_r {_sp(r_val)}",
        f"R2 n_r n_sum {_sp(r_val)}",
        f"C3a n_r n_fb {_sp(c_val)}",
        f"C3b n_r n_fb {_sp(c_val)}",
        f"C1 in n_c {_sp(c_val)}",
        f"C2 n_c n_sum {_sp(c_val)}",
        f"R3a n_c n_fb {_sp(r_val)}",
        f"R3b n_c n_fb {_sp(r_val)}",
        "",
        "* U1A: Unity-gain output buffer",
        f"XU1A n_sum out vcc 0 out {op_cfg['spice_subckt']}",
        "",
        "* U1B: Q-control bootstrap divider & buffer",
        f"R_q1 out n_q {_sp(best_q['rq1_ohm'])}",
        f"R_q2 n_q vbias {_sp(best_q['rq2_ohm'])}",
        f"XU1B n_q n_fb vcc 0 n_fb {op_cfg['spice_subckt']}",
        "R_load out vbias 100k",
        "",
        ".control",
        "set noaskquit",
        "set wr_vecnames",
        "op",
        'echo "DC_VOUT=" $&v(out)',
        "* Coarse + fine AC sweep capturing exact 50.0Hz and passband flatness",
        "ac dec 200 1 10k",
        "wrdata ac_notch.dat vm(out) vp(out)",
        "ac lin 201 45 55",
        "wrdata ac_notch_fine.dat vm(out) vp(out)",
        f"tran {t_step:.6g} {t_stop:.6g} {t_start:.6g}",
        "wrdata tran_notch.dat v(out) v(in)",
        "quit",
        ".endc",
        ".end",
    ]

    with tempfile.TemporaryDirectory(prefix="afe_notch_") as tmp_str:
        wdir = work_dir if work_dir is not None else Path(tmp_str)
        stdout, _ = _run_ngspice_batch("\n".join(cir_lines) + "\n", wdir, "notch_50hz.cir")

        dc_vout = _parse_kv(stdout, "DC_VOUT")

        ac_wide = _load_wrdata(wdir / "ac_notch.dat")
        f_w, m_w = ac_wide[:, 0], ac_wide[:, 1]
        gain_10hz_db = 20.0 * math.log10(max(float(m_w[int(np.argmin(np.abs(f_w - 10.0)))]), 1e-12))
        gain_300hz_db = 20.0 * math.log10(max(float(m_w[int(np.argmin(np.abs(f_w - 300.0)))]), 1e-12))

        ac_fine = _load_wrdata(wdir / "ac_notch_fine.dat")
        f_f, m_f = ac_fine[:, 0], ac_fine[:, 1]
        idx_50 = int(np.argmin(np.abs(f_f - spec.f_notch_hz)))
        mag_50hz = float(m_f[idx_50])
        notch_depth_50hz_db = -20.0 * math.log10(max(mag_50hz, 1e-12))

        idx_min = int(np.argmin(m_f))
        f_notch_min_hz = float(f_f[idx_min])
        notch_depth_peak_db = -20.0 * math.log10(max(float(m_f[idx_min]), 1e-12))

        tr_arr = _load_wrdata(wdir / "tran_notch.dat")
        # wrdata columns: [time, v(out), time, v(in)]
        vout_pp_50hz = float(np.max(tr_arr[:, 1]) - np.min(tr_arr[:, 1]))
        vin_pp_50hz = float(np.max(tr_arr[:, 3]) - np.min(tr_arr[:, 3]))
        tran_rejection_db = -20.0 * math.log10(max(vout_pp_50hz, 1e-12) / max(vin_pp_50hz, 1e-12))

    fail_reasons: list[str] = []
    if abs(dc_vout - spec.target_vbias_v) > 0.05:
        fail_reasons.append(f"DC bias drift: {dc_vout:.4f}V vs {spec.target_vbias_v:.4f}V")
    if notch_depth_50hz_db < spec.min_notch_depth_db:
        fail_reasons.append(
            f"50Hz notch depth {notch_depth_50hz_db:.2f} dB < required {spec.min_notch_depth_db:.1f} dB"
        )
    if abs(gain_10hz_db) > 1.0 or abs(gain_300hz_db) > 1.0:
        fail_reasons.append(
            f"Passband not flat: 10Hz={gain_10hz_db:+.2f} dB, 300Hz={gain_300hz_db:+.2f} dB"
        )

    return {
        "topology": "notch_50hz",
        "spec": asdict(spec),
        "components": {
            "opamp": spec.opamp,
            "r_ohm": r_val,
            "r_shunt_parallel": f"2x {_sp(r_val)}Ohm",
            "c_f": c_val,
            "c_label": best_rc["c_label"],
            "c_shunt_parallel": f"2x {best_rc['c_label']}",
            "f0_nominal_hz": round(f0_hz, 3),
            "rq1_ohm": best_q["rq1_ohm"],
            "rq2_ohm": best_q["rq2_ohm"],
            "q_actual": round(best_q["q_actual"], 3),
        },
        "sim_metrics": {
            "dc_vout_v": round(dc_vout, 5),
            "notch_depth_50hz_db": round(notch_depth_50hz_db, 2),
            "f_notch_min_hz": round(f_notch_min_hz, 3),
            "notch_depth_peak_db": round(notch_depth_peak_db, 2),
            "passband_gain_10hz_db": round(gain_10hz_db, 3),
            "passband_gain_300hz_db": round(gain_300hz_db, 3),
            "tran_50hz_rejection_db": round(tran_rejection_db, 2),
        },
        "status": "PASS" if not fail_reasons else "FAIL",
        "fail_reasons": fail_reasons,
    }


def _parse_echo_float(stdout: str, key: str) -> float:
    m = re.search(rf"{re.escape(key)}=\s*([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)", stdout)
    if not m:
        raise ValueError(f"Could not parse '{key}=' from ngspice output: {stdout[-400:]}")
    return float(m.group(1))


@dataclass
class CurrentSenseSpec:
    """High-side / low-side current-shunt monitor topology using whitelisted INA199B1 (50 V/V)."""

    i_max_a: float = 2.0
    v_bus_v: float = 12.0
    vcc_v: float = 5.0
    bidirectional: bool = True
    mode: str = "high_side"  # "high_side" or "low_side"
    enable_esd: bool = True
    esd_part: str = "USBLC6_2SC6"
    shunt_power_rating_w: float = 0.5
    r_shunt_override_ohm: float | None = None
    r_load_ohm: float = 100_000.0


@dataclass
class ChargePumpEsdSpec:
    """Negative rail charge-pump (TPS60403) + front-end 5V ESD protection (USBLC6/SRV05) verification spec."""

    vin_v: float = 5.0
    load_ma: float = 10.0
    c_fly_uf: float = 1.0
    c_in_uf: float = 1.0
    c_out_uf: float = 1.0
    esd_part: str = "USBLC6_2SC6"
    surge_pos_v: float = 8.0
    surge_neg_v: float = -3.0


_STANDARD_SHUNTS_OHM: tuple[float, ...] = (0.005, 0.010, 0.020, 0.025, 0.033, 0.050, 0.100)


def design_and_sim_current_sense_afe(
    spec: CurrentSenseSpec,
    *,
    parts_path: Path = DEFAULT_PARTS_PATH,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Design and verify high/low-side current-sense AFE (`INA199B1`) with real ngspice-47 .op/.dc/.ac."""
    catalog = load_parts_catalog(parts_path)
    wl = catalog["jlc_whitelist"]
    csa_wl = wl["current_sense_amps"]["INA199B1"]
    esd_wl = wl["references_and_protection"][spec.esd_part]

    gain_nom = 50.0
    vref_target = 0.5 * spec.vcc_v if spec.bidirectional else 0.0
    v_swing_avail = (spec.vcc_v - 0.15) - vref_target
    v_shunt_max_v = min(0.080, v_swing_avail / gain_nom)

    if spec.r_shunt_override_ohm is not None:
        r_shunt = float(spec.r_shunt_override_ohm)
    else:
        r_shunt = _STANDARD_SHUNTS_OHM[0]
        for cand in _STANDARD_SHUNTS_OHM:
            p_diss = (spec.i_max_a ** 2) * cand
            if (spec.i_max_a * cand <= v_shunt_max_v) and (p_diss <= 0.55 * spec.shunt_power_rating_w):
                r_shunt = cand

    p_shunt_max_w = (spec.i_max_a ** 2) * r_shunt
    v_cm_bus = float(spec.v_bus_v) if spec.mode == "high_side" else 0.0
    ina_lib = INA_MODELS_LIB.resolve().as_posix()
    aux_lib = AUX_MODELS_LIB.resolve().as_posix()

    esd_lines = [
        f"XESD_OUT out vcc 0 ESD_CLAMP_5V",
    ] if spec.enable_esd else []

    i_min_dc = -spec.i_max_a if spec.bidirectional else 0.0
    i_step_dc = max(spec.i_max_a / 20.0, 1e-3)

    with tempfile.TemporaryDirectory(prefix="afe_csa_") as tmp_s:
        wdir = Path(work_dir) if work_dir is not None else Path(tmp_s)
        wdir.mkdir(parents=True, exist_ok=True)
        cir_path = wdir / "current_sense_afe.cir"
        cir_text = "\n".join(
            [
                f"* Current-Sense AFE ({spec.mode}, INA199B1 50V/V, R_SHUNT={r_shunt*1e3:.1f}mOhm)",
                f'.include "{ina_lib}"',
                f'.include "{aux_lib}"',
                f"VCC vcc 0 DC {spec.vcc_v}",
                f"VREF ref 0 DC {vref_target}",
                f"VBUS bus_p 0 DC {v_cm_bus}",
                f"R_shunt bus_p bus_n {r_shunt:.6g}",
                f"Isense bus_n 0 DC 0 AC 1",
                "XCSA bus_p bus_n vcc 0 ref out INA199B1_AFE",
                *esd_lines,
                f"R_load out 0 {_sp(spec.r_load_ohm)}",
                ".options reltol=5e-4 abstol=1e-11 vntol=1e-5",
                ".control",
                "set noaskquit",
                "set wr_singlescale",
                "set wr_vecnames",
                "op",
                'echo "OP_VOUT_ZERO=" $&v(out)',
                f"dc Isense {i_min_dc:.6g} {spec.i_max_a:.6g} {i_step_dc:.6g}",
                "wrdata csa_dc.dat v(out)",
                "ac dec 40 10 500k",
                "wrdata csa_ac.dat vm(out)",
                "quit 0",
                ".endc",
                ".end",
                "",
            ]
        )
        cir_path.write_text(cir_text, encoding="utf-8")
        proc = subprocess.run([resolve_ngspice(), "-b", cir_path.name], cwd=str(wdir), capture_output=True, text=True, timeout=25.0)
        if proc.returncode != 0:
            raise RuntimeError(f"ngspice current_sense_afe failed: {proc.stderr[:400]}")

        dc_zero = _parse_echo_float(proc.stdout, "OP_VOUT_ZERO")
        dc_arr = np.loadtxt(wdir / "csa_dc.dat", skiprows=1)
        ac_arr = np.loadtxt(wdir / "csa_ac.dat", skiprows=1)

    i_vec = dc_arr[:, 0]
    vout_dc = dc_arr[:, 1]
    vout_pos_full = float(vout_dc[-1])
    vout_neg_full = float(vout_dc[0])
    # Sensitivity in V/A and voltage gain V/V across shunt
    sens_va = (vout_pos_full - vout_neg_full) / max(float(i_vec[-1] - i_vec[0]), 1e-9)
    gain_meas_vv = sens_va / r_shunt
    gain_err_pct = (gain_meas_vv - gain_nom) / gain_nom * 100.0

    # AC -3dB bandwidth
    freqs = ac_arr[:, 0]
    mags = ac_arr[:, 1]
    low_mag = float(mags[0])
    target_3db = low_mag / math.sqrt(2.0)
    below = np.where(mags <= target_3db)[0]
    bw_hz = float(freqs[below[0]]) if len(below) > 0 else float(freqs[-1])

    # Common-mode check: compare DC zero-current output at v_bus_v vs nominal Vref
    cm_offset_mv = abs(dc_zero - vref_target) * 1e3

    fail_reasons: list[str] = []
    if not (-0.3 <= v_cm_bus <= 26.0):
        fail_reasons.append(f"Bus common-mode voltage {v_cm_bus}V outside INA199B1 [-0.3, 26]V range")
    if abs(gain_err_pct) > 3.0:
        fail_reasons.append(f"Measured gain {gain_meas_vv:.2f} V/V deviates {gain_err_pct:+.2f}% from 50 V/V")
    if vout_pos_full > spec.vcc_v - 0.08:
        fail_reasons.append(f"Positive full-scale Vout={vout_pos_full:.3f}V clips high rail ({spec.vcc_v}V)")
    if spec.bidirectional and vout_neg_full < 0.05:
        fail_reasons.append(f"Negative full-scale Vout={vout_neg_full:.3f}V clips low rail")
    if p_shunt_max_w > 0.70 * spec.shunt_power_rating_w:
        fail_reasons.append(f"Shunt power {p_shunt_max_w:.3f}W exceeds 70% derating of {spec.shunt_power_rating_w}W")

    return {
        "topology": "current_sense_afe",
        "spec": asdict(spec),
        "components": {
            "csa_part": "INA199B1",
            "csa_lcsc": csa_wl["lcsc_part_id"],
            "csa_pin_map": csa_wl["pin_map"],
            "esd_part": spec.esd_part if spec.enable_esd else None,
            "esd_lcsc": esd_wl["lcsc_part_id"] if spec.enable_esd else None,
            "esd_pin_map": esd_wl["pin_map"] if spec.enable_esd else None,
            "r_shunt_ohm": r_shunt,
            "r_shunt_mohm": round(r_shunt * 1e3, 2),
            "shunt_power_max_w": round(p_shunt_max_w, 4),
            "vref_v": round(vref_target, 3),
        },
        "sim_metrics": {
            "vout_zero_current_v": round(dc_zero, 5),
            "vout_pos_full_scale_v": round(vout_pos_full, 4),
            "vout_neg_full_scale_v": round(vout_neg_full, 4),
            "sensitivity_v_per_a": round(sens_va, 4),
            "gain_measured_vv": round(gain_meas_vv, 3),
            "gain_error_pct": round(gain_err_pct, 3),
            "bandwidth_3db_hz": round(bw_hz, 1),
            "cm_offset_mv": round(cm_offset_mv, 3),
        },
        "status": "PASS" if not fail_reasons else "FAIL",
        "fail_reasons": fail_reasons,
    }


def design_and_sim_charge_pump_esd(
    spec: ChargePumpEsdSpec,
    *,
    parts_path: Path = DEFAULT_PARTS_PATH,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Verify TPS60403 inverting charge-pump rail (-Vin under load) + ESD_CLAMP_5V surge protection in ngspice-47."""
    catalog = load_parts_catalog(parts_path)
    wl = catalog["jlc_whitelist"]
    cp_wl = wl["power_inverters"]["TPS60403"]
    esd_wl = wl["references_and_protection"][spec.esd_part]

    aux_lib = AUX_MODELS_LIB.resolve().as_posix()
    r_load_cp = (spec.vin_v / max(spec.load_ma * 1e-3, 1e-6))

    with tempfile.TemporaryDirectory(prefix="afe_cpesd_") as tmp_s:
        wdir = Path(work_dir) if work_dir is not None else Path(tmp_s)
        wdir.mkdir(parents=True, exist_ok=True)
        cir_path = wdir / "cp_esd.cir"
        cir_text = "\n".join(
            [
                "* TPS60403 Negative Charge Pump + 5V ESD Clamp Verification",
                f'.include "{aux_lib}"',
                f"VIN vin 0 DC {spec.vin_v}",
                "XCP vin 0 vee TPS60403_AFE",
                f"R_cp_load vee 0 {r_load_cp:.6g}",
                "V_norm src_norm 0 DC 2.5",
                "R_ser_norm src_norm io_norm 100",
                "XESD_N io_norm vin 0 ESD_CLAMP_5V",
                f"V_pos src_pos 0 DC {spec.surge_pos_v}",
                "R_ser_pos src_pos io_pos 100",
                "XESD_P io_pos vin 0 ESD_CLAMP_5V",
                f"V_neg src_neg 0 DC {spec.surge_neg_v}",
                "R_ser_neg src_neg io_neg 100",
                "XESD_NEG io_neg vin 0 ESD_CLAMP_5V",
                ".control",
                "set noaskquit",
                "op",
                'echo "VEE_OUT=" $&v(vee)',
                'echo "IO_NORM=" $&v(io_norm)',
                'echo "IO_POS=" $&v(io_pos)',
                'echo "IO_NEG=" $&v(io_neg)',
                "quit 0",
                ".endc",
                ".end",
                "",
            ]
        )
        cir_path.write_text(cir_text, encoding="utf-8")
        proc = subprocess.run([resolve_ngspice(), "-b", cir_path.name], cwd=str(wdir), capture_output=True, text=True, timeout=20.0)
        if proc.returncode != 0:
            raise RuntimeError(f"ngspice charge_pump_esd failed: {proc.stderr[:400]}")

        vee_out = _parse_echo_float(proc.stdout, "VEE_OUT")
        io_norm = _parse_echo_float(proc.stdout, "IO_NORM")
        io_pos = _parse_echo_float(proc.stdout, "IO_POS")
        io_neg = _parse_echo_float(proc.stdout, "IO_NEG")

    fail_reasons: list[str] = []
    if not (1.6 <= spec.vin_v <= 5.5):
        fail_reasons.append(f"TPS60403 Vin={spec.vin_v}V outside [1.6, 5.5]V rated range")
    if spec.c_fly_uf < 0.47 or spec.c_in_uf < 0.47 or spec.c_out_uf < 0.47:
        fail_reasons.append("TPS60403 requires C_FLY, C_IN_CP, and C_OUT_CP >= 0.47uF (1uF X7R recommended)")
    if vee_out > -(spec.vin_v - 0.5):
        fail_reasons.append(f"Negative rail sagged excessively: VEE={vee_out:.3f}V")
    if abs(io_norm - 2.5) > 0.02:
        fail_reasons.append(f"ESD clamp loaded normal 2.5V signal: {io_norm:.4f}V")
    if io_pos > spec.vin_v + 1.0:
        fail_reasons.append(f"ESD clamp failed to limit +{spec.surge_pos_v}V surge: {io_pos:.3f}V")
    if io_neg < -1.0:
        fail_reasons.append(f"ESD clamp failed to limit {spec.surge_neg_v}V surge: {io_neg:.3f}V")

    return {
        "topology": "charge_pump_and_esd",
        "spec": asdict(spec),
        "components": {
            "charge_pump_part": "TPS60403",
            "charge_pump_lcsc": cp_wl["lcsc_part_id"],
            "charge_pump_pin_map": cp_wl["pin_map"],
            "c_fly_uf": spec.c_fly_uf,
            "c_in_uf": spec.c_in_uf,
            "c_out_uf": spec.c_out_uf,
            "esd_part": spec.esd_part,
            "esd_lcsc": esd_wl["lcsc_part_id"],
            "esd_pin_map": esd_wl["pin_map"],
        },
        "sim_metrics": {
            "vee_loaded_v": round(vee_out, 4),
            "esd_normal_2p5v_v": round(io_norm, 5),
            "esd_pos_surge_clamped_v": round(io_pos, 4),
            "esd_neg_surge_clamped_v": round(io_neg, 4),
        },
        "status": "PASS" if not fail_reasons else "FAIL",
        "fail_reasons": fail_reasons,
    }


if __name__ == "__main__":
    print("=== Smoke Run: INA333 / TIA / 50Hz Notch ===")
    for label, res in [
        ("ina_afe", design_and_sim_ina_afe(INASpec())),
        ("tia_afe", design_and_sim_tia_afe(TIASpec())),
        ("notch_50hz", design_and_sim_notch_50hz(Notch50HzSpec())),
    ]:
        print(f"\n--- {label}: {res['status']} ---")
        print(json.dumps(res["sim_metrics"], indent=2, ensure_ascii=False))
