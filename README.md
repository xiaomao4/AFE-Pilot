#嘉立创EDA AI生态热身赛

# AFE-Pilot v2.0 — SPICE 物理仿真 × 多模态视觉审板 × 存量工程重构多闭环模拟前端自动设计 Agent

**杜绝 LLM 瞎猜引脚、顶轨炸板、误用 X7R 电容与“DRC 通过却调不通”的工程幻觉。**  
AFE-Pilot v2.0 面向模拟前端（AFE）全生命周期，打通「模糊需求解析 → 三分支帕累托成本-性能博弈 → `ngspice-47` 物理自愈与蒙特卡洛良率寻优 → 嘉立创 EDA 专业版 CLI 原理图/PCB/Gerber 成板 → 超越原生 DRC 的多模态视觉审板 → ADS1115 软硬联合校准 & 上电手册 → **存量 `.eprj3` 工程只读隔离反向体检与自动重构**」全自动闭环。

| 核心门禁指标 | 实测战绩（均由真实 `ngspice-47` / `lceda-pro 4.1.126` 产出） | 证据入口 |
| :--- | :--- | :--- |
| **24 变异体全链路召回** | 6 维度 × 4 真实物理故障变异体全跑真实引擎 · **检出 `24/24 (100%)` · 自愈/拦截 `24/24 (100%)`** | [`outputs/mutation_recall_report.json`](outputs/mutation_recall_report.json) |
| **存量 `.eprj3` 自动重构** | 源工程 SHA-256 100% 不变 · 1 轮收敛 · **缺陷 `14 → 0`** · `format validate = ok` | [`outputs/audit_refactor_summary.md`](outputs/audit_refactor_summary.md) |
| **SPICE 物理自愈** | `LM358` 3.50V 顶轨削波自动切轨到轨 `MCP6002` · **THD `22.04% → 0.108%`** | [`outputs/audit_refactor_report.json`](outputs/audit_refactor_report.json) |
| **帕累托 & 国产平替 SMT** | 40 颗实测白名单 · 排除欠压 `NE5532`/`TL072` · `MCP6002` `¥2.14` / 思瑞浦 `TP5552` 含换料费降本 | [`outputs/pareto_domestic_smt_summary.md`](outputs/pareto_domestic_smt_summary.md) |
| **寄生 / 示波器 FFT 反演** | TIA 寄生 `+2.94 dB → 0.14 dB` 自愈 · Rigol/Tek/Keysight `.csv` 直连反演 **100% Top-1 命中** | [`outputs/bench_csv_diagnosis_report.json`](outputs/bench_csv_diagnosis_report.json) |
| **精密噪声 & 温漂预算** | 4 源噪声 RSS vs `ngspice` 偏差仅 **`0.02%`** · `-20°C~+85°C` 零漂对比 + `INA199B1`/`TPS60403`/ESD | [`outputs/precision_error_budget_report.json`](outputs/precision_error_budget_report.json) |
| **双板打样 & 野生多页体检** | Board A/B 14 层 Gerber/BOM/CPL 5 重门禁全过 · 野生 `.eprj3` 压测 **3/3 命中 + 0 误报** | [`outputs/wild_eprj3_audit_summary.md`](outputs/wild_eprj3_audit_summary.md) · [`outputs/sim_to_real_bench_checklist.md`](outputs/sim_to_real_bench_checklist.md) |
| **ADC 电荷反冲 RC 闭环** | 12-bit SAR `1.277 → 0.488 LSB` (`22Ω+3.3nF C0G`) · ADS1115 `0.745 → 0.337 LSB` | [`outputs/adc_kickback_report.json`](outputs/adc_kickback_report.json) |
| **软硬联合误差清零** | ADS1115 (`0xC0E3`) 反向注入 SPICE 实测增益 · **误差 `1.131% → 0.01028%` (`110×`)** | [`outputs/calibration_report.json`](outputs/calibration_report.json) |
| **红队 & 视觉双 100 分** | 拦截 X7R 滤波 / 欠压运放 / 非法 `U?` 测试点 · **PCB `DRC=0 / 飞线=0 / 视觉 100/100`** | [`outputs/red_team_report.json`](outputs/red_team_report.json) |
| **离线看板 / MCP / 验收** | 7-Tab 零 CDN 看板 · **14 个纯标准库 MCP 工具** · 9 个复制即跑案例 · **92 项 `pytest` 全绿** | [`outputs/dashboard.html`](outputs/dashboard.html) · [`ACCEPTANCE.md`](ACCEPTANCE.md) |

