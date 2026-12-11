"""Multi-Agent Red-Team Engineering Critic for AFE designs (v2.0 Phase 3).

Catches subtle analog-engineering defects that native ERC/DRC cannot detect:
  1. FILTER_CAP_DIELECTRIC_X7R    : Active filter caps using X7R/Y5V instead of C0G/NP0
  2. OPAMP_SUPPLY_VIOLATION       : Op-amp supply voltage outside [vcc_min_v, vcc_max_v]
  3. NON_R2R_LARGE_SWING_RISK     : Non-R2R op-amp on single-supply large output swing
  4. PRECISION_PASSIVE_OR_CAL_GAP : High-precision spec lacking 1% resistors or software cal
  5. TEST_POINT_MISSING_OR_BAD_REF: Missing TP_VBIAS/TP_S1/TP_VOUT/TP_GND or bad U? prefix
  6. DECAP_DISTANCE_EXCEEDED      : Decoupling cap > 5.0 mm from op-amp power pins (PCB meta)

Can optionally record captured CRITICAL/HIGH findings into `memory/lessons_learned.json`.
"""

from __future__ import annotations

import argparse
import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from engine.calc_afe import DEFAULT_PARTS_PATH, PROJECT_ROOT, load_parts_catalog
from engine.memory_store import DEFAULT_MEMORY_PATH, record_lesson

DEFAULT_RED_TEAM_REPORT = PROJECT_ROOT / "outputs" / "red_team_report.json"

REQUIRED_TEST_POINTS = ("TP_VBIAS", "TP_S1", "TP_VOUT", "TP_GND")
C0G_DIELECTRICS = {"C0G", "NP0", "C0G/NP0"}


def _finding(
    *,
    code: str,
    severity: str,
    category: str,
    message: str,
    evidence: dict[str, Any],
    fix_action: str,
) -> dict[str, Any]:
    return {
        "code": code,
        "severity": severity,  # CRITICAL | HIGH | MEDIUM
        "category": category,
        "message": message,
        "evidence": evidence,
        "fix_action": fix_action,
    }


def _check_filter_dielectrics(params: dict[str, Any]) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    stages = params.get("stages") or {}

    # 1. Sallen-Key 2nd-order LPF capacitors
    s2 = stages.get("stage2_sallen_key_lpf") or {}
    for cap_ref, diel_key, lbl_key in [
        ("C_SK1", "c_sk1_dielectric", "c_sk1_label"),
        ("C_SK2", "c_sk2_dielectric", "c_sk2_label"),
    ]:
        diel = str(s2.get(diel_key) or "").strip().upper()
        if diel and diel not in C0G_DIELECTRICS:
            findings.append(
                _finding(
                    code="FILTER_CAP_DIELECTRIC_X7R",
                    severity="CRITICAL",
                    category="dielectric_integrity",
                    message=(
                        f"Active Sallen-Key filter capacitor {cap_ref} ({s2.get(lbl_key)}) uses Class-II "
                        f"dielectric '{diel}' instead of Class-I C0G/NP0; DC bias & thermal drift will shift fc and Q."
                    ),
                    evidence={"ref": cap_ref, "dielectric": diel, "label": s2.get(lbl_key), "stage": "stage2_sallen_key_lpf"},
                    fix_action=f"Replace {cap_ref} with 0805 C0G/NP0 precision capacitor template (LCSC C49326666).",
                )
            )

    # 2. Generic filter_capacitors list (for notch_50hz / ina_afe / tia_afe designs)
    for cap in params.get("filter_capacitors") or []:
        diel = str(cap.get("dielectric") or "").strip().upper()
        if diel and diel not in C0G_DIELECTRICS:
            findings.append(
                _finding(
                    code="FILTER_CAP_DIELECTRIC_X7R",
                    severity="CRITICAL",
                    category="dielectric_integrity",
                    message=f"Filter capacitor {cap.get('ref')} uses '{diel}' instead of C0G/NP0.",
                    evidence=dict(cap),
                    fix_action=f"Replace {cap.get('ref')} with C0G/NP0 dielectric (LCSC C49326666).",
                )
            )
    return findings


