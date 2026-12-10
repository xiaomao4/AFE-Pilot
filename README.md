#嘉立创EDA AI生态热身赛

# AFE-Pilot v2.0 — SPICE 物理仿真 × 多模态视觉审板 × 存量工程重构多闭环模拟前端自动设计 Agent

**杜绝 LLM 瞎猜引脚、顶轨炸板、误用 X7R 电容与“DRC 通过却调不通”的工程幻觉。**  
AFE-Pilot v2.0 面向模拟前端（AFE）全生命周期，打通「模糊需求解析 → 三分支帕累托成本-性能博弈 → `ngspice-47` 物理自愈与蒙特卡洛良率寻优 → 嘉立创 EDA 专业版 CLI 原理图/PCB/Gerber 成板 → 超越原生 DRC 的多模态视觉审板 → ADS1115 软硬联合校准 & 上电手册 → **存量 `.eprj3` 工程只读隔离反向体检与自动重构**」全自动闭环。

| 核心门禁指标 | 实测战绩（均由真实 `ngspice-47` / `lceda-pro 4.1.126` 产出） | 证据入口 |
| :--- | :--- | :--- |
| **存量 `.eprj3` 自动重构** | 源工程 SHA-256 100% 不变 · 1 轮收敛 · **缺陷 `14 → 0`** · `format validate = ok` | [`outputs/audit_refactor_summary.md`](outputs/audit_refactor_summary.md) |
| **SPICE 物理自愈** | `LM358` 3.50V 顶轨削波自动切轨到轨 `MCP6002` · **THD `22.04% → 0.108%`** | [`outputs/audit_refactor_report.json`](outputs/audit_refactor_report.json) |
| **三分支帕累托寻优** | 5V 自动排除欠压 `NE5532` · `MCP6002` **¥2.14 / SNR 87.69 dB / 良率 96.0%** | [`outputs/pareto_summary.md`](outputs/pareto_summary.md) |
| **软硬联合误差清零** | ADS1115 (`0xC0E3`) 反向注入 SPICE 实测增益 · **误差 `1.131% → 0.01028%` (`110×`)** | [`outputs/calibration_report.json`](outputs/calibration_report.json) |
| **红队 & 视觉双 100 分** | 拦截 X7R 滤波 / 欠压运放 / 非法 `U?` 测试点 · **PCB `DRC=0 / 飞线=0 / 视觉 100/100`** | [`outputs/red_team_report.json`](outputs/red_team_report.json) |
| **全栈交互看板 & 回归** | 零依赖单文件离线看板双击即开 · **46 项 `pytest` 全绿零回归** | [`outputs/dashboard.html`](outputs/dashboard.html) |
| **标准化 MCP & 验收台账** | 纯标准库 stdio MCP Server（8 真实工程工具）· 含 4 个复制即跑案例 | [`ACCEPTANCE.md`](ACCEPTANCE.md) · [`SKILL.md`](SKILL.md) |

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
    RT -->|"100/100 PASS"| EDA["嘉立创 CLI 原理图/PCB/铺铜/DRC=0 eda_bridge.py (12 料号白名单 + TP_*)"]
    EDA --> VA["超越原生 DRC 多模态视觉审板 visual_auditor.py (几何 + Pad/Via 像素 ROI)"]
    VA -->|"丝印压盘 / 去耦过远"| EDA
    VA -->|"Visual 100/100"| CAL["软硬联合校准 firmware_cal_gen.py (C/Py + ADS1115) & 调试手册 debug_guide_gen.py"]

    OLD["存量 .eprj3 工程 (只读 SHA-256 隔离)"] --> AUD["反向解析与三重体检 project_auditor.py"]
    AUD --> REF["记忆驱动增量重构 audit_refactor.py (CLI / 离线 .esch2 + format validate)"]
    REF -->|"复检收敛 0 缺陷"| MEM
    CAL --> DASH["离线单文件工程看板 dashboard_gen.py -> outputs/dashboard.html"]
    REF --> DASH