---

## 首屏实测高光：30 秒看懂物理闭环与自愈能力

### 1. 存量 `.eprj3` 工程反向体检与自动重构（`LM358` 顶轨削波 `22.0%` + `X7R` + `U?` → 1 轮自愈 `0 缺陷 / 100 分`）

![存量 .eprj3 反向体检与自动重构前后对比](outputs/audit_before_after.png)

### 2. 三分支帕累托成本-性能博弈（供电轨硬约束过滤 `NE5532` + 真实 `ngspice` 与蒙特卡洛良率评估）

![三分支帕累托前沿对比图](outputs/pareto_frontier.png)

---

## v2.0 全链路多闭环系统架构

```mermaid
flowchart TD
    REQ["自然语言 / 结构化硬件需求"] --> SP["需求解析与反问补全 spec_parser.py"]
    SP --> MEM["长期避坑记忆库预检索 memory_store.py"]
    MEM --> PAR["平行三分支帕累托博弈 pareto_explorer.py & 多拓扑 topologies.py (INA / TIA / 50Hz Notch)"]
    PAR --> SIM["确定性算参 + ngspice-47 仿真自愈 afe_loop.py + 蒙特卡洛 monte_carlo.py"]
    SIM -->|"削波 / 带宽 / 良率不足"| SIM
    SIM -->|"SPICE PASS"| RT["红队规则审查 red_team_critic.py (X7R / 欠压 / TP_* / 精度)"]
    RT -->|"REJECT"| SIM
    RT -->|"100/100 PASS"| EDA["嘉立创 CLI 多拓扑成板 eda_bridge.py (40 料号白名单 + TP_*)"]
    EDA --> PAR2["PCB 寄生反标 parasitic_backannotator.py & ADC 反冲 adc_driver_loop.py"]
    PAR2 --> VA["超越原生 DRC 多模态视觉审板 visual_auditor.py (几何 + Pad/Via 像素 ROI)"]
    VA -->|"丝印压盘 / 去耦过远"| EDA
    VA -->|"Visual 100/100"| CAL["软硬校准 firmware_cal_gen.py & 示波器 CSV FFT 反演 oscilloscope_parser.py + bench_debugger.py"]
    CAL --> ERR["精密噪声 & 全温区温漂误差预算 error_budget_analyzer.py & 双板制造包 sim_to_real_pack.py"]

    OLD["存量/野生多页 .eprj3 工程 (只读 SHA-256 隔离)"] --> AUD["反向解析与三重体检 project_auditor.py & wild_eprj3_bench.py"]
    AUD --> REF["记忆驱动增量重构 audit_refactor.py (CLI / 离线 .esch2 + format validate)"]
    REF -->|"复检收敛 0 缺陷"| MEM
    ERR --> DASH["7-Tab 离线看板 dashboard_gen.py + 24 变异体压测 mutation_benchmark.py (14 MCP 工具)"]
    REF --> DASH
```

---

## v2.0 全阶段核心能力与实测数据（Phase 1 – Phase 9C）

