#嘉立创EDA AI生态热身赛

# SPICE 仿真 + 多模态视觉双闭环多级模拟前端（AFE）自动设计 Agent（v1.0）

本项目面向模拟电路与 PCB 自动化设计痛点，构建了一套以 **确定性电路算参 + `ngspice` 物理仿真自愈 + 蒙特卡洛量产寻优 + 嘉立创 EDA 专业版 CLI 原理图/PCB 全自动成板 + 超越原生 DRC 的多模态视觉审板自愈** 为核心的双闭环硬件设计 Agent。

系统打通了从自然语言/结构化指标输入到 **可打样生产文件（Gerber / BOM / CPL）与高质量视觉验收** 的全自动链路，杜绝 LLM 凭记忆瞎猜器件 UUID、引脚号、阻容值或忽视工程可制造性（DFM）的幻觉问题。

---

## 核心特性

1. **确定性算参 + 物理级 SPICE 自愈闭环（`engine/calc_afe.py`, `netlist_gen.py`, `afe_loop.py`）**：
   - 支持「单电源虚拟地偏置 + 同相放大级 + 二阶 Sallen-Key 巴特沃斯低通滤波级」自动 E24/0805 匹配；
   - 运放 SPICE 宏模型内建真实电源轨限幅、双极点带宽与输入等效噪声，可暴露 `LM358` 非轨到轨削波失真，并自动诊断切换轨到轨 `MCP6002` 或重算偏置/增益。
2. **工业量产级 `.noise` 噪声分析 + 100 次蒙特卡洛成本-良率寻优（`engine/monte_carlo.py`）**：
   - 自动计算通带/全频段积分输出噪声（RMS）与信噪比（SNR）；
   - 100 次并发 `ngspice` 容差仿真 + 经验敏感度 $R^2$ 排序，仅定向升级关键 4 颗滤波/反馈件为 1% 精密件，将量产联合良率由 `60%–65%` 提升至 **`98.0%`**，同时较全板盲升 1% **节省 66.86% 无源 BOM 成本**。
3. **立创白名单锁定 + 嘉立创 EDA 专业版 CLI 全自动原理图/PCB 成板（`engine/jlc_cli.py`, `eda_bridge.py`）**：
   - 全部器件（`MCP6002`/`LM358`、`0805` 阻容、`2.54mm` 排针）经 CLI 实测锁定真实 UUID、封装及精确 8 引脚映射；
   - 自动 5 区信号流原理图绘制、正交连线、**ERC=0 + SPICE-vs-JLCEDA 逐节点网表比对（0 差异）**；
   - 自动同步 `50mm × 40mm` 双层 PCB、结构化预布局、双层自动布线 + 底层实心 `GND` 铺铜、**DRC=0 & 飞线=0**，一键导出 `Gerber` / `BOM` / `CPL` 与 2D 高清渲染图。
4. **超越原生 DRC 的多模态视觉审板与自愈闭环（`engine/visual_auditor.py`）**：
   - 融合亚毫米几何判据与 **基于真实 pad/via ROI 掩码的 2D 渲染图像素级核验**（排除阻焊走线误报），精准检出原生 DRC 放行的 3 类工程缺陷：丝印压焊盘/过孔/互叠/超框、100nF 去耦电容距运放电源引脚 `> 5mm`、排针歪斜与缺极性丝印；
   - 隔离副本上自动调用 CLI 微调元件与丝印并重布线铺地，强制复核 `DRC=0`、飞线 `=0`、像素误报 `0` 与 `format validate` 通过。

---

## 系统双闭环架构

```mermaid
flowchart TD
    U["用户指标输入 (Vcc / Gain / fc / Vin_pp / 量产模式)"] --> C["确定性算参器 calc_afe.py (E24 & 0805 匹配)"]
    C --> N["SPICE 网表生成 netlist_gen.py (.op / .ac / .noise / .tran)"]
    N --> S["ngspice 批处理仿真与门禁校验 run_sim.py + verify_sim.py"]
    S -->|"削波 / 带宽 / 偏置不达标"| H1["闭环一: SPICE 物理自愈 afe_loop.py (切 MCP6002 / 调偏置与预畸变)"]
    H1 --> C
    S -->|"SPICE PASS"| MC["工业量产优化 monte_carlo.py (100x MC + R² 敏感度定向升 1%)"]
    MC --> SCH["嘉立创 CLI 原理图生成 eda_bridge.py (白名单器件 + 5区正交连线)"]
    SCH --> ERC{"ERC=0 & 网表逐节点 0 差异?"}
    ERC -->|"否"| SCH
    ERC -->|"是"| PCB["PCB 同步 + 结构化布局 + 自动布线 + 底层 GND 铺铜"]
    PCB --> DRC{"DRC=0 & 未布飞线=0?"}
    DRC -->|"否: 补地孔 / 微扩重布"| PCB
    DRC -->|"是"| VA["闭环二: 多模态视觉审板 visual_auditor.py (几何 + pad/via 像素 ROI)"]
    VA -->|"去耦过远 / 丝印压盘 / 排针歪斜或无极性标"| FIX["CLI 自动微调器件与丝印 + 重布线铺地 + DRC 复核"]
    FIX --> VA
    VA -->|"Visual PASS (100/100) & DRC=0"| OUT["交付: Gerber / BOM / CPL / 渲染对比图 / 验收报告"]
```

---

## 3 组差异化端到端回归验收汇总

