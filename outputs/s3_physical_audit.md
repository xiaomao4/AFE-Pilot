# AFE-Pilot v3.0 — Phase 11D (S3) 五大核心数字独立物理审计报告

- **生成时间 (UTC)**：`2026-12-14T09:13:21.385375+00:00`
- **审计目标**：对噪声（`0.02%`）、全温区温漂、削波自愈 THD、ADC 反冲建立、ADS1115 校准误差（`0.01028%`）五大关键指标执行**独立闭式手算与器件手册边界核对**，明确区分「代码自洽 / 理想量化残差 / 行为宏模型仿真 / 真实硅片误差下界」，规范有效数字并补齐前置条件。

---

## 一、五大核心指标口径与证据等级总表

| 编号 | 历史口径 | 独立手算复核 | 证据等级 (`evidence_tier`) | 规范有效数字表述 | 真实硅片误差下界（答辩必声明） |
| :---: | :--- | :--- | :--- | :--- | :--- |
| **M1_NOISE_CROSSCHECK** | 4 源噪声 RSS vs ngspice 偏差仅 0.02% (49.922 uVrms vs 49.911 uVrms) | ENBW=`1109.63 Hz`, 偏差=`0.022%`, RTI=`1.008 µVrms` | `code_to_spice_self_consistency` | 输出白噪声 49.9 uVrms（通带 RTI 1.01 uVrms，3 位有效数字）；0.02% 仅表征解析积分与白噪声宏模型代码自洽。 | MCP6002 datasheet DS21733E white-noise typical spread +/-15%..30% plus unmodeled 1/f corner (~1 kHz); real-board RMS noise can exceed white-noise macro prediction by 20%..60% in 10Hz..1kHz band. |
| **M2_THERMAL_DRIFT_BUDGET** | MCP6002 5075.695 uV vs OPA2333 524.851 uV vs GS8552 409.239 uV vs TP5552 278.325 uV vs OPA2376 134.171 uV | ΔR=`93337.3 Ω`, OPA2333@85°C 手算=`524.85 µV` | `datasheet_worst_case_analytical_model` | 最坏温漂 RTI 误差（3 位有效数字，-20°C~+85°C，ΔR=93.3 kΩ）：MCP6002 5.08 mV | OPA2333 0.525 mV | GS8552 0.409 mV | TP5552 0.278 mV | OPA2376 0.134 mV。 | Actual chopper op-amp (OPA2333/GS8552/TP5552) Ib vs T is non-exponential; unmatched 100 kOhm R_in_bias inflates Ib*DeltaR (422 uV on OPA2333). Domestic proxies GS8552/TP5552 carry proxy_degraded_confidence. |
| **M3_CLIPPING_SELF_HEAL_THD** | LM358 -> MCP6002: THD 22.04% -> 0.108% (Phase 4 refactor) / 23.96% (Phase 1 afe_loop) | 理论峰值=`4.58 V` > VOH `3.50 V` (超轨 `1.08 V`) | `behavioral_macro_model_transient_sim` | 行为宏模型瞬态仿真 THD：22.0% → 0.11%（3 位/2 位有效数字；需实板音频分析仪/示波器复测真实硅片谐波）。 | Real MCP6002 silicon crossover distortion near 4.16 Vpp on 5V rail (DS21733E) depends on output sink/source current and input common-mode transition; behavioral macro does not model input-stage crossover distortion. |
| **M4_ADC_KICKBACK_AND_STABILITY** | 12-bit SAR 1.277 -> 0.488 LSB (22ohm+3.3nF C0G); ADS1115 0.745 -> 0.337 LSB | 1 LSB=`805.664 µV`, ΔV(0+)手算=`22.52 mV` vs SPICE `21.6 mV` | `ngspice_transient_plus_middlebrook_ac_verified` | 12-bit 1 MSPS SAR（Vref=3.3 V, Csh=30 pF, Rsw=120 Ω, tacq=400 ns, 最坏 0→2.5 V）：直连 1.28 LSB → 双目标 RC 隔离 < 0.50 LSB 且 PM >= 45°；ADS1115（Vref=4.096 V, tacq=600 ns）：0.75 → 0.34 LSB。 | Real op-amp high-frequency |Zo(f)| rises near f_ugb (MCP6002 DS21733E Fig.2-20: 100..300 ohm), so keep >=10 deg PM margin and verify step ringing on bench scope. |
| **M5_ADS1115_JOINT_CALIBRATION** | ADS1115 (0xC0E3) 反向注入 SPICE 实测增益 · 误差 1.131% -> 0.01028% (110x) | code=`10565`, 量化残差=`53.36 µV` -> `0.01028%` | `ideal_16bit_quantization_residual` | 消除 E24 标称离散误差（-1.12%）后的理想 16-bit 量化残差极限约 0.010%（2 位有效数字）；未做单板外部基准两点实测标定前，真实硬件系统精度受 1% 电阻随机公差（~±1.4%）与 ADS1115 内部基准增益误差（最大 ±0.15%）约束。 | TI ADS1115 datasheet SBAS444D: internal reference initial gain error +/-0.01% typ / +/-0.15% max, gain drift 5..40 ppm/C, INL +/-1 LSB max, offset +/-1..3 LSB; plus uncalibrated 1% E24 resistor random spread ~+/-1.4% (requires per-board 2-point bench calibration against precision reference to approach <0.05%). |