| 阶段 | 核心模块 | 关键工程突破与实测结果 |
| :--- | :--- | :--- |
| **Phase 1 & 6B**<br>v4.0.0 硬件矩阵 & 动态入库 | [`configs/jlc_basic_parts.json`](configs/jlc_basic_parts.json)<br>[`engine/part_onboarder.py`](engine/part_onboarder.py)<br>[`models/opamp_models.lib`](models/opamp_models.lib)<br>[`models/ina_models.lib`](models/ina_models.lib) | 全部通过本地 `lceda-pro 4.1.126` 实测锁定 **40 颗**真实 LCSC 料号与 `pin_map.*.sub_part_name`（含国产平替 `TP5552`/`GS8552`/`COS722`、高速 `OPA2350`、JFET `TL072`、仪放 `INA333`/`AD620`/`INA128`、电流检测 `INA199B1`、负压电荷泵 `TPS60403`、`C0G` vs `X7R`、`ADS1115`/`TP_SMD_5015`）；`part_onboarder.py` 支持任意新料号 4 步校验 + `ngspice-47` 冒烟门禁动态入库。 |
| **Phase 2 & 6B**<br>多拓扑 & SMT 帕累托寻优 | [`engine/spec_parser.py`](engine/spec_parser.py)<br>[`engine/topologies.py`](engine/topologies.py)<br>[`engine/pareto_explorer.py`](engine/pareto_explorer.py) | 支持 **仪放 (`ina_afe`)**、**光电跨阻 (`tia_afe`)**、**50Hz 双 T 陷波 (`notch_50hz` > 20 dB)**；5V 寻优自动剔除欠压 `NE5532`/`TL072`，引入嘉立创扩展库 ¥20 换料费摊销模型（5 片打样 vs 100 片量产），对比国产平替 `TP5552` 与 `MCP6002`/`OPA2376` 前沿。 |
| **Phase 3**<br>软硬校准 / 红队 / 记忆库 | [`engine/firmware_cal_gen.py`](engine/firmware_cal_gen.py)<br>[`engine/debug_guide_gen.py`](engine/debug_guide_gen.py)<br>[`engine/red_team_critic.py`](engine/red_team_critic.py)<br>[`engine/memory_store.py`](engine/memory_store.py) | 自动生成 C99 (`afe_cal_driver.h/.c`) 与 Python 校准驱动（ADS1115 `0xC0E3`），误差 `1.131% → 0.01028%`；`TP_SMD_5015` 强制覆写 `U? → TP_*` 并输出 [`outputs/debug_manual.md`](outputs/debug_manual.md)；红队拦截隐蔽硬伤，长期记忆库 [`memory/lessons_learned.json`](memory/lessons_learned.json) 将二次同类任务从 2 轮试错缩为 1 轮直通。 |
| **Phase 4**<br>存量 `.eprj3` 反向体检重构 | [`engine/project_auditor.py`](engine/project_auditor.py)<br>[`engine/audit_refactor.py`](engine/audit_refactor.py) | 全树 SHA-256 守卫零改动原工程；支持离线无损 `.esch2` + `lceda-pro format validate` 与实时 CLI 双模式增量修板；1 轮将多缺陷样本（`LM358` + `X7R` + 5% R + `U?` TP）清零至 `0 缺陷 / Red-Team 100 / Visual 100 / Yield 100%`。 |
| **Phase 5A & 6A**<br>离线看板 / MCP / 多模型 | [`engine/dashboard_gen.py`](engine/dashboard_gen.py)<br>[`engine/mcp_server.py`](engine/mcp_server.py)<br>[`SKILL.md`](SKILL.md)<br>[`COMPATIBILITY.md`](COMPATIBILITY.md) | 零依赖单文件 7-Tab 交互看板 [`outputs/dashboard.html`](outputs/dashboard.html)；纯标准库 MCP JSON-RPC 2.0 Server 暴露 **14 个**真实硬件工程工具（配 Claude Code / Antigravity / Trae / Cline 接入模板）；防伪造多厂商兼容实测框架与 2.5 分钟录屏脚本。 |
| **Phase 7A & 7B**<br>寄生反标 / 实板反演 / 多拓扑成板 / ADC 反冲 | [`engine/parasitic_backannotator.py`](engine/parasitic_backannotator.py)<br>[`engine/bench_debugger.py`](engine/bench_debugger.py)<br>[`engine/eda_bridge.py`](engine/eda_bridge.py)<br>[`engine/adc_driver_loop.py`](engine/adc_driver_loop.py) | PCB 真实高阻节点寄生提取回注 `ngspice-47`（TIA `+2.94 dB → 0.14 dB HEALED`）；Bench-to-SPICE 9 假设实板探针反演 **100% Top-1 命中**；扩展 `ina_afe`/`tia_afe`/`notch_50hz` 成板布局；ADC 开关电容 Kickback 瞬态闭环将 SAR/ADS1115 建立误差压降至 `< 0.5 LSB`。 |
| **Phase 8A & 8B**<br>24 变异体召回 & 双板制造包 | [`engine/mutation_benchmark.py`](engine/mutation_benchmark.py)<br>[`engine/sim_to_real_pack.py`](engine/sim_to_real_pack.py)<br>[`ACCEPTANCE.md`](ACCEPTANCE.md) | 6 大维度 24 个真实故障变异体检出与拦截双 **`100.0%`**（`~11.2s`）；实机导出 Board A（`LM358+X7R`）与 Board B（`MCP6002+C0G+4×TP_*` + 国产 `TP5552` BOM）14 层 Gerber/BOM/CPL 5 重门禁全过，新增 ZIP 归档只读与 Zip-Slip 防护。 |
| **Phase 9A & 9B**<br>示波器 CSV 反演 & 精密误差预算 | [`engine/oscilloscope_parser.py`](engine/oscilloscope_parser.py)<br>[`engine/error_budget_analyzer.py`](engine/error_budget_analyzer.py)<br>[`engine/topologies.py`](engine/topologies.py) | 兼容 Rigol/Tektronix/Keysight `.csv` 波形 Hann-FFT 失真/削波解析直连 9 假设反演（**MCP #13**）；4 源噪声 RSS vs `ngspice` 仅差 **`0.02%`** + `-20°C~+85°C` 零漂温漂对比（**MCP #14**），扩展 `INA199B1` 电流检测、`TPS60403` 负压泵与 `USBLC6` ESD 规则。 |
| **Phase 9C**<br>野生多页 `.eprj3` & 终局同步 | [`engine/project_auditor.py`](engine/project_auditor.py)<br>[`engine/wild_eprj3_bench.py`](engine/wild_eprj3_bench.py)<br>[`engine/dashboard_gen.py`](engine/dashboard_gen.py) | 跨页 `.esch2` 聚合、欧标 `4k7/4n7/0.1u`、野生电源别名（`+5V/5V0/AVCC/VEE/AGND`）与 MCU/USB/LDO 数字外围安全隔离；W1/W2/W3 压测 **`3/3` 精准判别 + 工业双电源健康板 0 误报**，全栈同步至 7-Tab 看板与 18 行 / 9 案例终局验收总表。 |

