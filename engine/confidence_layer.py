"""Global Confidence, Evidence Provenance & Honesty Layer (Phase 11E / S4).

Enforces structured scientific honesty across AFE-Pilot v3.0.0:
  1. Unified Evidence & Confidence Taxonomy:
       - `evidence_type`   in {"simulation", "closed_form_calc", "rule_check", "datasheet", "bench_measured"}
       - `confidence_tier` in {"verified_physics", "proxy_degraded_confidence", "heuristic_rule", "bench_verification_required"}
  2. Automatic Model Provenance Downgrade:
       - Cross-references `configs/spice_model_provenance.json`; any domestic behavioral proxy
         (GS8552, TP5552, COS722) or non-output-loop IC automatically downgrades simulation
         claims to `proxy_degraded_confidence` with `bench_verification_required = True`.
  3. Mandatory Software-Unverifiable Physical Declarations:
       - Explicitly appends `bench_verification_required` items for PCB thermal rise & airflow
         drift, real silicon 1/f flicker noise & EMI floor, and high-Z flux leakage / probe
         parasitics / external-reference two-point bench calibration.
  4. Deterministic Missing-Boundary Guard (`evaluate_spec_completeness`):
       - Emits a structured `clarification_checklist` and sets `blocking_for_synthesis = True`
         when critical boundaries (supply rail, signal amplitude, target bandwidth, or
         sensor/source impedance) are missing, preventing blind parameter hallucination.
"""

from __future__ import annotations

import re
from typing import Any

from engine.stability_analyzer import DEFAULT_PROVENANCE_PATH, get_part_model_provenance

EVIDENCE_TYPES: tuple[str, ...] = (
    "simulation",
    "closed_form_calc",
    "rule_check",
    "datasheet",
    "bench_measured",
)

CONFIDENCE_TIERS: tuple[str, ...] = (
    "verified_physics",
    "proxy_degraded_confidence",
    "heuristic_rule",
    "bench_verification_required",
)

MANDATORY_BENCH_VERIFICATION_ITEMS: tuple[dict[str, str], ...] = (
    {
        "item_id": "PCB_THERMAL_RISE_AND_AIRFLOW_DRIFT",
        "evidence_type": "bench_measured",
        "confidence_tier": "bench_verification_required",
        "scope": "实板铜箔温升、热电偶焊点电动势与机箱气流温差漂移",
        "instrument": "热像仪 + 6.5 位台式万用表（短接输入测 30 min 零漂）",
    },
    {
        "item_id": "SILICON_1F_FLICKER_NOISE_AND_EMI_FLOOR",
        "evidence_type": "bench_measured",
        "confidence_tier": "bench_verification_required",
        "scope": "真实硅片低频 1/f 闪烁噪声拐点、LDO 纹波与工频/空间 EMI 本底",
        "instrument": "低噪前置放大器 + 动态信号分析仪 / 示波器高分辨 FFT（屏蔽盒内）",
    },
    {
        "item_id": "SOLDER_FLUX_LEAKAGE_PARASITICS_AND_2PT_CAL",
        "evidence_type": "bench_measured",
        "confidence_tier": "bench_verification_required",
        "scope": "高阻节点助焊剂表面漏电、同轴线/探针分布电容阶跃振铃与外部精密基准两点标定",
        "instrument": "10× 低容探头示波器 50 mV 方波阶跃实测 + 精密基准源两点标定",
    },
)

_SOURCE_IMPEDANCE_OR_SENSOR_RE = re.compile(
    r"(?:"
    r"内阻|源阻|阻抗|source\s*imped|r_?src|r_?source|"
    r"\d+(?:\.\d+)?\s*(?:k|m|meg)?\s*(?:ohm|Ω|欧)|"
    r"电桥|惠斯通|wheatstone|应变片|strain\s*gauge|称重|load\s*cell|"
    r"热电偶|thermocouple|光电二极管|photodiode|光电流|tia\b|"
    r"心电|脑电|肌电|生物电|ecg|eeg|emg|麦克风|压电|piezo|ntc|pt100|rtd|霍尔|hall|分流|shunt"
    r")",
    re.IGNORECASE,
)


def validate_claim_annotation(claim: dict[str, Any]) -> dict[str, Any]:
    """Validate that a claim dictionary complies with the S4 evidence_type & confidence_tier taxonomy."""
    errors: list[str] = []
    ev = claim.get("evidence_type")
    ct = claim.get("confidence_tier")
    if ev not in EVIDENCE_TYPES:
        errors.append(f"Invalid evidence_type={ev!r}; expected one of {EVIDENCE_TYPES}")
    if ct not in CONFIDENCE_TIERS:
        errors.append(f"Invalid confidence_tier={ct!r}; expected one of {CONFIDENCE_TIERS}")
    if not str(claim.get("statement") or "").strip():
        errors.append("Missing non-empty statement")
    return {"valid": len(errors) == 0, "errors": errors}


