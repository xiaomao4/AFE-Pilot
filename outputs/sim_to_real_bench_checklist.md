# AFE-Pilot v2.0 — Sim-to-Real 双板投板制造与实验室点测对照清单

本手册面向 **嘉立创 2 层 FR4（`50mm × 40mm`，1.6mm，免费打样 + SMT 贴片）** 双板实物对比实验，所有预期电压、峰峰值与 THD 均由真实 `ngspice-47` 对同一激励（`Vcc = 5.00 V`，`Vin = 84 mVpp @ 100 Hz` 正弦波，目标 `50× / fc = 1 kHz`）仿真产出。

---

## 一、双板制造包总览与嘉立创下单指引

| 对比维度 | **Board A（重构前缺陷对照组）** | **Board B（AFE-Pilot 自动重构投板组）** |
| :--- | :--- | :--- |
| 制造包目录 | [`outputs/sim_to_real/board_a_before_lm358_x7r/`](sim_to_real/board_a_before_lm358_x7r/) | [`outputs/sim_to_real/board_b_after_mcp6002_c0g_tp/`](sim_to_real/board_b_after_mcp6002_c0g_tp/) |
| Gerber 制板文件 | `manufacturing/gerber.zip`（14 层，50×40mm） | `manufacturing/gerber.zip`（14 层，50×40mm） |
| 嘉立创 SMT 直传 BOM | `manufacturing/bom_jlc_smt.csv`（18 颗） | `manufacturing/bom_jlc_smt.csv`（22 颗）<br>*（国产平替备选：`bom_jlc_smt_domestic_tp5552.csv`）* |
| 贴片坐标文件（CPL） | `manufacturing/cpl_utf8.csv`（18 颗） | `manufacturing/cpl_utf8.csv`（22 颗） |
| 主运放（`U1`） | `LM358` (`C5145450`，非轨到轨 `VOH≈3.5V`) | `MCP6002` (`C116706`，轨到轨 `VOH≈4.97V`)<br>*（平替：思瑞浦 `TP5552 / C139523`）* |
| 滤波电容（`C_SK1 / C_SK2`） | `X7R`（存在直流偏压容值跌落） | **`C0G/NP0`**（Class-I 零直流偏压漂移） |
| 关键阻容精度 | 全板 `5%` 电阻 / `10%` 电容 | 定向升级 4 颗关键件为 **`1%`**（`R_F / R_SK1 / R_SK2 / C_SK2`） |
| 贴片测试点（`TP_SMD_5015`） | 无（`0` 颗） | **4 颗**（`TP_GND`、`TP_VBIAS`、`TP_S1`、`TP_VOUT`，`C2906768`） |
| 制造门禁核验状态 | **PASS**（ERC=`0` / DRC=`0` / 飞线=`0`） | **PASS**（ERC=`0` / DRC=`0` / 飞线=`0`） |

### 嘉立创下单快捷步骤
1. 在嘉立创下单助手上传 `gerber.zip`（2 层板、1.6mm 板厚、默认阻焊绿油/白丝印、5 片免费打样）。
2. 勾选 **SMT 贴片** → 上传 `bom_jlc_smt.csv` 与 `cpl_utf8.csv`（所有阻容/芯片/测试点均已补齐经实测验证的 `LCSC Part #`）。
3. 若需体验小批量打样降本，Board B 可直接改传 `bom_jlc_smt_domestic_tp5552.csv`（将 `U1` 换为国产轨到轨基础/低价料 `TP5552 / C139523`）。

---

## 二、实验室仪表激励设置与安全上电顺序

1. **直流稳压电源**（接 `J_PWR` Pin1=`VCC` / Pin2=`GND`）：设定 **`5.00 V`**，限流 **`50 mA`**；空载上电静态电流应 `< 5 mA`（若瞬间顶限流立即断电排查反接或桥连）。
2. **函数信号发生器**（接 `J_IN` Pin1=`VIN` / Pin2=`GND`，高阻负载模式 `High-Z`）：输出 **`100 Hz` 正弦波，峰峰值 `84 mVpp`（`29.7 mVrms`），DC 偏置 `0 V`**。
3. **示波器探头**：设置为 **`10×`** 衰减档位，接地弹簧针就近搭接 **`TP_GND`**（Board A 搭接 `J_OUT` GND 针），依次点测 `TP_VBIAS → TP_S1 → TP_VOUT`。