---

## 3 组差异化端到端成板回归实测（含真实 Gerber / BOM / CPL）

以下数据由 `python tests/run_regression.py` 在独立隔离工程中跑通（含真实嘉立创 EDA Pro CLI 原理图、PCB、铺地、DRC 与生产文件导出），详见 [`outputs/acceptance_summary.md`](outputs/acceptance_summary.md)：

| 用例 | 目标指标 | 运放自愈与轮次 | 实测增益（误差） | 实测 $f_{-3\text{dB}}$（误差） | THD / 通带 SNR | 100 次蒙特卡洛良率（成本节省） | 原理图 ERC / 网表 | PCB DRC / 飞线 | 结论 |
| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Case A**<br>常规基准 | `5V / 20× / 1kHz` | `MCP6002`（1 轮） | `20.04×` (`+0.21%`) | `998.4 Hz` (`-0.16%`) | `0.123%` / `86.32 dB` | — | `0` / `0` 差异 | `0` / `0` | **PASS** |
| **Case B**<br>物理自愈 | `5V / 50× / 1kHz`<br>大摆幅 `84 mVpp` | `LM358 → MCP6002`（2 轮） | `49.44×` (`-1.12%`) | `997.7 Hz` (`-0.23%`) | `23.96% → 0.129%`<br>SNR `90.66 dB` | —（独立验证 `65%→98%`） | `0` / `0` 差异 | `0` / `0` | **PASS** |
| **Case C**<br>量产优化 | `3.3V / 50× / 5kHz` | `MCP6002`（1 轮） | `49.48×` (`-1.03%`) | `4856.5 Hz` (`-2.87%`) | `0.114%` / `77.35 dB` | **`60.0% → 98.0%`**<br>仅升 4 件，省 `66.86%` | `0` / `0` 差异 | `0` / `0` | **PASS** |