def resolve_confidence_tier(
    *,
    evidence_type: str,
    opamp: str | None = None,
    heuristic: bool = False,
    bench_only: bool = False,
) -> tuple[str, dict[str, Any] | None]:
    """Resolve honest S4 confidence_tier using SPICE model provenance when an active part is involved."""
    if evidence_type not in EVIDENCE_TYPES:
        raise ValueError(f"Unsupported evidence_type={evidence_type!r}; must be in {EVIDENCE_TYPES}")
    if bench_only:
        return "bench_verification_required", None
    if heuristic or evidence_type == "rule_check":
        return "heuristic_rule", None

    prov: dict[str, Any] | None = None
    if opamp:
        prov = get_part_model_provenance(opamp, provenance_path=DEFAULT_PROVENANCE_PATH)
        if prov.get("confidence_tier") == "proxy_degraded_confidence" or prov.get("bench_verification_required"):
            return "proxy_degraded_confidence", prov

    return "verified_physics", prov


def build_claim(
    claim_id: str,
    statement: str,
    *,
    evidence_type: str,
    confidence_tier: str | None = None,
    source_ref: str = "",
    opamp: str | None = None,
    caveat: str | None = None,
) -> dict[str, Any]:
    """Construct a schema-valid S4 annotated engineering claim."""
    resolved_tier, prov = resolve_confidence_tier(
        evidence_type=evidence_type,
        opamp=opamp,
        heuristic=(confidence_tier == "heuristic_rule"),
        bench_only=(confidence_tier == "bench_verification_required"),
    )
    final_tier = confidence_tier if confidence_tier in CONFIDENCE_TIERS else resolved_tier
    # Enforce honest downgrade: never allow proxy_degraded_confidence op-amp simulation to claim verified_physics
    if (
        evidence_type == "simulation"
        and prov is not None
        and prov.get("confidence_tier") == "proxy_degraded_confidence"
        and final_tier == "verified_physics"
    ):
        final_tier = "proxy_degraded_confidence"

    item: dict[str, Any] = {
        "claim_id": claim_id,
        "statement": statement,
        "evidence_type": evidence_type,
        "confidence_tier": final_tier,
        "source_ref": source_ref,
    }
    if opamp:
        item["part_name"] = opamp
    if caveat:
        item["caveat"] = caveat
    elif prov and final_tier == "proxy_degraded_confidence":
        item["caveat"] = str(prov.get("verification_note") or "Behavioral proxy model; bench verification required.")
    return item


def build_bench_verification_manifest(
    *,
    opamp: str | None = None,
    include_adc_cal: bool = True,
) -> list[dict[str, str]]:
    """Return mandatory software-unverifiable physical verification items (always `bench_verification_required`)."""
    items = [dict(x) for x in MANDATORY_BENCH_VERIFICATION_ITEMS]
    if not include_adc_cal:
        items = [x for x in items if x["item_id"] != "SOLDER_FLUX_LEAKAGE_PARASITICS_AND_2PT_CAL"]
    if opamp:
        prov = get_part_model_provenance(opamp, provenance_path=DEFAULT_PROVENANCE_PATH)
        if prov.get("confidence_tier") == "proxy_degraded_confidence" or prov.get("bench_verification_required"):
            items.append(
                {
                    "item_id": f"PROXY_SILICON_VERIFICATION_{opamp.upper()}",
                    "evidence_type": "bench_measured",
                    "confidence_tier": "bench_verification_required",
                    "scope": f"{opamp} 当前采用手册行为代理模型（proxy_degraded_confidence），关键相位裕度/失真/温漂须实板复核",
                    "instrument": "示波器小信号阶跃振铃 + 音频/FFT 失真仪实测",
                }
            )
    return items


def build_confidence_envelope(
    *,
    evidence_type: str,
    opamp: str | None = None,
    heuristic: bool = False,
    extra_note: str | None = None,
    compact: bool = True,
) -> dict[str, Any]:
    """Build a compact S4 confidence envelope suitable for MCP summaries & JSON reports."""
    tier, prov = resolve_confidence_tier(evidence_type=evidence_type, opamp=opamp, heuristic=heuristic)
    bench_items = build_bench_verification_manifest(opamp=opamp)
    env: dict[str, Any] = {
        "evidence_type": evidence_type,
        "confidence_tier": tier,
        "bench_verification_required": [x["item_id"] for x in bench_items] if compact else bench_items,
    }
    if prov is not None:
        env["model_source"] = prov.get("model_source", "datasheet_behavioral_proxy")
    if extra_note:
        env["honesty_note"] = extra_note
    elif tier == "proxy_degraded_confidence":
        env["honesty_note"] = f"{opamp} uses a datasheet behavioral proxy; bench verification required before sign-off."
    elif evidence_type == "simulation":
        env["honesty_note"] = "ngspice-47 behavioral macro simulation; thermal rise, 1/f noise & PCB parasitics require bench verification."
    return env


