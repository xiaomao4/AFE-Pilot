"""Phase 1 v2.0 verification suite: tiered JLCEDA hardware whitelist & physical SPICE model checks."""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
from pathlib import Path

import numpy as np
import pytest

from engine.run_sim import resolve_ngspice

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PARTS_PATH = PROJECT_ROOT / "configs" / "jlc_basic_parts.json"
OPAMP_LIB = PROJECT_ROOT / "models" / "opamp_models.lib"
INA_LIB = PROJECT_ROOT / "models" / "ina_models.lib"
AUX_LIB = PROJECT_ROOT / "models" / "afe_aux_models.lib"


def _load_parts() -> dict:
    return json.loads(PARTS_PATH.read_text(encoding="utf-8"))


def _assert_valid_cli_entry(entry: dict, *, expected_pin_count: int) -> None:
    sid = entry["lcsc_part_id"]
    assert re.match(r"^C\d+$", sid), f"Invalid LCSC ID: {sid!r}"
    assert not re.match(r"^C99", sid, re.I), f"Community pseudo-ID forbidden: {sid!r}"
    for key in ("device_name", "device_uuid", "library_uuid", "footprint_name", "footprint_uuid", "symbol_uuid"):
        val = entry.get(key)
        assert isinstance(val, str) and len(val.strip()) > 0, f"Missing/empty {key} in {sid}"
    assert entry["pin_count"] == expected_pin_count, f"{sid}: expected {expected_pin_count} pins, got {entry['pin_count']}"
    assert len(entry["pins"]) == expected_pin_count


def _parse_measure(stdout: str, name: str) -> float:
    m = re.search(rf"^\s*{re.escape(name)}\s*=\s*([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)", stdout, re.M)
    assert m is not None, f"Failed to find measurement {name!r} in ngspice stdout:\n{stdout[-1200:]}"
    return float(m.group(1))


def test_v2_opamp_tier_ladder_and_pin_maps() -> None:
    data = _load_parts()
    assert data["metadata"]["version"] in ("3.0.0", "4.0.0")
    opamps = data["opamps"]
    wl_opamps = data["jlc_whitelist"]["opamps"]
    pricing = data["pricing_cny"]["opamps"]

    expected = {
        "LM358": ("economy_general", "SOP-8"),
        "MCP6002": ("mainstream_r2r", "SOIC-8"),
        "OPA2333": ("zero_drift_precision", "SOP-8"),
        "OPA2376": ("low_noise_precision_r2r", "SOIC-8"),
        "NE5532": ("low_noise_wideband_bipolar", "SOIC-8"),
    }
    for key, (expected_tier, expected_pkg) in expected.items():
        spec = opamps[key]
        wl = wl_opamps[key]
        _assert_valid_cli_entry(wl, expected_pin_count=8)
        assert spec["tier"] == expected_tier
        assert spec["package"] == expected_pkg
        assert expected_pkg in wl["footprint_name"]
        assert spec["jlc_part"]["lcsc_part_id"] == wl["lcsc_part_id"]
        assert spec["noise_nv_rt_hz"] > 0
        assert spec["gbw_hz"] > 0
        assert spec["slew_rate_v_per_us"] > 0
        assert spec["unit_price_cny"] > 0
        assert pricing[key] == pytest.approx(spec["unit_price_cny"])
        assert (PROJECT_ROOT / spec["spice_lib"]).exists()

        pm = wl["pin_map"]
        assert pm["channel_a"]["out"] == "1"
        assert pm["channel_a"]["in_neg"] == "2"
        assert pm["channel_a"]["in_pos"] == "3"
        assert pm["power"]["gnd"] == "4"
        assert pm["channel_b"]["in_pos"] == "5"
        assert pm["channel_b"]["in_neg"] == "6"
        assert pm["channel_b"]["out"] == "7"
        assert pm["power"]["vcc"] == "8"
        valid_subparts = {sp["sub_part_name"] for sp in wl["sub_parts"]}
        assert pm["channel_a"]["sub_part_name"] in valid_subparts
        assert pm["channel_b"]["sub_part_name"] in valid_subparts
        assert pm["power"]["sub_part_name"] in valid_subparts