<details>
<summary>点击展开更多实测可视化对比图（SPICE 削波自愈 / 100 次蒙特卡洛 / PCB 多模态视觉审板）</summary>

#### 1. SPICE 物理削波自愈前后波形（`LM358` → `MCP6002`）

| 迭代 1：`LM358` 顶轨削波（FAIL） | 迭代 2：自动切 `MCP6002` 自愈（PASS） |
| :---: | :---: |
| ![LM358 削波波形](outputs/iter01_fail_transient_plot.png) | ![MCP6002 自愈波形](outputs/transient_plot.png) |

#### 2. 100 次蒙特卡洛定向升级良率直方图（良率 `65% → 98%`，无源 BOM 省 `66.86%`）

![蒙特卡洛良率直方图](outputs/mc_yield_hist.png)

#### 3. 超越原生 DRC 的 PCB 多模态视觉审板自愈（`14 缺陷 / 0 分` → `0 缺陷 / 100 分 / DRC=0`）

![PCB 视觉审板修复前后对比图](outputs/afe_mcp6002_5v_g50_fc1k/visual_audit/before_after_comparison.png)

#### 4. 国产平替与嘉立创 SMT 扩展库换料费摊销帕累托前沿（5 片打样 vs 100 片量产）

![国产平替 SMT 换料费帕累托前沿](outputs/pareto_frontier_domestic_smt.png)

#### 5. PCB 高阻节点寄生反标 SPICE 自愈波特图（TIA `+2.94 dB` 峰化 → `0.14 dB` 收敛）

![PCB 寄生反标自愈波特图](outputs/post_layout_parasitic_bode.png)

#### 6. ADC 采样电荷反冲（Kickback）开关电容 RC 驱动瞬态建立对比（`< 0.5 LSB`）

![ADC 电荷反冲 RC 建立对比图](outputs/adc_kickback_settling.png)

#### 7. 24 变异体模拟电路全链路故障注入召回压测（`24/24 = 100.0%`）

![24 变异体故障注入召回汇总图](outputs/mutation_recall_chart.png)

#### 8. 示波器 `.csv` 原始波形 Hann-FFT 频谱与 Bench-to-SPICE 自动反演（MCP #13）

![示波器 CSV 时域削波与 FFT 反演图](outputs/bench_csv_diagnosis_plot.png)

#### 9. 逐级精密噪声拆解（0.02% 误差）& `-20°C ~ +85°C` 全温区失调温漂对比（MCP #14）

![逐级精密噪声与全温区温漂对比图](outputs/precision_error_budget_chart.png)

#### 10. 双板 Sim-to-Real 投板对照（Board A `LM358+X7R` vs Board B `MCP6002+C0G+4×TP_*`）

| Board A（缺陷对照组：LM358 + X7R） | Board B（自愈重构版：MCP6002 + C0G + 4×TP_*） |
| :---: | :---: |
| ![Board A 2D 渲染](outputs/sim_to_real/board_a_before_lm358_x7r/visual/pcb_top_2d.png) | ![Board B 2D 渲染](outputs/sim_to_real/board_b_after_mcp6002_c0g_tp/visual/pcb_top_2d.png) |

</details>

---

## 快速复现与离线看板

### 环境要求
- **操作系统**：Windows 10/11（PowerShell 5.1+）
- **Python 环境**：Python 3.11+（本项目 `.venv`，依赖 `numpy`、`scipy`、`matplotlib`、`pytest`）
- **SPICE 仿真器**：`ngspice`（已验证 `ngspice-47`，需在 `PATH` 中支持 `ngspice -v`）
- **EDA 客户端**：嘉立创 EDA 专业版国内版 `lceda-pro`（已验证 `4.1.126.e878aa07`，模式 `HALF_OFFLINE`）