以下数据均由 `python tests/run_regression.py` 独立隔离跑通生成，详细报告见 [`outputs/acceptance_summary.md`](outputs/acceptance_summary.md) 与 [`outputs/regression/regression_summary.json`](outputs/regression/regression_summary.json)：

| 用例 | 目标指标 | 运放自愈与轮次 | 实测增益（误差） | 实测 $f_{-3\text{dB}}$（误差） | THD / 通带 SNR | 100 次蒙特卡洛良率（成本节省） | 原理图 ERC / 网表 | PCB DRC / 飞线 | 结论 |
| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Case A**<br>常规基准 | `5V / 20× / 1kHz` | `MCP6002`（1 轮） | `20.04×` (`+0.21%`) | `998.4 Hz` (`-0.16%`) | `0.123%` / `86.32 dB` | — | `0` / `0` 差异 | `0` / `0` | **PASS** |
| **Case B**<br>物理自愈 | `5V / 50× / 1kHz`<br>大摆幅 `84 mVpp` | `LM358 → MCP6002`（2 轮） | `49.44×` (`-1.12%`) | `997.7 Hz` (`-0.23%`) | `23.96% → 0.129%`<br>SNR `90.66 dB` | —（独立验证 `65%→98%`） | `0` / `0` 差异 | `0` / `0` | **PASS** |
| **Case C**<br>量产优化 | `3.3V / 50× / 5kHz` | `MCP6002`（1 轮） | `49.48×` (`-1.03%`) | `4856.5 Hz` (`-2.87%`) | `0.114%` / `77.35 dB` | **`60.0% → 98.0%`**<br>仅升 4 件，省 `66.86%` | `0` / `0` 差异 | `0` / `0` | **PASS** |

---

## 关键闭环可视化对比

### 1. 物理削波自愈前后时域波形（`LM358` 削波 `THD 23.96%` → `MCP6002` 无失真 `THD 0.129%`）

| 迭代 1：`LM358` 正半周顶轨削波（FAIL） | 迭代 2：自动切换 `MCP6002` 自愈通过（PASS） |
| :---: | :---: |
| ![LM358 削波波形](outputs/iter01_fail_transient_plot.png) | ![MCP6002 自愈波形](outputs/transient_plot.png) |

### 2. 100 次蒙特卡洛容差良率与成本定向寻优（良率 `65% → 98%`，无源 BOM 省 `66.86%`）

![蒙特卡洛良率直方图](outputs/mc_yield_hist.png)

### 3. 超越原生 DRC 的多模态视觉审板自愈前后对比（`DRC=0` 下从 `14 缺陷 / 0分` 自愈至 `0 缺陷 / 100分 / 0px 像素误报`）

![视觉审板修复前后对比图](outputs/afe_mcp6002_5v_g50_fc1k/visual_audit/before_after_comparison.png)

---

## 环境配置与一键复现

### 环境要求
- **操作系统**：Windows 10/11（PowerShell 5.1+）
- **Python 环境**：Python 3.11+（本项目使用 `.venv`，依赖 `numpy`、`scipy`、`matplotlib`、`pytest`）
- **SPICE 仿真器**：`ngspice`（已验证 `ngspice-47`，需在系统 `PATH` 中可执行 `ngspice -v`）
- **EDA 客户端**：嘉立创 EDA 专业版国内版 `lceda-pro`（已验证 `4.1.126.e878aa07`，模式 `HALF_OFFLINE`，可通过 `lceda-pro doctor | Out-String` 确认桥接就绪）

### 一键复现命令

```powershell
# 1. 运行全量单元测试（17 项离线回归，约 8~12 秒）
.venv\Scripts\pytest.exe -v

# 2. 运行 SPICE 物理自愈 + 100 次蒙特卡洛量产寻优演示
.venv\Scripts\python.exe -m engine.afe_loop --demo-self-heal --production-opt

# 3. 运行 3 组差异化端到端全链路回归（算参 + SPICE + 嘉立创原理图/PCB/Gerber/BOM/CPL）
.venv\Scripts\python.exe tests\run_regression.py

# 4. 运行超越原生 DRC 的视觉审板缺陷注入与 CLI 自愈演示
.venv\Scripts\python.exe -m engine.visual_auditor --demo-self-heal

# 5. 运行多厂商模型兼容性标准化单任务基准压测（固定 Case A）
.venv\Scripts\python.exe tests\run_benchmark_case.py --vendor Google --model "Gemini-Pro-Antigravity"
```

---

## 目录结构与相关文档

- `configs/jlc_basic_parts.json`：E24 阻容库、运放规格、参考单价与 CLI 实测锁定白名单
- `models/opamp_models.lib`：含轨限幅、带宽极点与输入电压噪声的 `LM358_AFE` / `MCP6002_AFE` 宏模型
- `engine/`：`calc_afe.py`、`netlist_gen.py`、`run_sim.py`、`verify_sim.py`、`afe_loop.py`、`monte_carlo.py`、`jlc_cli.py`、`eda_bridge.py`、`visual_auditor.py`
- `tests/`：单元测试 + `test_cases.json` + `run_regression.py` + `run_benchmark_case.py`
- [`outputs/acceptance_summary.md`](outputs/acceptance_summary.md)：总验收汇总表
- [`COMPATIBILITY.md`](COMPATIBILITY.md)：5 家大模型厂商兼容性评测记录表与复现指南
- [`AGENTS.md`](AGENTS.md)：嘉立创 EDA CLI 与 `ngspice` 工程操作强制规范