def test_v2_instrumentation_amp_ina333_complete() -> None:
    data = _load_parts()
    spec = data["instrumentation_amps"]["INA333"]
    wl = data["jlc_whitelist"]["instrumentation_amps"]["INA333"]
    _assert_valid_cli_entry(wl, expected_pin_count=8)

    assert spec["jlc_part"]["lcsc_part_id"] == wl["lcsc_part_id"] == "C19450"
    assert spec["gain_numerator_ohm"] == pytest.approx(100000.0)
    assert spec["noise_nv_rt_hz"] == pytest.approx(50.0)
    assert spec["unit_price_cny"] > 0
    assert data["pricing_cny"]["instrumentation_amps"]["INA333"] == pytest.approx(spec["unit_price_cny"])
    assert (PROJECT_ROOT / spec["spice_lib"]).exists()

    pm = wl["pin_map"]
    assert pm["rg1"] == "1"
    assert pm["in_neg"] == "2"
    assert pm["in_pos"] == "3"
    assert pm["vee"] == "4"
    assert pm["ref"] == "5"
    assert pm["out"] == "6"
    assert pm["vcc"] == "7"
    assert pm["rg2"] == "8"


def test_v2_passive_precision_and_dielectric_tiers() -> None:
    data = _load_parts()
    r_tiers = data["resistors"]["grade_tiers"]
    c_tiers = data["capacitors"]["dielectric_tiers"]
    wl_p = data["jlc_whitelist"]["passives"]
    pricing = data["pricing_cny"]

    # Resistor 5% vs 1% tiers
    assert r_tiers["5pct_general"]["tolerance_pct"] == 5.0
    assert r_tiers["1pct_precision"]["tolerance_pct"] == 1.0
    assert r_tiers["1pct_precision"]["unit_price_cny"] > r_tiers["5pct_general"]["unit_price_cny"] > 0
    _assert_valid_cli_entry(wl_p["resistor_0805_5pct_template"], expected_pin_count=2)
    _assert_valid_cli_entry(wl_p["resistor_0805_1pct_template"], expected_pin_count=2)
    assert wl_p["resistor_0805_5pct_template"]["lcsc_part_id"] != wl_p["resistor_0805_1pct_template"]["lcsc_part_id"]
    assert pricing["resistor_0805"]["1pct"] > pricing["resistor_0805"]["5pct"] > 0

    # Capacitor C0G/NP0 (filter) vs X7R (decoupling/coupling) tiers
    assert c_tiers["c0g_np0_filter"]["usage_role"] == "filter_precision"
    assert c_tiers["x7r_decoupling_coupling"]["usage_role"] == "decoupling_ac_coupling"
    assert c_tiers["c0g_np0_filter"]["unit_price_cny_5pct"] > c_tiers["x7r_decoupling_coupling"]["unit_price_cny"] > 0
    _assert_valid_cli_entry(wl_p["capacitor_0805_c0g_filter_template"], expected_pin_count=2)
    _assert_valid_cli_entry(wl_p["capacitor_0805_x7r_decoupling_template"], expected_pin_count=2)

    for cap in data["capacitors"]["standard_values_f"]:
        assert cap["usage_role"] in ("filter_precision", "decoupling_ac_coupling")
        assert cap["tolerance_pct"] > 0
        assert cap["unit_price_cny"] > 0


def test_v2_references_protection_mixed_signal_and_tp() -> None:
    data = _load_parts()
    wl = data["jlc_whitelist"]
    pricing = data["pricing_cny"]

    # References & clamp protection
    for key, expected_pins in [("REF3025", 3), ("TL431", 3), ("BAT54S", 3)]:
        spec = data["references_and_protection"][key]
        entry = wl["references_and_protection"][key]
        _assert_valid_cli_entry(entry, expected_pin_count=expected_pins)
        assert "SOT-23" in entry["footprint_name"]
        assert spec["jlc_part"]["lcsc_part_id"] == entry["lcsc_part_id"]
        assert spec["unit_price_cny"] > 0
        assert pricing["references_and_protection"][key] == pytest.approx(spec["unit_price_cny"])

    assert wl["references_and_protection"]["REF3025"]["pin_map"]["vout"] == "2"
    assert wl["references_and_protection"]["TL431"]["pin_map"]["ref"] == "1"
    assert wl["references_and_protection"]["BAT54S"]["pin_map"]["common"] == "3"

    # Mixed-signal & testability
    ms_checks = [
        ("ME6211C33M5G", 5, "SOT-23-5"),
        ("XC6206P332MR", 3, "SOT-23-3"),
        ("ADS1115", 10, "MSOP-10"),
        ("TP_SMD_5015", 1, "TEST-SMD"),
    ]
    for key, expected_pins, fp_substr in ms_checks:
        spec = data["mixed_signal_and_test"][key]
        entry = wl["mixed_signal_and_test"][key]
        _assert_valid_cli_entry(entry, expected_pin_count=expected_pins)
        assert fp_substr in entry["footprint_name"]
        assert spec["jlc_part"]["lcsc_part_id"] == entry["lcsc_part_id"]
        assert spec["unit_price_cny"] > 0
        assert pricing["mixed_signal_and_test"][key] == pytest.approx(spec["unit_price_cny"])

    ads_pm = wl["mixed_signal_and_test"]["ADS1115"]["pin_map"]
    assert ads_pm["vdd"] == "8" and ads_pm["gnd"] == "3" and ads_pm["sda"] == "9" and ads_pm["scl"] == "10"