### 一键复现命令

```powershell
# 1. 运行全量单元测试与 Phase 1-9C 回归门禁（全部 92 项离线确定性校验）
.venv\Scripts\pytest.exe -v

# 2. 运行 24 变异体全链路故障注入召回压测（24/24 = 100.0%）
.venv\Scripts\python.exe -m engine.mutation_benchmark

# 3. 重新生成并打开零依赖 7-Tab 本地可视化看板（双击 outputs\dashboard.html 即可离线查看）
.venv\Scripts\python.exe -m engine.dashboard_gen
Start-Process outputs\dashboard.html

# 4. 运行 Phase 2/6B 帕累托成本-性能与国产平替 SMT 寻优
.venv\Scripts\python.exe -m engine.pareto_explorer

# 5. 运行 Phase 4/9C 存量重构与野生多页/混合信号 .eprj3 批量只读体检（W1/W2/W3）
.venv\Scripts\python.exe -m engine.audit_refactor --mode offline --mc-trials 50
.venv\Scripts\python.exe -m engine.wild_eprj3_bench

# 6. 运行 Phase 7A/7B/9B PCB 寄生反标、实板排错、ADC 反冲与精密噪声/温漂误差预算
.venv\Scripts\python.exe -m engine.parasitic_backannotator
.venv\Scripts\python.exe -m engine.bench_debugger
.venv\Scripts\python.exe -m engine.adc_driver_loop
.venv\Scripts\python.exe -m engine.error_budget_analyzer

# 7. 校验 Phase 8B 双板 Sim-to-Real 投板制造包（Gerber / BOM / CPL 5 重门禁）
.venv\Scripts\python.exe -m engine.sim_to_real_pack --mode verify

# 8. 运行多厂商模型兼容性压测并同步 COMPATIBILITY.md（严禁虚构，仅从真实 JSON 回填）
.venv\Scripts\python.exe tests\run_benchmark_case.py --vendor Google --model "Gemini-Pro-Antigravity" --suite v2_showcase
.venv\Scripts\python.exe tests\run_benchmark_case.py --sync-compatibility-md

# 9. 启动零依赖标准 MCP Server（列出全部 14 个 MCP 工具 Schema）
.venv\Scripts\python.exe -m engine.mcp_server --list-tools
```

---

## 核心文档与交付物导航

- **目标验收总表 & 9 个可运行案例**：[`ACCEPTANCE.md`](ACCEPTANCE.md)
- **标准 Agent 技能卡 & MCP 接入模板**：[`SKILL.md`](SKILL.md) · [`configs/mcp_client_examples.json`](configs/mcp_client_examples.json) · [`engine/mcp_server.py`](engine/mcp_server.py)
- **交互式离线工程看板**：[`outputs/dashboard.html`](outputs/dashboard.html)（含 7 大视图、点击放大图表、零外部网络依赖）
- **野生 `.eprj3` 实战体检报告**：[`outputs/wild_eprj3_audit_summary.md`](outputs/wild_eprj3_audit_summary.md)
- **双板 Sim-to-Real 点测核对表**：[`outputs/sim_to_real_bench_checklist.md`](outputs/sim_to_real_bench_checklist.md)
- **多厂商模型兼容性实测档案**：[`COMPATIBILITY.md`](COMPATIBILITY.md)（含统一标准 Prompt、双套件门禁与真实证据日志索引）
- **2.5 分钟演示视频分镜脚本**：[`docs/DEMO_SCRIPT.md`](docs/DEMO_SCRIPT.md)
- **存量 `.eprj3` 重构前后对比报告**：[`outputs/audit_refactor_summary.md`](outputs/audit_refactor_summary.md)
- **自动生成《上电调试与排错手册》**：[`outputs/debug_manual.md`](outputs/debug_manual.md)
- **v1.0 成板与视觉审板明细附表**：[`outputs/acceptance_summary.md`](outputs/acceptance_summary.md)
- **多厂商 Agent 与 CLI 强制操作规范**：[`AGENTS.md`](AGENTS.md)