---

## 二、逐项独立物理复核与前置条件明细

### 1. 4-Source Output Noise RSS vs ngspice-47 .noise (0.02%) (`VERIFIED_WITH_SCOPE_CORRECTION`)
- **证据等级**：`code_to_spice_self_consistency`
- **模型置信度**：`calibrated_datasheet_behavioral`
- **规范表述**：输出白噪声 49.9 uVrms（通带 RTI 1.01 uVrms，3 位有效数字）；0.02% 仅表征解析积分与白噪声宏模型代码自洽。
- **前置条件**：`{"opamp": "MCP6002 (behavioral proxy en=28 nV/sqrt(Hz), NO 1/f flicker corner modeled)", "integration_band_hz": [10.0, 100000.0], "temperature_c": 27.0, "passband_gain_vv": 49.53, "filter_fc_hz": 999.0}`
- **真实物理误差下界**：MCP6002 datasheet DS21733E white-noise typical spread +/-15%..30% plus unmodeled 1/f corner (~1 kHz); real-board RMS noise can exceed white-noise macro prediction by 20%..60% in 10Hz..1kHz band.

### 2. Full-Temperature (-20C..+85C) DC Offset & Thermal Drift Budget (`VERIFIED_WITH_SIGFIG_AND_PRECONDITION_DISCLOSURE`)
- **证据等级**：`datasheet_worst_case_analytical_model`
- **模型置信度**：`mixed (calibrated_datasheet_behavioral + proxy_degraded_confidence for GS8552/TP5552)`
- **规范表述**：最坏温漂 RTI 误差（3 位有效数字，-20°C~+85°C，ΔR=93.3 kΩ）：MCP6002 5.08 mV | OPA2333 0.525 mV | GS8552 0.409 mV | TP5552 0.278 mV | OPA2376 0.134 mV。
- **前置条件**：`{"temp_range_c": [-20.0, 85.0], "temp_ref_c": 25.0, "vin_full_scale_mv": 84.0, "source_bias_resistor_mismatch_ohm": 93337.3, "resistor_tcr_ppm_per_c": {"MCP6002": 100.0, "precision_opamps": 25.0}, "summation_rule": "Linear worst-case sum (conservative upper bound) with CMOS Ib doubling per +10C above 25C"}`
- **真实物理误差下界**：Actual chopper op-amp (OPA2333/GS8552/TP5552) Ib vs T is non-exponential; unmatched 100 kOhm R_in_bias inflates Ib*DeltaR (422 uV on OPA2333). Domestic proxies GS8552/TP5552 carry proxy_degraded_confidence.