@pytest.mark.parametrize(
    "part_key, vcc_v",
    [
        ("OPA2333", 5.0),
        ("OPA2376", 5.0),
        ("NE5532", 15.0),
    ],
)
def test_v2_new_opamps_spice_smoke_op_ac_noise_and_rail_clamp(part_key: str, vcc_v: float) -> None:
    data = _load_parts()
    spec = data["opamps"][part_key]
    subckt = spec["spice_subckt"]
    vmid = vcc_v / 2.0
    expected_f3db = spec["gbw_hz"] / 10.0
    expected_en_nv = spec["noise_nv_rt_hz"]
    expected_voh_max = vcc_v - spec["voh_drop_v"]

    ng = resolve_ngspice()
    cir = f"""* Phase 1 ngspice smoke test for {part_key}
.include "{OPAMP_LIB.as_posix()}"
Vcc vcc 0 DC {vcc_v}
Vmid vmid 0 DC {vmid}
Vin in_p 0 DC {vmid} AC 1
X1 in_p fb vcc 0 out {subckt}
Rf out fb 9k noisy=0
Rg fb vmid 1k noisy=0
Rload out vmid 100k noisy=0

* Overdrive rail-clipping check (+1.0V diff -> ideal +10V above vmid, must clamp to VOH)
Vin_od in_od 0 DC {vmid + 1.0}
X2 in_od fb2 vcc 0 out_od {subckt}
Rf2 out_od fb2 9k noisy=0
Rg2 fb2 vmid 1k noisy=0

.control
set noaskquit
set wr_vecnames
op
echo "DC_OUT=" $&v(out)
echo "DC_OD=" $&v(out_od)
ac dec 40 10 100Meg
meas ac gain_low find vm(out) at=100
let target_mag = gain_low / sqrt(2)
meas ac f3db when vm(out)=target_mag fall=1
noise v(out) Vin dec 20 100 10k
setplot noise1
wrdata noise.dat inoise_spectrum onoise_spectrum
quit
.endc
.end
"""
    with tempfile.TemporaryDirectory() as td:
        cir_path = Path(td) / f"smoke_{part_key}.cir"
        cir_path.write_text(cir, encoding="utf-8")
        proc = subprocess.run([ng, "-b", str(cir_path)], cwd=td, capture_output=True, text=True, timeout=30)
        assert proc.returncode == 0, f"ngspice failed for {part_key}:\n{proc.stderr}\n{proc.stdout}"
        assert "Error:" not in proc.stdout and "Error:" not in proc.stderr

        dc_out = _parse_measure(proc.stdout, "DC_OUT")
        dc_od = _parse_measure(proc.stdout, "DC_OD")
        gain_low = _parse_measure(proc.stdout, "gain_low")
        f3db = _parse_measure(proc.stdout, "f3db")

        arr = np.loadtxt(Path(td) / "noise.dat", skiprows=1)
        idx = int(np.argmin(np.abs(arr[:, 0] - 1000.0)))
        en_in_nv = float(arr[idx, 1]) * 1e9

        assert abs(dc_out - vmid) < 5e-3, f"{part_key} DC bias drifted: {dc_out} vs {vmid}"
        assert abs(gain_low - 10.0) / 10.0 < 0.01, f"{part_key} G=10 gain error: {gain_low}"
        assert abs(f3db - expected_f3db) / expected_f3db < 0.15, f"{part_key} f3db={f3db} vs expected {expected_f3db}"
        assert abs(en_in_nv - expected_en_nv) / expected_en_nv < 0.15, f"{part_key} en={en_in_nv} vs {expected_en_nv}"
        assert dc_od <= expected_voh_max + 0.05, f"{part_key} rail clamp failed: DC_OD={dc_od} > {expected_voh_max}"
        assert dc_od >= expected_voh_max - 0.15, f"{part_key} rail clamp too low: DC_OD={dc_od}"


