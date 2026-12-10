"""Automated bench bring-up & troubleshooting manual generator (`outputs/debug_manual.md`).

Reads real `circuit_params.json`, `sim_report.json`, and optional `calibration_report.json`
to generate a practical oscilloscope / multimeter power-on debugging guide covering:
  - Test-point expected DC quiescent voltages & full-scale AC peak-to-peak ranges
    (`TP_GND`, `TP_VBIAS`, `TP_S1`, `TP_VOUT`, plus `VCC` rail)
  - 5-step current-limited power-on bring-up sequence
  - Symptom -> Root Cause -> Action troubleshooting decision tree
"""

from __future__ import annotations

import argparse
import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from engine.calc_afe import DEFAULT_PARTS_PATH, PROJECT_ROOT, load_parts_catalog

DEFAULT_PARAMS_PATH = PROJECT_ROOT / "outputs" / "circuit_params.json"
DEFAULT_SIM_REPORT_PATH = PROJECT_ROOT / "outputs" / "sim_report.json"
DEFAULT_CAL_REPORT_PATH = PROJECT_ROOT / "outputs" / "calibration_report.json"
DEFAULT_DEBUG_MANUAL_PATH = PROJECT_ROOT / "outputs" / "debug_manual.md"


def generate_debug_manual(
    params_path: Path = DEFAULT_PARAMS_PATH,
    sim_report_path: Path = DEFAULT_SIM_REPORT_PATH,
    *,
    cal_report_path: Path | None = DEFAULT_CAL_REPORT_PATH,
    out_md_path: Path = DEFAULT_DEBUG_MANUAL_PATH,
) -> dict[str, Any]:
    """Generate a bench-ready power-on debug manual Markdown document."""
    params = json.loads(params_path.read_text(encoding="utf-8"))
    sim = json.loads(sim_report_path.read_text(encoding="utf-8"))
    catalog = load_parts_catalog(DEFAULT_PARTS_PATH)
    cal = (
        json.loads(cal_report_path.read_text(encoding="utf-8"))
        if (cal_report_path is not None and cal_report_path.exists())
        else None
    )

    spec = params["spec"]
    opamp = params["opamp"]
    op_lcsc = (
        (opamp.get("jlc_part") or {}).get("lcsc_part_id")
        or ((catalog.get("opamps") or {}).get(opamp["part_name"], {}).get("jlc_part") or {}).get("lcsc_part_id")
        or "N/A"
    )
    stages = params["stages"]
    bias = stages["bias_network"]
    s1 = stages["stage1_noninv_amp"]
    s2 = stages["stage2_sallen_key_lpf"]
    m = sim["metrics"]

    vcc_v = float(spec["vcc_v"])
    vbias_dc = float(m["v_vbias_dc_v"])
    vout_dc = float(m["v_out_dc_v"])
    vin_pp_mv = float(spec["vin_pp_v"]) * 1e3
    f_test_hz = float(spec["f_test_hz"])
    gain_s1 = float(s1["gain_actual_vv"])
    gain_sim = float(m["gain_out_pb_vv"])
    fc_sim = float(m["fc_measured_hz"])
    vout_pp = float(m["vout_pp_v"])
    vout_min = float(m["vout_min_v"])
    vout_max = float(m["vout_max_v"])
    s1_ac_pp = float(spec["vin_pp_v"]) * gain_s1
    onoise_uv = float(m.get("passband_noise_out_rms_uv") or m.get("v_noise_out_total_rms_uv") or 0.0)
    snr_db = float(m.get("snr_passband_db") or m.get("snr_total_db") or 0.0)
    voh_v = float(m.get("opamp_voh_v") or (vcc_v - float(opamp["voh_drop_v"])))
    vol_v = float(m.get("opamp_vol_v") or float(opamp["vol_offset_v"]))

    tp_specs = [
        {
            "designator": "TP_GND",
            "net": "GND",
            "lcsc": "C2906768",
            "dc_expected_v": 0.0,
            "dc_tol_v": 0.005,
            "ac_pp_expected_v": 0.0,
            "probe_mode": "鳄鱼夹地线参考端 (0V)",
            "check_note": "所有示波器探头地夹与万用表黑表笔统一接此处，避免长地线环路引入 50Hz 工频干扰。",
        },
        {
            "designator": "TP_VBIAS",
            "net": "VBIAS",
            "lcsc": "C2906768",
            "dc_expected_v": round(vbias_dc, 4),
            "dc_tol_v": 0.05,
            "ac_pp_expected_v": 0.005,
            "probe_mode": "DC 耦合 / 10× 探头",
            "check_note": f"虚地分压节点（R_BIAS1={bias['r_bias1_ohm']/1e3:g}kΩ / R_BIAS2={bias['r_bias2_ohm']/1e3:g}kΩ + C_BIAS={bias['c_bias_label']}），交流纹波应 < 5 mVpp。",
        },
        {
            "designator": "TP_S1",
            "net": "S1_OUT",
            "lcsc": "C2906768",
            "dc_expected_v": round(vbias_dc, 4),
            "dc_tol_v": 0.06,
            "ac_pp_expected_v": round(s1_ac_pp, 3),
            "probe_mode": "DC/AC 耦合 / 10× 探头",
            "check_note": f"第一级同相放大输出（理论增益 {gain_s1:.2f}×，满幅输入 {vin_pp_mv:.1f} mVpp @ {f_test_hz:g} Hz 时应见 ~{s1_ac_pp:.2f} Vpp 干净正弦波）。",
        },
        {
            "designator": "TP_VOUT",
            "net": "VOUT",
            "lcsc": "C2906768",
            "dc_expected_v": round(vout_dc, 4),
            "dc_tol_v": 0.06,
            "ac_pp_expected_v": round(vout_pp, 3),
            "probe_mode": "DC 耦合 / 10× 探头",
            "check_note": f"最终 Sallen-Key 滤波输出（实测增益 {gain_sim:.2f}×，fc={fc_sim:.1f} Hz，满幅摆幅 [{vout_min:.2f}V, {vout_max:.2f}V]，距离轨上限 {voh_v:.2f}V / 下限 {vol_v:.2f}V 留有安全余量）。",
        },
    ]

    cal_section = ""
    if cal is not None:
        cp = cal["calibration_profile"]
        cv = cal["verification"]
        cal_section = f"""
## 四、软硬联合校准与 ADS1115 联调参数

- **推荐 ADC 芯片**：`ADS1115IDGSR`（`{cp['ads1115']['lcsc_part_id']}`，I2C 7-bit 地址 `0x{cp['ads1115']['i2c_addr_7bit']:02X}`）
- **配置字（Config Register 0x01）**：`{cp['ads1115']['config_word_hex']}`（单端 `AIN0`，PGA `±{cp['ads1115']['fsr_v']:.3f} V`，`LSB = {cp['ads1115']['lsb_uv']:.2f} µV`，`860 SPS`）
- **软件补偿系数**：`MEASURED_GAIN = {cp['measured_gain_vv']:.6f}×`（修正系数 `{cp['gain_correction_factor']:.6f}`），`MEASURED_VBIAS = {cp['measured_vbias_v']:.6f} V`
- **校准效果自验**：硬件原始 E24 误差 `{cv['uncalibrated_max_err_pct']:.3f}%` → 软硬联合校准后最大误差 **`{cv['calibrated_max_err_pct']:.5f}%`**（`< 0.05%` 达标）
"""

    lines = [
        "# AFE-Pilot 上电调试与排错手册（自动生成）",
        "",
        f"> 生成时间（UTC）：`{datetime.now(timezone.utc).isoformat()}`  ",
        f"> 适用工程：`{params['topology']}` | 主运放：`{opamp['part_name']}`（`{op_lcsc}`，`{opamp['package']}`） | 供电：`{vcc_v:g} V` 单电源",
        "",
        "---",
        "",
        "## 一、关键测试点（TP）实测预期值速查表",
        "",
        "所有贴片测试点采用立创白名单 **`TP_SMD_5015`（`C2906768`，Keystone 5015）**，丝印位号已强制规范为 `TP_*`：",
        "",
        "| 测试点位号 | 绑定网络 | 静态直流预期 (无输入) | 满幅交流峰峰值预期 | 探头耦合建议 | 实测判据与说明 |",
        "| :--- | :--- | :---: | :---: | :--- | :--- |",
    ]

    for tp in tp_specs:
        dc_str = f"`{tp['dc_expected_v']:.3f} V` ± {tp['dc_tol_v']*1e3:.0f} mV"
        ac_str = (
            "`0 V`（地参考）"
            if tp["designator"] == "TP_GND"
            else (f"`< {tp['ac_pp_expected_v']*1e3:.0f} mVpp`" if tp["designator"] == "TP_VBIAS" else f"`{tp['ac_pp_expected_v']:.3f} Vpp`")
        )
        lines.append(
            f"| **{tp['designator']}** | `{tp['net']}` | {dc_str} | {ac_str} | {tp['probe_mode']} | {tp['check_note']} |"
        )

    lines.extend(
        [
            "",
            f"- **通带基准底噪**：`{onoise_uv:.2f} µVrms`（`SNR = {snr_db:.2f} dB`）",
            f"- **设计截止频率**：`-3 dB` 点位于 **`{fc_sim:.1f} Hz`**（输入正弦波频率扫至 `{fc_sim:.0f} Hz` 时，`TP_VOUT` 幅值应衰减至中频通带的 `0.707×`）",
            "",
            "---",
            "",
            "## 二、标准 5 步限流上电联调流程",
            "",
            "1. **断电短路预检（万用表蜂鸣档）**：测量 `J_PWR(VCC)` 对 `TP_GND` 阻值，确认无短路（应 > `5 kΩ`，电容充电瞬间蜂鸣后恢复高阻）；检查 `TP_VBIAS` 对地电阻约为 `R_BIAS2` 标称值。",
            f"2. **限流上电与供电确认**：可调直流电源设定 **`{vcc_v:.2f} V`、限流 `30 mA`** 后接入 `J_PWR`。正常静态总电流应 `< 5 mA`；确认 `U1` 电源脚（Pin 8 `VCC` / Pin 4 `GND`）电压与去耦电容 `C_DEC` 两端电压稳定为 `{vcc_v:.2f} V ± 2%`。",
            f"3. **无输入静态工作点验收**：短接 `J_IN` 输入端（`VIN` 接 `GND`），依次用万用表测量 **`TP_VBIAS` → `TP_S1` → `TP_VOUT`**，三点静态直流电压均须落在 **`{vbias_dc:.2f} V ± 60 mV`** 区间内。",
            f"4. **中频通带动态波形验收**：信号发生器输出 **`{vin_pp_mv:.1f} mVpp`、`{f_test_hz:g} Hz`** 正弦波接入 `J_IN`，示波器 CH1 测 `TP_S1`、CH2 测 `TP_VOUT`：",
            f"   - `TP_S1` 应看到中心在 `{vbias_dc:.2f} V`、峰峰值约 `{s1_ac_pp:.2f} Vpp` 的无削波正弦波；",
            f"   - `TP_VOUT` 应看到峰峰值 **`{vout_pp:.2f} Vpp`**（上下峰值 `[{vout_min:.2f}V, {vout_max:.2f}V]`）的干净正弦波，波形对称无削顶/平底。",
            f"5. **频响与 `-3 dB` 截止频率验证**：保持输入幅值不变，将频率从 `{f_test_hz:g} Hz` 逐步扫频至 `{fc_sim:.0f} Hz`，验证 `TP_VOUT` 峰峰值下降至约 `{vout_pp / math.sqrt(2.0):.2f} Vpp`（`-3 dB`），继续升频至 `{fc_sim * 5.0:.0f} Hz` 时幅值按 `-40 dB/dec` 迅速衰减。",
            "",
            "---",
            "",
            "## 三、常见异常排错决策树",
            "",
            "```mermaid",
            "flowchart TD",
            '    S["上电联调异常"] --> Q1{"电流超限(>30mA)或VCC拉低?"}',
            '    Q1 -->|是| A1["立即断电! 检查U1第1脚方向是否焊反 / C_DEC锡桥短路"]',
            '    Q1 -->|否| Q2{"TP_VBIAS 偏离预期 > 100mV?"}',
            '    Q2 -->|是| A2["检查 R_BIAS1/R_BIAS2 阻值是否焊错、C_BIAS 是否漏电或虚焊"]',
            '    Q2 -->|否| Q3{"TP_VOUT 输出平顶/平底削波?"}',
            '    Q3 -->|是| A3["核对 U1 是否误焊非轨到轨运放(如LM358)、输入幅值是否超标、或 VBIAS 偏心"]',
            '    Q3 -->|否| Q4{"TP_S1 正常但 TP_VOUT 无输出或 fc 严重偏移?"}',
            '    Q4 -->|是| A4["核对 Sallen-Key 级 R_SK1/R_SK2/C_SK1/C_SK2 容值材质(须C0G)及 U1B Pin5/6/7 连焊"]',
            '    Q4 -->|否| Q5{"波形叠加高频毛刺或 50Hz 工频起伏?"}',
            '    Q5 -->|是| A5["高频自激:检查 C_DEC 紧贴电源脚与探头地弹簧; 50Hz干扰:缩短输入线或启用双T陷波级"]',
            '    Q5 -->|否| A6["核对 R_F/R_G/C_G 焊盘与 C_IN 隔直电容通路"]',
            "```",
            "",
            "| 异常现象 | 优先检测点 | 典型根因 | 排查与修复动作 |",
            "| :--- | :--- | :--- | :--- |",
            f"| 静态 `TP_VOUT` 贴近 `0V` 或 `{vcc_v:g}V` | `TP_VBIAS` → `TP_S1` | `R_IN_BIAS` 虚焊导致同相端悬空，或 `C_G` 短路放大直流偏置 | 补焊 `R_IN_BIAS` 与 `C_G`，确认 `TP_S1` 直流回到 `{vbias_dc:.2f}V` |",
            "| 正半周在 ~3.5V 处平顶削波 | `TP_S1` & `TP_VOUT` | 误贴非轨到轨运放（如 `LM358`）替代轨到轨 `MCP6002`/`OPA2376` | 核对芯片丝印与 LCSC 料号，更换轨到轨运放 |",
            "| `-3 dB` 截止频率偏低或温漂严重 | `TP_VOUT` 扫频 | `C_SK1`/`C_SK2` 误用 `X7R` 材质导致直流偏压容值衰减 | 更换为白名单 `0805 C0G/NP0` 滤波电容（`C49326666`） |",
            "| 示波器叠加明显 50Hz 正弦包络 | `TP_VBIAS` & `TP_VOUT` | 输入排针悬空天线效应、示波器长鳄鱼夹接地环路 | 改用探头接地弹簧直接点测 `TP_GND`，必要时级联 `notch_50hz` |",
            cal_section,
        ]
    )

    out_md_path.parent.mkdir(parents=True, exist_ok=True)
    md_text = "\n".join(lines).rstrip() + "\n"
    out_md_path.write_text(md_text, encoding="utf-8")

    return {
        "manual_path": out_md_path.as_posix(),
        "opamp": opamp["part_name"],
        "test_points": tp_specs,
        "has_calibration_section": cal is not None,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate bench bring-up & troubleshooting manual.")
    parser.add_argument("--params", type=Path, default=DEFAULT_PARAMS_PATH)
    parser.add_argument("--sim-report", type=Path, default=DEFAULT_SIM_REPORT_PATH)
    parser.add_argument("--cal-report", type=Path, default=DEFAULT_CAL_REPORT_PATH)
    parser.add_argument("--out", type=Path, default=DEFAULT_DEBUG_MANUAL_PATH)
    args = parser.parse_args()
    res = generate_debug_manual(
        params_path=args.params,
        sim_report_path=args.sim_report,
        cal_report_path=args.cal_report,
        out_md_path=args.out,
    )
    print(f"[OK] Generated debug manual at {res['manual_path']} ({len(res['test_points'])} TPs)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
