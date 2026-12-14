"""Fuzzy natural-language AFE specification parser & missing-boundary clarifier.

Parses Chinese/English free-form hardware requirements (e.g., Wheatstone bridge
differential sensing, photodiode photocurrent TIA, 50Hz-notched bio-potential AFE,
or general single-supply AFE), extracts explicit electrical quantities, detects
unspecified engineering boundaries, and emits:
  - `extracted_specs`: values explicitly stated by the user
  - `missing_boundaries`: list of critical missing engineering constraints
  - `clarification_questions`: prioritized follow-up questions with options
  - `default_assumptions`: domain-tailored sensible engineering defaults
  - `resolved_spec`: merged structured spec ready for downstream synthesis
"""

from __future__ import annotations

import argparse
import json
import re
from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class ClarificationQuestion:
    field: str
    question: str
    recommended_default: Any
    options: list[str]
    reason: str


TOPOLOGY_DEFAULTS: dict[str, dict[str, Any]] = {
    "ina_afe": {
        "vcc_v": 5.0,
        "target_vbias_v": 2.5,
        "vin_pp_v": 0.020,  # 20 mVpp differential bridge signal
        "target_gain_vv": 100.0,
        "target_fc_hz": 200.0,
        "f_sig_min_hz": 1.0,
        "f_sig_max_hz": 100.0,
        "f_test_hz": 20.0,
        "use_ref3025": True,
        "enable_lpf": True,
        "enable_notch_50hz": False,
        "enable_adc_ads1115": False,
    },
    "tia_afe": {
        "vcc_v": 5.0,
        "target_vbias_v": 0.25,  # small dark-offset bias so 0uA doesn't slam into 0V rail
        "iin_max_a": 20e-6,  # 20 uA peak photocurrent
        "target_vout_swing_v": 2.0,  # -> Rf = 100 kOhm
        "target_rf_ohm": 100_000.0,
        "c_pd_f": 20e-12,  # 20 pF typical silicon photodiode junction capacitance
        "r_shunt_ohm": 100_000_000.0,
        "target_fc_hz": 10_000.0,
        "f_test_hz": 1_000.0,
        "enable_notch_50hz": False,
        "enable_adc_ads1115": False,
    },
    "notch_50hz": {
        "vcc_v": 5.0,
        "target_vbias_v": 2.5,
        "vin_pp_v": 0.010,  # 10 mVpp bio-potential signal
        "target_gain_vv": 100.0,
        "f_notch_hz": 50.0,
        "notch_q": 4.0,
        "target_fc_hz": 150.0,
        "f_sig_min_hz": 0.5,
        "f_sig_max_hz": 150.0,
        "f_test_hz": 10.0,
        "enable_notch_50hz": True,
        "enable_adc_ads1115": False,
    },
    "noninv_sallen_key": {
        "vcc_v": 5.0,
        "target_vbias_v": 2.5,
        "vin_pp_v": 0.020,
        "target_gain_vv": 50.0,
        "target_fc_hz": 1_000.0,
        "f_sig_min_hz": 10.0,
        "f_sig_max_hz": 500.0,
        "f_test_hz": 100.0,
        "enable_notch_50hz": False,
        "enable_adc_ads1115": False,
    },
}


def _classify_topology(text: str) -> tuple[str, float, list[str]]:
    t = text.lower()
    scores: dict[str, tuple[int, list[str]]] = {
        "ina_afe": (0, []),
        "tia_afe": (0, []),
        "notch_50hz": (0, []),
        "noninv_sallen_key": (0, []),
    }

    patterns: dict[str, list[tuple[str, int, str]]] = {
        "ina_afe": [
            (r"电桥|惠斯通|wheatstone|应变片|strain\s*gauge|称重|load\s*cell", 4, "bridge/strain-gauge"),
            (r"仪表放大|仪放|ina333|ad623|instrumentation", 4, "instrumentation-amp"),
            (r"热电偶|thermocouple|差分信号|差分输入|differential", 3, "differential-sensing"),
        ],
        "tia_afe": [
            (r"光电二极管|photodiode|光电流|photocurrent", 5, "photodiode-current"),
            (r"跨阻|tia\b|transimpedance|电流转电压|i-?v转换", 5, "transimpedance"),
            (r"\b\d+(?:\.\d+)?\s*(?:na|ua|µa|μa|微安|纳安)\b", 2, "micro/nano-amp-input"),
        ],
        "notch_50hz": [
            (r"50\s*hz.*(?:陷波|抑制|滤除|工频|notch)|工频(?:陷波|抑制|干扰)", 5, "50Hz-notch"),
            (r"生物电|心电|脑电|肌电|\becg\b|\beeg\b|\bemg\b|biopotential", 4, "biopotential"),
            (r"双\s*t|twin-?t|陷波|notch", 3, "twin-t-notch"),
        ],
        "noninv_sallen_key": [
            (r"sallen-?key|巴特沃斯|butterworth|同相放大|单端|低通滤波", 2, "single-ended-lpf"),
        ],
    }

    for topo, rules in patterns.items():
        sc = 0
        hits: list[str] = []
        for pat, weight, tag in rules:
            if re.search(pat, t, re.I):
                sc += weight
                hits.append(tag)
        scores[topo] = (sc, hits)

    best_topo = max(scores.keys(), key=lambda k: scores[k][0])
    best_score, best_hits = scores[best_topo]
    if best_score == 0:
        return "noninv_sallen_key", 0.55, ["default_general_afe"]
    confidence = min(0.98, 0.65 + 0.08 * best_score)
    return best_topo, round(confidence, 2), best_hits