def _check_opamp_supply_and_swing(params: dict[str, Any], catalog: dict[str, Any]) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    spec = params.get("spec") or {}
    op = params.get("opamp") or {}
    op_name = str(op.get("part_name") or "")
    vcc_v = float(spec.get("vcc_v", 5.0))
    cat_op = (catalog.get("opamps") or {}).get(op_name, op)

    vmin = float(cat_op.get("vcc_min_v", 0.0))
    vmax = float(cat_op.get("vcc_max_v", 99.0))
    if not (vmin <= vcc_v <= vmax):
        findings.append(
            _finding(
                code="OPAMP_SUPPLY_VIOLATION",
                severity="CRITICAL",
                category="supply_constraint",
                message=f"Op-amp {op_name} supply range [{vmin}V, {vmax}V] does not support Vcc={vcc_v}V.",
                evidence={"opamp": op_name, "vcc_v": vcc_v, "vcc_range_v": [vmin, vmax]},
                fix_action=f"Replace {op_name} with a supply-compatible op-amp (e.g., MCP6002 or OPA2376 for {vcc_v}V).",
            )
        )

    voh = vcc_v - float(cat_op.get("voh_drop_v", 0.0))
    vol = float(cat_op.get("vol_offset_v", 0.0))
    vbias = float(spec.get("target_vbias_v", vcc_v / 2.0))
    gain = float(spec.get("target_gain_vv", 1.0))
    vin_pp = float(spec.get("vin_pp_v", 0.0))
    vout_hi = vbias + 0.5 * vin_pp * gain
    vout_lo = vbias - 0.5 * vin_pp * gain
    is_r2r = bool(cat_op.get("rail_to_rail_out", False))

    if (not is_r2r) and (vout_hi > voh - 0.15 or vout_lo < vol + 0.15):
        findings.append(
            _finding(
                code="NON_R2R_LARGE_SWING_RISK",
                severity="CRITICAL",
                category="rail_headroom",
                message=(
                    f"Non-rail-to-rail op-amp {op_name} (VOH={voh:.2f}V, VOL={vol:.2f}V) faces clipping "
                    f"under expected output swing [{vout_lo:.2f}V, {vout_hi:.2f}V] on {vcc_v}V single supply."
                ),
                evidence={
                    "opamp": op_name,
                    "vcc_v": vcc_v,
                    "vout_range_v": [round(vout_lo, 3), round(vout_hi, 3)],
                    "rail_limit_v": [round(vol, 3), round(voh, 3)],
                },
                fix_action="Switch op-amp to single-supply rail-to-rail MCP6002 (C116706) or OPA2376 (C46316).",
            )
        )
    return findings


