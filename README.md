#嘉立创EDA AI生态热身赛

# AFE-Pilot v3.0.0 — 无模板原生网表 SPICE 物理仿真 × 环路稳定性自愈 × 可审计模拟前端设计 Agent

**拒绝 LLM 瞎猜引脚、顶轨削波、容性振铃与伪精度自证。**  
AFE-Pilot v3.0.0 面向模拟前端（Analog Front-End）硬件子系统，以确定性物理求解器（`ngspice-47`）与 `JLCEDA Pro 4.1.126` 原生网表闭环约束大模型决策，做到每一处改板可验证、每一条指标可溯源、每一项局限诚实披露。

---

## 三大核心工程主张（v3.0.0）

1. **无模板原生 `.eprj3` 网表 ↔ `ngspice-47` 双会话真闭环（S1）**  
   彻底告别“套理想拓扑模板自欺欺人”：直接从 `.eprj3` 原生引脚网络直译 SPICE `.cir`，真实暴露 `IN+/IN-` 反接与反馈断线；写回保存后销毁 Session-1 并冷启独立 Session-2 重开导出网表，经**语义网表 Diff 意图守卫（`0` 越界改动）**与源工程全树 SHA-256 守卫确保 100% 只读安全。
2. **第一性原理稳定性与精密误差闭环（S2）**  
   基于 `ngspice-47` Middlebrook 双注入断环分析与 `50 mV` 小信号阶跃交叉验证，将 `10 nF` 容性负载相位裕度由 **`18.2° → 60.4°`**、阶跃过冲由 **`58.6% → 7.4%`**；升级 $R_{iso}$ 与 SAR/ADS1115 电荷反冲双目标联合寻优（同时满足 `< 0.5 LSB` 与 `PM ≥ 45°`），并配套 4 源噪声与 `-20°C ~ +85°C` 温漂预算。
3. **可审计决策账本、独立物理证据与诚实分级（S0 + S3 + S4）**  
   所有模型决策写入 [`decisions.jsonl`](engine/decision_ledger.py) 并由确定性工具客观盖章（`PASS / REJECTED`）；在 28 样本独立留出集取得 **`Recall 100.0% / Precision 100.0% / FPR 0.0%`**、8 模块 AST 代码级变异测试杀死率 **`89.13%`**，并强制标注 `evidence_type` / `confidence_tier` 与 `bench_verification_required` 待实板复核边界。

---

## 3 分钟一键复现（Golden Demo · 纯离线约 6 秒）

无需联网、无需外部付费 API Key，也不依赖实时打开嘉立创桌面端（EDA 双会话写回步骤使用经 SHA-256 核验的 `JLCEDA Pro 4.1.126` 真实录制快照并醒目标注 **`REPLAY_RECORDED_SESSION`**，全部 SPICE 仿真、Middlebrook 断环、语义 Diff 与决策账本均现场实跑）：

```powershell
# 1. 创建并安装锁定依赖（Python 3.11.9 + ngspice-47）
python -m venv .venv
.venv\Scripts\pip.exe install -r requirements-lock.txt

# 2. 一键运行 3 分钟离线 Golden Demo（实测 ~6 秒生成单文件离线交互报告）
.venv\Scripts\python.exe -m engine.afe_demo golden

# 3. 打开 Golden Demo 报告与极简 3 核心图交付看板
Start-Process outputs\golden_demo_report.html
Start-Process outputs\dashboard.html
```

---

## v3.0.0 核心实测基线（全部由真实工具产出，零伪造）