def _extract_supply_voltage(text: str) -> float | None:
    patterns = [
        r"(?:单电源|供电|电源|vcc|vdd)\s*[:=：为]?\s*(\d+(?:\.\d+)?)\s*v",
        r"(\d+(?:\.\d+)?)\s*v\s*(?:单电源|供电|电源)",
    ]
    for pat in patterns:
        m = re.search(pat, text, re.I)
        if m:
            val = float(m.group(1))
            if 1.5 <= val <= 36.0:
                return val
    return None


def _extract_input_voltage_pp(text: str) -> float | None:
    patterns = [
        r"(?:输入|信号|差分|幅值|峰峰值|vin)\s*[^\d\n]{0,8}?(\d+(?:\.\d+)?)\s*(uvpp|µvpp|μvpp|mvpp|vpp|uv|µv|μv|mv)\b",
        r"(\d+(?:\.\d+)?)\s*(uvpp|µvpp|μvpp|mvpp|vpp)\b",
    ]
    for pat in patterns:
        m = re.search(pat, text, re.I)
        if m:
            val = float(m.group(1))
            unit = m.group(2).lower()
            if unit.startswith(("u", "µ", "μ")):
                return val * 1e-6
            if unit.startswith("m"):
                return val * 1e-3
            return val
    return None


def _extract_input_current_a(text: str) -> float | None:
    m = re.search(r"(\d+(?:\.\d+)?)\s*(na|ua|µa|μa|ma|纳安|微安|毫安)", text, re.I)
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2).lower()
    if unit in ("na", "纳安"):
        return val * 1e-9
    if unit in ("ua", "µa", "μa", "微安"):
        return val * 1e-6
    if unit in ("ma", "毫安"):
        return val * 1e-3
    return None


def _extract_gain_vv(text: str) -> float | None:
    m = re.search(r"(?:增益|放大|gain)\s*[:=：为]?\s*(\d+(?:\.\d+)?)\s*(?:倍|x|×|v/v)?\b", text, re.I)
    if m:
        val = float(m.group(1))
        if 1.0 <= val <= 10_000.0:
            return val
    m_db = re.search(r"(?:增益|放大|gain)\s*[:=：为]?\s*(\d+(?:\.\d+)?)\s*db\b", text, re.I)
    if m_db:
        return round(10.0 ** (float(m_db.group(1)) / 20.0), 4)
    return None


def _extract_transimpedance_ohm(text: str) -> float | None:
    m = re.search(r"(?:跨阻|rf|反馈电阻)\s*[:=：为]?\s*(\d+(?:\.\d+)?)\s*(m|meg|k)?\s*(?:ω|ohm|欧)", text, re.I)
    if not m:
        return None
    val = float(m.group(1))
    pref = (m.group(2) or "").lower()
    if pref in ("m", "meg"):
        return val * 1e6
    if pref == "k":
        return val * 1e3
    return val


def _extract_cutoff_hz(text: str) -> float | None:
    patterns = [
        r"(?:截止频率|截止|带宽|低通|fc|bw|bandwidth)\s*[:=：为]?\s*(\d+(?:\.\d+)?)\s*(mhz|khz|hz)\b",
        r"(\d+(?:\.\d+)?)\s*(mhz|khz|hz)\s*(?:带宽|截止|低通|lpf)",
    ]
    for pat in patterns:
        m = re.search(pat, text, re.I)
        if m:
            val = float(m.group(1))
            unit = m.group(2).lower()
            if unit == "mhz":
                return val * 1e6
            if unit == "khz":
                return val * 1e3
            return val
    return None