def _check_precision_and_calibration(
    params: dict[str, Any],
    *,
    sim_report: dict[str, Any] | None,
    cal_report: dict[str, Any] | None,
    passive_tolerances_pct: dict[str, float] | None,
    require_high_precision: bool,
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    if not require_high_precision:
        return findings

    if passive_tolerances_pct:
        bad_refs = [
            ref
            for ref in ("R_f", "R_g", "R_sk1", "R_sk2")
            if ref in passive_tolerances_pct and float(passive_tolerances_pct[ref]) > 1.5
        ]
        if bad_refs:
            findings.append(
                _finding(
                    code="PRECISION_RESISTOR_MISSING",
                    severity="HIGH",
                    category="tolerance_budget",
                    message=f"High-precision design still uses >1% resistors on critical gain/filter refs: {bad_refs}.",
                    evidence={"non_1pct_critical_refs": bad_refs},
                    fix_action="Upgrade critical gain/filter resistors to 0805 ±1% Basic Part template (LCSC C17414).",
                )
            )

    if cal_report is None or cal_report.get("status") != "PASS":
        raw_err = abs(float(((sim_report or {}).get("metrics") or {}).get("gain_error_pct") or 0.0))
        findings.append(
            _finding(
                code="SOFTWARE_CALIBRATION_MISSING",
                severity="HIGH",
                category="calibration_gap",
                message=(
                    f"High-precision AFE lacks verified software calibration profile "
                    f"(uncompensated E24 hardware gain error = {raw_err:.2f}%)."
                ),
                evidence={"raw_gain_error_pct": raw_err, "cal_report_present": cal_report is not None},
                fix_action="Run engine/firmware_cal_gen.py to generate afe_cal_driver.h/.c/.py and verify error < 0.05%.",
            )
        )
    return findings


def _check_test_points_and_decap(
    *,
    sch_layout: dict[str, Any] | None,
    pcb_layout_meta: dict[str, Any] | None,
    require_test_points: bool,
    decap_max_mm: float = 5.0,
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    if sch_layout is not None:
        placements = sch_layout.get("placements") or []
        present_des = {str(p.get("designator") or "") for p in placements}
        # Flag any TP_SMD_5015 that erroneously kept U? / U2 / U3 designator
        bad_tp_des = [
            str(p.get("designator") or "")
            for p in placements
            if (p.get("role") == "test_point_smd" or p.get("lcsc_part_id") == "C2906768")
            and not str(p.get("designator") or "").startswith("TP_")
        ]
        if bad_tp_des:
            findings.append(
                _finding(
                    code="TEST_POINT_BAD_DESIGNATOR",
                    severity="CRITICAL",
                    category="testability",
                    message=f"SMD test point(s) kept illegal non-TP designator(s): {bad_tp_des}.",
                    evidence={"bad_designators": bad_tp_des},
                    fix_action="Force TP_SMD_5015 designators to TP_VBIAS, TP_S1, TP_VOUT, TP_GND in eda_bridge.py.",
                )
            )
        if require_test_points:
            missing_tps = [tp for tp in REQUIRED_TEST_POINTS if tp not in present_des]
            if missing_tps:
                findings.append(
                    _finding(
                        code="MISSING_TEST_POINTS",
                        severity="HIGH",
                        category="testability",
                        message=f"Missing mandatory bench debug test point(s): {missing_tps}.",
                        evidence={"missing_test_points": missing_tps},
                        fix_action="Enable enable_test_points=True in eda_bridge.py to add C2906768 TP_VBIAS/TP_S1/TP_VOUT/TP_GND.",
                    )
                )

    if pcb_layout_meta is not None:
        comps = {str(c.get("designator") or ""): c for c in (pcb_layout_meta.get("components") or [])}
        if "U1" in comps and "C_DEC" in comps:
            u1, cdec = comps["U1"], comps["C_DEC"]
            # Check distance in mm (supports both x_mm/y_mm and x_mil/y_mil formats)
            if "x_mm" in u1 and "x_mm" in cdec:
                dist_mm = math.hypot(float(u1["x_mm"]) - float(cdec["x_mm"]), float(u1["y_mm"]) - float(cdec["y_mm"]))
            elif "x" in u1 and "x" in cdec:
                dist_mm = math.hypot(float(u1["x"]) - float(cdec["x"]), float(u1["y"]) - float(cdec["y"])) / 39.37007874
            else:
                dist_mm = 0.0
            if dist_mm > decap_max_mm:
                findings.append(
                    _finding(
                        code="DECAP_TOO_FAR",
                        severity="HIGH",
                        category="analog_layout",
                        message=f"Decoupling cap C_DEC is {dist_mm:.2f} mm from U1 (limit <= {decap_max_mm:.1f} mm).",
                        evidence={"distance_mm": round(dist_mm, 3), "limit_mm": decap_max_mm},
                        fix_action=f"Move C_DEC within <= {decap_max_mm:.1f} mm of U1 VCC/GND pins and re-run DRC.",
                    )
                )
    return findings


def _check_auxiliary_power_and_esd(params: dict[str, Any]) -> list[dict[str, Any]]:
    """Rule 7: Optional negative charge-pump (TPS60403) flying cap, decoupling, and Vin <= 5.5V checks."""
    findings: list[dict[str, Any]] = []
    aux = params.get("auxiliary_power")
    if not isinstance(aux, dict):
        return findings
    part = str(aux.get("part_name") or "").upper()
    if part == "TPS60403":
        vin = float(aux.get("vin_v", 5.0))
        if vin > 5.5 or vin < 1.6:
            findings.append(
                _finding(
                    code="CHARGE_PUMP_VIN_OVERVOLTAGE",
                    severity="CRITICAL",
                    category="power_integrity",
                    message=f"TPS60403 input Vin={vin:.2f}V violates rated [1.6V, 5.5V] operating window.",
                    evidence={"vin_v": vin, "allowed_range_v": [1.6, 5.5]},
                    fix_action="Clamp or regulate TPS60403 input supply within 1.6V-5.5V (e.g. 5.0V rail).",
                )
            )
        cfly = aux.get("c_fly_uf")
        if cfly is None or float(cfly) < 0.47:
            findings.append(
                _finding(
                    code="CHARGE_PUMP_MISSING_FLYING_CAP",
                    severity="CRITICAL",
                    category="power_integrity",
                    message=f"TPS60403 missing or undersized flying capacitor C_FLY ({cfly} uF; require >= 0.47 uF).",
                    evidence={"c_fly_uf": cfly, "min_uf": 0.47},
                    fix_action="Add 1uF X7R 0805 flying capacitor C_FLY across TPS60403 pins 5 (CFLY+) and 3 (CFLY-).",
                )
            )
        cin = aux.get("c_in_uf")
        cout = aux.get("c_out_uf")
        if cin is None or cout is None or float(cin) < 0.47 or float(cout) < 0.47:
            findings.append(
                _finding(
                    code="CHARGE_PUMP_MISSING_DECOUPLING",
                    severity="HIGH",
                    category="power_integrity",
                    message=f"TPS60403 missing/undersized input/output decoupling caps (C_IN={cin} uF, C_OUT={cout} uF).",
                    evidence={"c_in_uf": cin, "c_out_uf": cout, "min_uf": 0.47},
                    fix_action="Add 1uF X7R decoupling capacitors on both TPS60403 IN (pin 2) and OUT (pin 1).",
                )
            )
    return findings


def run_red_team_audit(
    params: dict[str, Any],
    *,
    sim_report: dict[str, Any] | None = None,
    cal_report: dict[str, Any] | None = None,
    sch_layout: dict[str, Any] | None = None,
    pcb_layout_meta: dict[str, Any] | None = None,
    passive_tolerances_pct: dict[str, float] | None = None,
    require_high_precision: bool = True,
    require_test_points: bool = True,
    parts_path: Path = DEFAULT_PARTS_PATH,
    record_to_memory: bool = False,
    memory_path: Path = DEFAULT_MEMORY_PATH,
    out_report_path: Path | None = None,
) -> dict[str, Any]:
    """Run full beyond-ERC/DRC Red-Team Engineering Critic audit."""
    catalog = load_parts_catalog(parts_path)
    findings: list[dict[str, Any]] = []
    findings.extend(_check_filter_dielectrics(params))
    findings.extend(_check_opamp_supply_and_swing(params, catalog))
    findings.extend(
        _check_precision_and_calibration(
            params,
            sim_report=sim_report,
            cal_report=cal_report,
            passive_tolerances_pct=passive_tolerances_pct,
            require_high_precision=require_high_precision,
        )
    )
    findings.extend(
        _check_test_points_and_decap(
            sch_layout=sch_layout,
            pcb_layout_meta=pcb_layout_meta,
            require_test_points=require_test_points,
        )
    )
    findings.extend(_check_auxiliary_power_and_esd(params))

    penalties = {"CRITICAL": 35, "HIGH": 20, "MEDIUM": 10}
    score = max(0, 100 - sum(penalties.get(f["severity"], 10) for f in findings))
    verdict = "PASS" if len(findings) == 0 else "REJECT"

    recorded_ids: list[str] = []
    if record_to_memory:
        for f in findings:
            if f["severity"] not in ("CRITICAL", "HIGH"):
                continue
            if f["code"] == "FILTER_CAP_DIELECTRIC_X7R":
                lid = "red_team_filter_cap_must_be_c0g"
                rec = record_lesson(
                    lesson_id=lid,
                    source="red_team_critic",
                    symptom_code=f["code"],
                    trigger_conditions={"topology": params.get("topology", "noninv_sallen_key")},
                    root_cause=f["message"],
                    avoidance_action={"enforce_filter_dielectric": "C0G"},
                    store_path=memory_path,
                )
                recorded_ids.append(rec["lesson_id"])
            elif f["code"] == "NON_R2R_LARGE_SWING_RISK":
                ev = f["evidence"]
                lid = f"red_team_avoid_{str(ev['opamp']).lower()}_large_swing_single_supply"
                rec = record_lesson(
                    lesson_id=lid,
                    source="red_team_critic",
                    symptom_code=f["code"],
                    trigger_conditions={
                        "vcc_range_v": [1.8, 6.0],
                        "min_vout_pp_ratio": 0.55,
                        "opamp_if_selected": [ev["opamp"], "auto"],
                    },
                    root_cause=f["message"],
                    avoidance_action={"avoid_opamps": [ev["opamp"]], "prefer_opamp": "MCP6002"},
                    store_path=memory_path,
                )
                recorded_ids.append(rec["lesson_id"])

    report = {
        "schema_version": "2.0.0",
        "audited_at_utc": datetime.now(timezone.utc).isoformat(),
        "verdict": verdict,
        "score_100": score,
        "finding_count": len(findings),
        "severity_counts": {
            "CRITICAL": sum(1 for f in findings if f["severity"] == "CRITICAL"),
            "HIGH": sum(1 for f in findings if f["severity"] == "HIGH"),
            "MEDIUM": sum(1 for f in findings if f["severity"] == "MEDIUM"),
        },
        "findings": findings,
        "recorded_lesson_ids": recorded_ids,
    }

    if out_report_path is not None:
        out_report_path.parent.mkdir(parents=True, exist_ok=True)
        out_report_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Run AFE-Pilot v2.0 Red-Team Engineering Critic.")
    parser.add_argument("--params", type=Path, default=PROJECT_ROOT / "outputs" / "circuit_params.json")
    parser.add_argument("--sim-report", type=Path, default=PROJECT_ROOT / "outputs" / "sim_report.json")
    parser.add_argument("--cal-report", type=Path, default=PROJECT_ROOT / "outputs" / "calibration_report.json")
    parser.add_argument("--out", type=Path, default=DEFAULT_RED_TEAM_REPORT)
    args = parser.parse_args()

    params = json.loads(args.params.read_text(encoding="utf-8"))
    sim_rep = json.loads(args.sim_report.read_text(encoding="utf-8")) if args.sim_report.exists() else None
    cal_rep = json.loads(args.cal_report.read_text(encoding="utf-8")) if args.cal_report.exists() else None
    report = run_red_team_audit(
        params,
        sim_report=sim_rep,
        cal_report=cal_rep,
        require_test_points=False,
        out_report_path=args.out,
    )
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