| 能力维度 | 实测指标（含 S4 证据等级说明） | 核验入口 |
| :--- | :--- | :--- |
| **原生网表双会话闭环 (S1)** | S1-1/S1-2/S1-3 离线双会话 + 真机 `lceda-pro 4.1.126` 冷重开全绿 · 语义 Diff `0` 越界改动 · `THD 22.0% → 0.11%`（行为宏模型） | [`outputs/s1_closed_loop/s1_suite_summary.md`](outputs/s1_closed_loop/s1_suite_summary.md) |
| **容性负载稳定性自愈 (S2)** | `MCP6002 + 10 nF` Middlebrook **`PM 18.2° → 60.4°`** · 50 mV 阶跃过冲 **`58.6% → 7.4%`**（`R_iso = 47 Ω`）· 22 颗模型可信度台账 | [`outputs/s2_stability_report.json`](outputs/s2_stability_report.json) · [`configs/spice_model_provenance.json`](configs/spice_model_provenance.json) |
| **留出集召回与误报率 (S3)** | 独立种子 28 样本（16 故障 + 12 健康）实测 **`Recall 100.0% / Precision 100.0% / FPR 0.0%`**（Wilson 95% CI 完整报告） | [`outputs/s3_holdout_eval_report.json`](outputs/s3_holdout_eval_report.json) |
| **AST 代码变异 & 物理审计 (S3)** | 8 模块 / 12 物理函数内存级 AST 变异 **`82/92 (89.13%)`** 杀死 · 五大核心指标独立手算口径纠偏 · 社区盲测 SHA-256 规则冻结 | [`outputs/s3_mutation_audit_report.json`](outputs/s3_mutation_audit_report.json) · [`outputs/s3_physical_audit.md`](outputs/s3_physical_audit.md) |
| **离线 Golden Demo & 回归 (S5)** | `afe_demo golden` 纯离线 `~6 s` 出单文件报告 · 全仓库 **128 项 `pytest`** 全绿且跑完后工作区 **零脏文件** | [`outputs/golden_demo_report.html`](outputs/golden_demo_report.html) · [`ACCEPTANCE.md`](ACCEPTANCE.md) |
| **冻结生态边界 (14×40)** | 冻结 **14 个**纯标准库 MCP 工具（7 厂商 Schema Linter `0 Error / 0 Warning`）· **40 颗**嘉立创 CLI 实测料号白名单 | [`outputs/mcp_schema_audit_report.json`](outputs/mcp_schema_audit_report.json) · [`configs/jlc_basic_parts.json`](configs/jlc_basic_parts.json) |

---

## 三大杀手级物理对比图（同步收敛至 `outputs/dashboard.html`）

### 1. 存量 / 原生 `.eprj3` 重构前后波形削波消除与三重评分闭环
![存量 .eprj3 重构前后波形与三重评分对比](outputs/audit_before_after.png)

### 2. 帕累托选型约束下的 4 源噪声预算与 `-20°C ~ +85°C` 全温区零漂对比
![4 源精密噪声拆解与全温区直流温漂预算](outputs/precision_error_budget_chart.png)

### 3. 容性负载 Middlebrook 断环相位裕度与 50 mV 瞬态阶跃振铃压降对比
![容性负载 Middlebrook 相位裕度与阶跃响应对比](outputs/s2_stability_r_iso_comparison.png)

---

## v3.0.0 多闭环系统架构

```mermaid
flowchart TD
    REQ["自然语言 / 结构化硬件需求"] --> S4["S4 缺参阻断检查与需求解析 spec_parser.py & confidence_layer.py"]
    S4 -->|"缺失关键边界"| ASK["输出 clarification_checklist 停机反问"]
    S4 -->|"边界完备"| PAR["帕累托成本-噪声-良率博弈 pareto_explorer.py & 多拓扑 topologies.py"]
    PAR --> SIM["无模板原生网表直译 netlist_translator.py + ngspice-47 仿真与 Middlebrook 断环 stability_analyzer.py"]
    SIM -->|"削波 / PM<45° / 反冲超限"| LEDGER["决策账本 decisions.jsonl (REJECTED -> 修复假设)"]
    LEDGER --> SIM
    SIM -->|"SPICE + 稳定性 PASS"| DIFF["写回 + 双会话冷重开 + 语义网表 Diff 守卫 netlist_diff.py & native_closed_loop.py"]
    DIFF --> OUT["单文件 Golden Demo 报告 & 3 图看板 + S4 置信度与待实测清单"]
```

---

## 已知局限与工程边界（Known Limitations & Engineering Boundaries）

本系统坚持工程诚实原则，以下边界与局限已内置于 [`engine/confidence_layer.py`](engine/confidence_layer.py) 及 [`outputs/s3_physical_audit.md`](outputs/s3_physical_audit.md)，答辩与工程落板时须明确知悉：

1. **适用领域边界**：当前聚焦于**模拟前端子系统**（同相/Sallen-Key、仪放 `INA`、跨阻 `TIA`、50 Hz 陷波、高边电流检测、SAR/ADS1115 驱动级），不涵盖多相开关电源环路设计、高速 DDR/USB 信号完整性（SI/PI）或射频匹配网络。
2. **SPICE 行为代理模型局限与置信度降级**：仓库 22 颗有源/保护器件 `.subckt` 均属基于器件手册参数构建的行为宏模型（`datasheet_behavioral_proxy`），**未建模低频 `1/f` 闪烁噪声拐点**与输入级交越失真；其中**国产平替运放（`GS8552`、`TP5552`、`COS722`）及非输出级闭环器件（`INA333`/`AD620`/`INA128`/`INA199B1`）已强制标注为 `proxy_degraded_confidence`**，关键稳定性与失真结论必须经过实板仪器复核。
3. **软件自洽 vs 真实硬件误差下界**：
   - `4 源噪声 RSS vs ngspice .noise 偏差 0.02%` 仅表征解析传递函数与白噪声宏模型之间的**代码数学自洽（`code_to_spice_self_consistency`）**，不代表实物板噪声测量误差；
   - `ADS1115 校准残差 ~0.010%` 仅代表消除 E24 标称取整偏差后的**理想 16-bit 整数量化极限（`ideal_16bit_quantization_residual`）**；在未做单板外部精密基准两点实测标定前，真实硬件系统精度受 `1%` 电阻随机公差（`~±1.4%`）与 TI `ADS1115` (`SBAS444D`) 内部基准误差（最大 `±0.15%`，`±1 LSB` INL）约束。