def _extract_flags(text: str) -> dict[str, bool]:
    t = text.lower()
    flags: dict[str, bool] = {}
    if re.search(r"50\s*hz.*(?:陷波|抑制|滤除|工频|notch)|工频(?:陷波|抑制)", t, re.I):
        flags["enable_notch_50hz"] = True
    elif re.search(r"不需要.*50\s*hz|无陷波|no\s*notch", t, re.I):
        flags["enable_notch_50hz"] = False

    if re.search(r"\badc\b|ads1115|i2c\s*输出|数字化|模数转换", t, re.I):
        flags["enable_adc_ads1115"] = True
    elif re.search(r"纯模拟|不需要\s*adc|no\s*adc", t, re.I):
        flags["enable_adc_ads1115"] = False
    return flags


def parse_fuzzy_requirement(
    requirement_text: str,
    overrides: dict[str, Any] | None = None,
    *,
    strict_completeness: bool = False,
) -> dict[str, Any]:
    """Parse natural-language AFE requirements and produce clarification questions + defaults."""
    text = (requirement_text or "").strip()
    if not text:
        raise ValueError("requirement_text must not be empty")

    topology, confidence, matched_signals = _classify_topology(text)
    defaults = dict(TOPOLOGY_DEFAULTS[topology])

    extracted: dict[str, Any] = {}
    vcc = _extract_supply_voltage(text)
    if vcc is not None:
        extracted["vcc_v"] = vcc

    if topology == "tia_afe":
        iin = _extract_input_current_a(text)
        if iin is not None:
            extracted["iin_max_a"] = iin
        rf = _extract_transimpedance_ohm(text)
        if rf is not None:
            extracted["target_rf_ohm"] = rf
    else:
        vin_pp = _extract_input_voltage_pp(text)
        if vin_pp is not None:
            extracted["vin_pp_v"] = vin_pp
        gain = _extract_gain_vv(text)
        if gain is not None:
            extracted["target_gain_vv"] = gain

    fc = _extract_cutoff_hz(text)
    if fc is not None:
        extracted["target_fc_hz"] = fc

    extracted.update(_extract_flags(text))
    if overrides:
        extracted.update(overrides)

    # Identify missing critical engineering boundaries & generate structured clarification questions
    missing: list[str] = []
    questions: list[ClarificationQuestion] = []

    if "vcc_v" not in extracted:
        missing.append("vcc_v")
        questions.append(
            ClarificationQuestion(
                field="vcc_v",
                question="系统可用单电源供电电压是多少？（决定运放选型与最大输出摆幅）",
                recommended_default=defaults["vcc_v"],
                options=["5.0V (推荐默认)", "3.3V (低功耗MCU同源)", "12.0V / 15.0V (高摆幅/宽带)"],
                reason="供电电压属于器件硬约束（如 NE5532 需 >=10V，OPA2333/INA333 上限 5.5V）。",
            )
        )

    if topology == "tia_afe":
        if "iin_max_a" not in extracted:
            missing.append("iin_max_a")
            questions.append(
                ClarificationQuestion(
                    field="iin_max_a",
                    question="光电二极管的最大光电流范围与结电容 C_pd 大约是多少？",
                    recommended_default=f"{defaults['iin_max_a']*1e6:.0f} uA (C_pd={defaults['c_pd_f']*1e12:.0f} pF)",
                    options=["1 uA ~ 20 uA (推荐默认, Rf=100k)", "10 nA ~ 1 uA (微弱光, Rf=1M)", "20 uA ~ 200 uA (强光, Rf=10k)"],
                    reason="光电流决定跨阻 Rf，结电容 C_pd 决定相位补偿电容 Cf 防自激。",
                )
            )
    else:
        if "vin_pp_v" not in extracted:
            missing.append("vin_pp_v")
            questions.append(
                ClarificationQuestion(
                    field="vin_pp_v",
                    question="输入传感器信号的有效峰峰值范围（以及期望放大倍数）是多少？",
                    recommended_default=f"{defaults['vin_pp_v']*1e3:.1f} mVpp, G={defaults['target_gain_vv']:.0f}x",
                    options=[
                        f"{defaults['vin_pp_v']*1e3:.0f} mVpp / G={defaults['target_gain_vv']:.0f}x (推荐默认)",
                        "1~5 mVpp 微弱信号 (G=200x~500x)",
                        "50~200 mVpp 中幅信号 (G=10x~20x)",
                    ],
                    reason="输入幅值与增益共同决定是否触碰电源轨削波与所需的 SNR 底噪门限。",
                )
            )

    if "target_fc_hz" not in extracted:
        missing.append("target_fc_hz")
        questions.append(
            ClarificationQuestion(
                field="target_fc_hz",
                question="目标信号有效带宽 / 低通截止频率 fc 是多少？",
                recommended_default=f"{defaults['target_fc_hz']:.0f} Hz",
                options=[f"{defaults['target_fc_hz']:.0f} Hz (推荐默认)", "100 Hz (缓变/电桥/生物电)", "1 kHz ~ 10 kHz (中频/光电调制)"],
                reason="截止频率决定滤波阻容选型、运放 GBW 需求及积分总底噪。",
            )
        )

    if "enable_notch_50hz" not in extracted:
        missing.append("enable_notch_50hz")
        questions.append(
            ClarificationQuestion(
                field="enable_notch_50hz",
                question="现场环境是否需要串联 50Hz 工频有源双 T 陷波器（抑制 ≥20 dB）？",
                recommended_default=defaults["enable_notch_50hz"],
                options=[
                    "需要 50Hz 陷波 (生物电/长线弱信号推荐)" if topology == "notch_50hz" else "暂不需要 (推荐默认)",
                    "不需要" if topology == "notch_50hz" else "需要 50Hz 陷波 (工频干扰严重场景)",
                ],
                reason="50Hz 陷波可抑制市电共模耦合干扰，但会增加双运放与精密阻容成本。",
            )
        )

    if "enable_adc_ads1115" not in extracted:
        missing.append("enable_adc_ads1115")
        questions.append(
            ClarificationQuestion(
                field="enable_adc_ads1115",
                question="后端是否需要板载 16-bit I2C ADC（ADS1115）直接输出数字量，还是仅保留模拟输出排针？",
                recommended_default=defaults["enable_adc_ads1115"],
                options=["仅保留模拟 VOUT + 测试点 TP (推荐默认)", "集成 ADS1115 16-bit I2C 数字输出"],
                reason="决定是否引入数模混合分区、3.3V LDO 及 I2C 上拉/去耦电路。",
            )
        )

    # Merge resolved_spec (user explicit values override defaults; derive Vbias = Vcc/2 when Vcc changed)
    resolved = dict(defaults)
    resolved.update(extracted)
    if "vcc_v" in extracted and "target_vbias_v" not in extracted and topology != "tia_afe":
        resolved["target_vbias_v"] = round(float(resolved["vcc_v"]) / 2.0, 4)
    if topology == "tia_afe" and "iin_max_a" in extracted and "target_rf_ohm" not in extracted:
        swing = min(float(defaults["target_vout_swing_v"]), max(0.5, float(resolved["vcc_v"]) - 1.0))
        resolved["target_rf_ohm"] = round(swing / float(extracted["iin_max_a"]), 2)
    resolved["topology"] = topology

    from engine.confidence_layer import evaluate_spec_completeness

    completeness = evaluate_spec_completeness(text, extracted_specs=extracted, topology=topology)
    blocking = bool(completeness["blocking_for_synthesis"])

    return {
        "input_text": text,
        "recommended_topology": topology,
        "topology_confidence": confidence,
        "matched_signals": matched_signals,
        "extracted_specs": extracted,
        "missing_boundaries": missing,
        "needs_clarification": len(missing) > 0 or blocking,
        "blocking_for_synthesis": blocking,
        "missing_critical_fields": completeness["missing_critical_fields"],
        "clarification_checklist": completeness["clarification_checklist"],
        "clarification_questions": [asdict(q) for q in questions],
        "default_assumptions": defaults,
        "resolved_spec": None if (strict_completeness and blocking) else resolved,
        "confidence_envelope": completeness["confidence_envelope"],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Parse natural-language AFE requirements & identify missing boundaries.")
    parser.add_argument("requirement", type=str, help="Natural-language AFE requirement description")
    args = parser.parse_args()
    print(json.dumps(parse_fuzzy_requirement(args.requirement), indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