```

---

## v2.0 五大阶段核心能力与实测数据

| 阶段 | 核心模块 | 关键工程突破与实测结果 |
| :--- | :--- | :--- |
| **Phase 1**<br>分层白名单 & SPICE 模型 | [`configs/jlc_basic_parts.json`](configs/jlc_basic_parts.json)<br>[`models/opamp_models.lib`](models/opamp_models.lib)<br>[`models/ina_models.lib`](models/ina_models.lib)<br>[`models/afe_aux_models.lib`](models/afe_aux_models.lib) | 全部通过本地 `lceda-pro 4.1.126` 实测锁定真实 LCSC 料号与 `pin_map.*.sub_part_name`（含 `LM358`/`MCP6002`/`OPA2333`/`OPA2376`/`NE5532`/`INA333`、`C0G` vs `X7R`、`REF3025`/`TL431`/`BAT54S`/`ADS1115`/`TP_SMD_5015`）；所有运放/仪放均配含电源轨限幅、压摆率与噪声的物理 `.subckt` 模型。 |
| **Phase 2**<br>多拓扑引擎 & 帕累托寻优 | [`engine/spec_parser.py`](engine/spec_parser.py)<br>[`engine/topologies.py`](engine/topologies.py)<br>[`engine/pareto_explorer.py`](engine/pareto_explorer.py) | 新增 **仪表放大器 (`ina_afe`)**、**光电跨阻 (`tia_afe` 含相位补偿峰化校验)**、**50Hz 双 T 有源陷波 (`notch_50hz` 实测衰减 `> 20 dB`)**；5V 寻优自动过滤 `vcc_min=10V` 的 `NE5532`，淘汰削波 `LM358`（`¥0.69` / 良率 `58%`），推荐 `MCP6002`（`¥2.14` / `87.69 dB` / `96%`）并提供精密点 `OPA2376`（`¥13.89` / `94.98 dB` / `100%`）。 |
| **Phase 3**<br>软硬校准 / 红队 / 记忆库 | [`engine/firmware_cal_gen.py`](engine/firmware_cal_gen.py)<br>[`engine/debug_guide_gen.py`](engine/debug_guide_gen.py)<br>[`engine/red_team_critic.py`](engine/red_team_critic.py)<br>[`engine/memory_store.py`](engine/memory_store.py) | 自动生成 C99 (`afe_cal_driver.h/.c`) 与 Python 校准驱动（ADS1115 `0xC0E3`），误差 `1.131% → 0.01028%`；`TP_SMD_5015` 强制覆写 `U? → TP_*` 并输出 [`outputs/debug_manual.md`](outputs/debug_manual.md)；红队拦截隐蔽硬伤，长期记忆库 [`memory/lessons_learned.json`](memory/lessons_learned.json) 将二次同类任务从 2 轮试错缩为 1 轮直通。 |
| **Phase 4**<br>存量 `.eprj3` 反向体检重构 | [`engine/project_auditor.py`](engine/project_auditor.py)<br>[`engine/audit_refactor.py`](engine/audit_refactor.py) | 全树 SHA-256 守卫零改动原工程；支持离线无损 `.esch2` + `lceda-pro format validate` 与实时 CLI `sch_SourcePrimitiveComponent` 双模式增量修板；1 轮将多缺陷样本（`LM358` + `X7R` + 5% R + `U?` TP）清零至 `0 缺陷 / Red-Team 100 / Visual 100 / Yield 100%`。 |
| **Phase 5A**<br>离线看板 & 多模型兼容 | [`engine/dashboard_gen.py`](engine/dashboard_gen.py)<br>[`tests/run_benchmark_case.py`](tests/run_benchmark_case.py)<br>[`COMPATIBILITY.md`](COMPATIBILITY.md)<br>[`docs/DEMO_SCRIPT.md`](docs/DEMO_SCRIPT.md) | 零依赖单文件交互看板 [`outputs/dashboard.html`](outputs/dashboard.html)；多厂商兼容压测支持 `v1_case_a` 与 `v2_showcase` 双套件及防伪造 `--sync-compatibility-md` 自动回填；配备 2 分 30 秒完整录屏分镜脚本。 |
| **Phase 6A**<br>零依赖 MCP & 官方交付 | [`engine/mcp_server.py`](engine/mcp_server.py)<br>[`configs/mcp_client_examples.json`](configs/mcp_client_examples.json)<br>[`SKILL.md`](SKILL.md)<br>[`ACCEPTANCE.md`](ACCEPTANCE.md) | 纯 Python 标准库实现 MCP JSON-RPC 2.0 over stdio，暴露 8 个真实硬件工程工具（零第三方 `mcp` 依赖）；配备 Claude Code / Antigravity / Trae / Cline 即插即用模板、标准 `SKILL.md` / `AGENTS.md` 与含 4 个可运行案例的根目录验收总表。 |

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
# 1. 运行全量单元测试与 Phase 1-5A 回归门禁（全部离线确定性校验）
.venv\Scripts\pytest.exe -v

# 2. 重新生成并打开零依赖本地可视化看板（双击 outputs\dashboard.html 即可离线查看）
.venv\Scripts\python.exe -m engine.dashboard_gen
Start-Process outputs\dashboard.html

# 3. 运行 Phase 2 三分支帕累托成本-性能寻优
.venv\Scripts\python.exe -m engine.pareto_explorer

# 4. 运行 Phase 4 存量多缺陷 .eprj3 只读隔离体检与自动增量重构
.venv\Scripts\python.exe -m engine.audit_refactor --mode offline --mc-trials 50

# 5. 运行 Phase 3 软硬联合校准驱动与红队审查
.venv\Scripts\python.exe -m engine.firmware_cal_gen
.venv\Scripts\python.exe -m engine.red_team_critic

# 6. 运行多厂商模型兼容性压测并同步 COMPATIBILITY.md（严禁虚构，仅从真实 JSON 回填）
.venv\Scripts\python.exe tests\run_benchmark_case.py --vendor Google --model "Gemini-Pro-Antigravity" --suite v2_showcase
.venv\Scripts\python.exe tests\run_benchmark_case.py --sync-compatibility-md

# 7. 启动零依赖标准 MCP Server（或查看全部 8 个 MCP 工具 Schema）
.venv\Scripts\python.exe -m engine.mcp_server --list-tools
```