def test_v2_ina333_spice_smoke_gain_bw_noise_and_rail_clamp() -> None:
    data = _load_parts()
    spec = data["instrumentation_amps"]["INA333"]
    ng = resolve_ngspice()
    rg_ohm = 10000.0
    expected_gain = 1.0 + spec["gain_numerator_ohm"] / rg_ohm  # 11.0x
    expected_f3db = spec["gbw_hz"] / expected_gain  # ~31.8 kHz

    cir = f"""* Phase 1 ngspice smoke test for INA333_AFE
.include "{INA_LIB.as_posix()}"
Vcc vcc 0 DC 5.0
Vref vref 0 DC 2.5
Vcm vcm 0 DC 2.5
Vin inp vcm DC 0 AC 1
X1 inp vcm rg1 rg2 vcc 0 vref out {spec["spice_subckt"]}
Rg rg1 rg2 {rg_ohm} noisy=0
Rload out vref 100k noisy=0

* Overdrive check (Vdiff=+0.5V -> ideal 2.5 + 5.5 = 8.0V, must clamp near 4.95V)
Vin_od inp_od vcm DC 0.5
X2 inp_od vcm rg1b rg2b vcc 0 vref out_od {spec["spice_subckt"]}
Rg2 rg1b rg2b {rg_ohm} noisy=0

.control
set noaskquit
set wr_vecnames
op
echo "DC_OUT=" $&v(out)
echo "DC_OD=" $&v(out_od)
ac dec 40 10 10Meg
meas ac gain_low find vm(out) at=100
let target_mag = gain_low / sqrt(2)
meas ac f3db when vm(out)=target_mag fall=1
noise v(out) Vin dec 20 100 5k
setplot noise1
wrdata noise.dat inoise_spectrum onoise_spectrum
quit
.endc
.end
"""
    with tempfile.TemporaryDirectory() as td:
        cir_path = Path(td) / "smoke_ina333.cir"
        cir_path.write_text(cir, encoding="utf-8")
        proc = subprocess.run([ng, "-b", str(cir_path)], cwd=td, capture_output=True, text=True, timeout=30)
        assert proc.returncode == 0, f"ngspice failed for INA333:\n{proc.stderr}\n{proc.stdout}"
        assert "Error:" not in proc.stdout and "Error:" not in proc.stderr

        dc_out = _parse_measure(proc.stdout, "DC_OUT")
        dc_od = _parse_measure(proc.stdout, "DC_OD")
        gain_low = _parse_measure(proc.stdout, "gain_low")
        f3db = _parse_measure(proc.stdout, "f3db")

        arr = np.loadtxt(Path(td) / "noise.dat", skiprows=1)
        idx = int(np.argmin(np.abs(arr[:, 0] - 1000.0)))
        en_in_nv = float(arr[idx, 1]) * 1e9

        assert abs(dc_out - 2.5) < 5e-3
        assert abs(gain_low - expected_gain) / expected_gain < 0.01
        assert abs(f3db - expected_f3db) / expected_f3db < 0.20
        assert abs(en_in_nv - spec["noise_nv_rt_hz"]) / spec["noise_nv_rt_hz"] < 0.15
        assert 4.85 <= dc_od <= 4.98


def test_v2_aux_models_spice_smoke() -> None:
    ng = resolve_ngspice()
    cir = f"""* Phase 1 ngspice smoke test for REF3025, TL431, BAT54S
.include "{AUX_LIB.as_posix()}"
Vcc vcc 0 DC 5.0
Xref vcc vref25 0 REF3025_AFE
Rref_load vref25 0 10k

Rtl vcc tl_k 1k
Xtl tl_k tl_k 0 TL431_AFE

Vin_hi in_hi 0 DC 10.0
Rprot in_hi clamped 1k
Xbat 0 vcc clamped BAT54S_AFE

.control
set noaskquit
op
echo "VREF3025=" $&v(vref25)
echo "VTL431=" $&v(tl_k)
echo "VCLAMP=" $&v(clamped)
quit
.endc
.end
"""
    with tempfile.TemporaryDirectory() as td:
        cir_path = Path(td) / "smoke_aux.cir"
        cir_path.write_text(cir, encoding="utf-8")
        proc = subprocess.run([ng, "-b", str(cir_path)], cwd=td, capture_output=True, text=True, timeout=30)
        assert proc.returncode == 0, f"ngspice failed for AUX models:\n{proc.stderr}\n{proc.stdout}"
        vref25 = _parse_measure(proc.stdout, "VREF3025")
        vtl431 = _parse_measure(proc.stdout, "VTL431")
        vclamp = _parse_measure(proc.stdout, "VCLAMP")
        assert 2.48 <= vref25 <= 2.52
        assert 2.45 <= vtl431 <= 2.55
        assert 5.15 <= vclamp <= 5.55