4. **纯软件不可验证项（强制 `bench_verification_required`）**：PCB 铜箔实板温升与热电偶气流漂移、真实硅片 `1/f` 噪声谱与空间 EMI 底噪、高阻节点助焊剂漏电流及同轴线/探针分布电容瞬态振铃，均**必须以实验室万用表/示波器实板点测闭环为准**（双板打样点测清单见 [`outputs/sim_to_real_bench_checklist.md`](outputs/sim_to_real_bench_checklist.md)）。
5. **待回填的外部实证槽位**：[`COMPATIBILITY.md`](COMPATIBILITY.md) 中其余 4 家商业大模型实测与 [`configs/community_blind_manifest.json`](configs/community_blind_manifest.json) 社区开源工程盲测均严格保留空白待测状态，严禁在未完成真实运行前填充任何推测数据。

---

## 附录：工具生态、校准驱动与完整证据索引

### A. 14 个冻结 MCP 工具与客户端一键体检
- **零依赖 MCP Server**：[`engine/mcp_server.py`](engine/mcp_server.py)（纯 Python 标准库 stdio JSON-RPC 2.0，14 工具名称与 Schema 冻结，7 厂商严审 `0 Error / 0 Warning` 见 [`outputs/mcp_schema_audit_report.json`](outputs/mcp_schema_audit_report.json)）。
- **一键环境自检 & 5 客户端配置生成**（Claude Desktop / Cursor / Cline / Cherry Studio / Antigravity）：
  ```powershell
  .venv\Scripts\python.exe -m engine.afe_doctor --generate-configs workspace/mcp_configs
  ```
- **标准配置示例与技能规范**：[`configs/mcp_client_examples.json`](configs/mcp_client_examples.json) · [`SKILL.md`](SKILL.md) · [`AGENTS.md`](AGENTS.md)

### B. 软硬联合校准、双板制造包与历史专项证据
- **ADS1115 软硬联合校准固件与上电手册**：[`outputs/firmware/afe_cal_driver.h`](outputs/firmware/afe_cal_driver.h) · [`outputs/calibration_report.json`](outputs/calibration_report.json) · [`outputs/debug_manual.md`](outputs/debug_manual.md)
- **验收手册、兼容档案与录屏脚本**：[`ACCEPTANCE.md`](ACCEPTANCE.md) · [`COMPATIBILITY.md`](COMPATIBILITY.md) · [`docs/DEMO_SCRIPT.md`](docs/DEMO_SCRIPT.md) · [`requirements-lock.txt`](requirements-lock.txt)
- **辅助专项图表与报告**：
  - 国产平替 SMT 换料费帕累托：[`outputs/pareto_frontier_domestic_smt.png`](outputs/pareto_frontier_domestic_smt.png)（基线图 [`outputs/pareto_frontier.png`](outputs/pareto_frontier.png)）
  - PCB 寄生反标与 TIA 自愈：[`outputs/post_layout_parasitic_bode.png`](outputs/post_layout_parasitic_bode.png)
  - ADC 反冲建立与示波器 `.csv` FFT 反演：[`outputs/adc_kickback_settling.png`](outputs/adc_kickback_settling.png) · [`outputs/bench_csv_diagnosis_plot.png`](outputs/bench_csv_diagnosis_plot.png)
  - 24 变异体全链路召回（`24/24`）与野生多页 `.eprj3` 体检：[`outputs/mutation_recall_chart.png`](outputs/mutation_recall_chart.png) · [`outputs/wild_eprj3_audit_summary.md`](outputs/wild_eprj3_audit_summary.md)
  - 社区盲测 SHA-256 预注册清单与独立物理审计：[`configs/community_blind_manifest.json`](configs/community_blind_manifest.json) · [`outputs/s3_physical_audit.md`](outputs/s3_physical_audit.md)