---

## 核心文档与交付物导航

- **目标验收总表 & 4 个可运行案例**：[`ACCEPTANCE.md`](ACCEPTANCE.md)
- **标准 Agent 技能卡 & MCP 接入模板**：[`SKILL.md`](SKILL.md) · [`configs/mcp_client_examples.json`](configs/mcp_client_examples.json) · [`engine/mcp_server.py`](engine/mcp_server.py)
- **交互式离线工程看板**：[`outputs/dashboard.html`](outputs/dashboard.html)（含 5 大视图、点击放大图表、零外部网络依赖）
- **多厂商模型兼容性实测档案**：[`COMPATIBILITY.md`](COMPATIBILITY.md)（含统一标准 Prompt、双套件门禁与真实证据日志索引）
- **2.5 分钟演示视频分镜脚本**：[`docs/DEMO_SCRIPT.md`](docs/DEMO_SCRIPT.md)
- **存量 `.eprj3` 重构前后对比报告**：[`outputs/audit_refactor_summary.md`](outputs/audit_refactor_summary.md)
- **自动生成《上电调试与排错手册》**：[`outputs/debug_manual.md`](outputs/debug_manual.md)
- **v1.0 成板与视觉审板明细附表**：[`outputs/acceptance_summary.md`](outputs/acceptance_summary.md)
- **多厂商 Agent 与 CLI 强制操作规范**：[`AGENTS.md`](AGENTS.md)