def evaluate_spec_completeness(
    text_or_spec: str | dict[str, Any],
    *,
    extracted_specs: dict[str, Any] | None = None,
    topology: str | None = None,
) -> dict[str, Any]:
    """Deterministically audit whether critical electrical boundaries are present; block blind synthesis if missing."""
    raw_text = text_or_spec if isinstance(text_or_spec, str) else ""
    spec_dict: dict[str, Any] = (
        dict(extracted_specs)
        if extracted_specs is not None
        else (dict(text_or_spec) if isinstance(text_or_spec, dict) else {})
    )
    topo = str(topology or spec_dict.get("topology") or "noninv_sallen_key")

    checklist: list[dict[str, Any]] = []

    if spec_dict.get("vcc_v") is None:
        checklist.append(
            {
                "field": "vcc_v",
                "label": "供电轨压 (VCC / 双电源)",
                "why_critical": "供电电压决定运放最小工作压差（如 NE5532 >=10V）与最大不削波输出摆幅。",
                "question": "请明确可用供电轨压（如 3.3V 单电源、5.0V 单电源或 ±5V/±12V 双电源）？",
                "options": ["3.3V 单电源", "5.0V 单电源", "±5V / ±12V 双电源"],
                "blocking": True,
            }
        )

    has_amp = (
        (spec_dict.get("iin_max_a") is not None)
        if topo == "tia_afe"
        else (spec_dict.get("vin_pp_v") is not None)
    )
    if not has_amp:
        checklist.append(
            {
                "field": "iin_max_a" if topo == "tia_afe" else "vin_pp_v",
                "label": "输入信号幅值范围",
                "why_critical": "未知输入峰峰值或光电流范围时盲目算参将直接导致顶轨削波或动态范围浪费。",
                "question": "输入传感器信号的最大峰峰值（mVpp / uA）及期望输出满量程是多少？",
                "options": ["1~10 mVpp 微弱信号", "20~100 mVpp 中幅信号", "1~50 uA 光电流（TIA）"],
                "blocking": True,
            }
        )

    if spec_dict.get("target_fc_hz") is None:
        checklist.append(
            {
                "field": "target_fc_hz",
                "label": "目标信号带宽 / 低通截止频率 fc",
                "why_critical": "带宽决定 Sallen-Key 滤波阻容、运放 GBW 安全裕量及积分噪声底噪。",
                "question": "有效信号频率范围与低通截止频率 fc 是多少（Hz / kHz）？",
                "options": ["DC ~ 100 Hz（电桥/生物电）", "10 Hz ~ 1 kHz（通用传感器）", "1 kHz ~ 20 kHz（宽带/光电）"],
                "blocking": True,
            }
        )

    has_source_z = (
        spec_dict.get("source_impedance_ohm") is not None
        or spec_dict.get("r_shunt_ohm") is not None
        or spec_dict.get("sensor_type") is not None
        or bool(_SOURCE_IMPEDANCE_OR_SENSOR_RE.search(raw_text))
    )
    if not has_source_z:
        checklist.append(
            {
                "field": "sensor_or_source_impedance",
                "label": "传感器类型或等效源内阻",
                "why_critical": "源内阻决定是否需要高阻仪放/缓冲级，以及运放输入偏置电流 Ib*Rsrc 引起的温漂与电流噪声。",
                "question": "前端传感器类型或等效输出内阻大约是多少（如 350Ω 电桥、10kΩ NTC、高阻压电/光电）？",
                "options": ["低阻信号源（< 1 kΩ / 惠斯通电桥）", "中阻传感器（1 kΩ ~ 50 kΩ）", "高阻/电流型（> 100 kΩ / 光电二极管）"],
                "blocking": True,
            }
        )

    missing_fields = [c["field"] for c in checklist]
    blocking = len(missing_fields) > 0
    return {
        "complete": not blocking,
        "blocking_for_synthesis": blocking,
        "missing_critical_fields": missing_fields,
        "clarification_checklist": checklist,
        "recommended_action": "STOP_AND_ASK_USER" if blocking else "PROCEED_TO_SYNTHESIS",
        "confidence_envelope": build_confidence_envelope(
            evidence_type="rule_check",
            heuristic=True,
            extra_note="Deterministic boundary completeness check; blocks blind synthesis when critical specs are omitted.",
        ),
    }