### 3. Single-Supply Top-Rail Clipping Self-Heal THD (22.04% -> 0.108%) (`VERIFIED_WITH_BEHAVIORAL_MODEL_DISCLOSURE`)
- **证据等级**：`behavioral_macro_model_transient_sim`
- **模型置信度**：`calibrated_datasheet_behavioral`
- **规范表述**：行为宏模型瞬态仿真 THD：22.0% → 0.11%（3 位/2 位有效数字；需实板音频分析仪/示波器复测真实硅片谐波）。
- **前置条件**：`{"vcc_v": 5.0, "vbias_v": 2.5, "vin_pp_mv": 84.0, "f_test_hz": 100.0, "vout_pp_expected_v": 4.16, "r_load_ohm": 100000.0}`
- **真实物理误差下界**：Real MCP6002 silicon crossover distortion near 4.16 Vpp on 5V rail (DS21733E) depends on output sink/source current and input common-mode transition; behavioral macro does not model input-stage crossover distortion.

### 4. SAR ADC & ADS1115 Charge-Kickback Settling + Phase 11C Stability Superseding (`VERIFIED_AND_SUPERSEDED_BY_S2_DUAL_OBJECTIVE`)
- **证据等级**：`ngspice_transient_plus_middlebrook_ac_verified`
- **模型置信度**：`calibrated_datasheet_behavioral`
- **规范表述**：12-bit 1 MSPS SAR（Vref=3.3 V, Csh=30 pF, Rsw=120 Ω, tacq=400 ns, 最坏 0→2.5 V）：直连 1.28 LSB → 双目标 RC 隔离 < 0.50 LSB 且 PM >= 45°；ADS1115（Vref=4.096 V, tacq=600 ns）：0.75 → 0.34 LSB。
- **前置条件**：`{"sar_12bit": {"vref_v": 3.3, "c_sh_pf": 30.0, "r_sw_ohm": 120.0, "t_acq_ns": 400.0, "v_sh_init_v": 0.0, "v_target_v": 2.5}, "ads1115_16bit": {"vref_v": 4.096, "c_sh_pf": 15.0, "r_sw_ohm": 180.0, "t_acq_ns": 600.0, "v_sh_init_v": 0.0, "v_target_v": 2.5}}`
- **真实物理误差下界**：Real op-amp high-frequency |Zo(f)| rises near f_ugb (MCP6002 DS21733E Fig.2-20: 100..300 ohm), so keep >=10 deg PM margin and verify step ringing on bench scope.

### 5. ADS1115 Hardware-Software Joint Calibration (1.131% -> 0.01028%) (`VERIFIED_WITH_CRITICAL_HARDWARE_FLOOR_DISCLOSURE`)
- **证据等级**：`ideal_16bit_quantization_residual`
- **模型置信度**：`ideal_quantization_model (requires bench 2-point calibration for real silicon <0.05%)`
- **规范表述**：消除 E24 标称离散误差（-1.12%）后的理想 16-bit 量化残差极限约 0.010%（2 位有效数字）；未做单板外部基准两点实测标定前，真实硬件系统精度受 1% 电阻随机公差（~±1.4%）与 ADS1115 内部基准增益误差（最大 ±0.15%）约束。
- **前置条件**：`{"adc": "TI ADS1115 (C37593, PGA +/-6.144V, Config 0xC0E3, 860 SPS, LSB=187.5 uV)", "calibration_scope": "Cancels deterministic E24 nominal rounding error (-1.12%) ONLY; assumes noiseless ideal reference & zero component tolerance", "test_input_range_mv": "[-37.8, +37.8] mV (25%, 50%, 90% of +/-42 mV peak)"}`
- **真实物理误差下界**：TI ADS1115 datasheet SBAS444D: internal reference initial gain error +/-0.01% typ / +/-0.15% max, gain drift 5..40 ppm/C, INL +/-1 LSB max, offset +/-1..3 LSB; plus uncalibrated 1% E24 resistor random spread ~+/-1.4% (requires per-board 2-point bench calibration against precision reference to approach <0.05%).