---

## 三、双板实测预期对照表（`ngspice-47` 基准）

| 测试点 / 指标 | **Board A（LM358 + X7R 对照组）预期实测** | **Board B（MCP6002 + C0G + TP 投板组）预期实测** | 实板对比判据 |
| :--- | :--- | :--- | :--- |
| **`TP_GND`** | `DC = 0.000 V` | `DC = 0.000 V` | 参考地基准（波纹 `< 5 mVpp`） |
| **`TP_VBIAS`** | `DC = 2.500 V` | `DC = 2.500 V` | 两板虚地分压均应居中在 `2.50 V ± 0.05 V` |
| **`TP_S1`（一级放大输出）** | `DC = 2.500 V`<br>`Vmax ≈ 3.498 V`（**顶轨削平**）<br>`Vmin ≈ 0.562 V` / `Vpp ≈ 2.936 V` | `DC = 2.500 V`<br>`Vmax ≈ 4.574 V`（**无削波**）<br>`Vmin ≈ 0.391 V` / `Vpp ≈ 4.183 V` | Board A 正半周在 `~3.50 V` 明显削顶，Board B 完整对称正弦 |
| **`TP_VOUT`（二级滤波输出）** | `Vmax ≈ 3.498 V` / `Vmin ≈ 0.562 V`<br>`Vpp ≈ 2.936 V`（压缩 `-29%`） | `Vmax ≈ 4.574 V` / `Vmin ≈ 0.391 V`<br>`Vpp ≈ 4.183 V`（线性满幅） | 直观展示“DRC=0 却削波废板 vs 物理自愈一次成功” |
| **通带增益 / `-3dB` 截止频率** | `Gain = 49.42×` / `fc = 997.6 Hz`（大信号失真） | `Gain = 49.44×` / `fc = 997.7 Hz` | 扫频 `100 Hz → 2 kHz` 验证 `1 kHz` 处衰减 `-3 dB` |
| **瞬态总谐波失真（THD）** | **`23.96%`（严重削波 FAIL）** | **`0.129%`（高线性度 PASS）** | Board B THD 压降超过 `180×` |
| **通带信噪比（SNR）** | `84.75 dB`（小信号理论，大信号已失真） | **`90.66 dB`** | 搭配 ADS1115 + `afe_cal_driver` 还原误差 `< 0.05%` |

---

## 四、实板探针数据回灌 MCP 工具 #11（Bench-to-SPICE 故障反演）

收到实物板卡并在示波器测得 Board A 的 `TP_VBIAS / TP_S1 / TP_VOUT` 读数后，直接将实测 JSON 传入 `diagnose_bench_measurements`（MCP 工具 #11），即可在 1 秒内通过 9 组 `ngspice-47` 物理假设反演出 Top-1 根因 `WRONG_OPAMP_NON_R2R_CLIPPING` 与热风枪换料方案：

```json
{
  "stimulus": {
    "vcc_v": 5.0,
    "vin_pp_v": 0.084,
    "freq_hz": 100.0
  },
  "probes": {
    "TP_VBIAS": {
      "dc_v": 2.5
    },
    "TP_S1": {
      "dc_v": 2.5,
      "vpp_v": 2.9359,
      "vmax_v": 3.4981,
      "vmin_v": 0.5622,
      "clipping_top": true,
      "clipping_bottom": false
    },
    "TP_VOUT": {
      "dc_v": 2.5,
      "vpp_v": 2.9359,
      "vmax_v": 3.4981,
      "vmin_v": 0.5622,
      "clipping_top": true,
      "clipping_bottom": false
    }
  },
  "symptoms": [
    "flat_top_clipping"
  ]
}
```

> 命令行一键复现：`.\.venv\Scripts\python.exe -m engine.sim_to_real_pack --mode verify`
