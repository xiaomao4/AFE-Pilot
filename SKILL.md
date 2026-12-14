---
name: afe-pilot
description: End-to-end Analog Front-End (AFE) automated hardware design, template-free native .eprj3 netlist-to-ngspice-47 verification, Middlebrook capacitive stability & ADC kickback co-optimization, 3-branch Pareto exploration, JLCEDA Pro CLI delivery, and S4 confidence-tagged engineering audit. Trigger on analog circuit design, op-amp/INA/TIA/50Hz notch synthesis, SPICE simulation & clipping/stability self-healing, JLCEDA Pro PCB automation, or legacy `.eprj3` circuit auditing.
---

# AFE-Pilot v3.0.0 Skill — 多闭环模拟前端自动设计与存量工程重构

本技能定义任何兼容 MCP / Skill 生态的 AI Agent（Claude Code / Antigravity / Trae / Codex / Cline / Qoder）在操作 **AFE-Pilot v3.0.0** 时的标准触发边界、强制工程闭环顺序、四条硬件铁律以及 S0/S4 决策账本与诚实置信度规范。

---

## 一、触发场景

当用户提出以下任一需求时启用本技能：
1. **正向模拟前端设计**：单电源同相放大 + 二阶 Sallen-Key 低通、电桥差分仪表放大（`ina_afe`）、光电二极管跨阻放大（`tia_afe`）、50Hz 工频双 T 有源陷波（`notch_50hz`）、高/低边电流检测（`current_sense_afe`、`INA199B1` + `TPS60403` 负压/ESD）。
2. **多方案权衡与稳定性设计**：对比 BOM 成本、通带底噪 / SNR、全温区温漂、容性负载相位裕度（Middlebrook + $R_{iso}$）与 ADC 反冲建立误差。
3. **无模板原生 `.eprj3` 反向体检与自动重构**：在不改动原始文件的前提下，按物理引脚直译 SPICE 暴露连线错误、欠压/非轨到轨运放、X7R 滤波电容与非法 `U?` 测试点，并通过语义网表 Diff 意图守卫验收。
4. **实板探针 / 示波器 `.csv` 故障反演**：读取 Rigol/Tektronix/Keysight 示波器 `.csv` 执行 Hann-FFT 分析并经 9 组 `ngspice-47` 假设定位硬件故障。

---

## 二、强制工程闭环顺序（冻结 14 MCP 工具优先，CLI 兜底）

优先通过 [`engine/mcp_server.py`](engine/mcp_server.py) 暴露的 **14 个冻结 MCP 工具**执行（配置模板见 [`configs/mcp_client_examples.json`](configs/mcp_client_examples.json)，一键体检见 `python -m engine.afe_doctor`）；无 MCP 宿主时执行 [`AGENTS.md`](AGENTS.md) 中的等价 CLI 命令。

### 路径 A：正向全新设计闭环（7 步严格顺序）
1. **先查长期记忆（`query_engineering_memory`）**：算参前检索 [`memory/lessons_learned.json`](memory/lessons_learned.json)，提前避开已知硬件暗雷（如 5V 大摆幅跳过 `LM358`）。
2. **解析需求与 S4 缺参阻断检查（`parse_afe_spec`）**：解析自然语言需求；若 `blocking_for_synthesis=true`（缺少供电轨压、输入信号幅值、目标带宽或传感器源内阻），**必须先向用户输出 `clarification_checklist` 反问确认，严禁盲目算参**。
3. **帕累托多方案博弈（`explore_pareto_candidates`）**：依据 `vcc_min_v` 硬约束过滤欠压器件（5V/3.3V 自动排除 `NE5532` 与 `TL072`），支持国产平替 `TP5552`/`GS8552` 与 SMT 换料费摊销。
4. **物理仿真自愈与精密误差预算（`simulate_and_heal_afe` + `analyze_precision_error_budget`）**：执行 E24/0805 确定性算参与 `ngspice-47` 仿真自愈，并输出 4 源噪声与 `-20°C ~ +85°C` 温漂预算（须如实注明 `0.02%` 仅表征白噪声代码自洽，不含 `1/f` 噪声）。
5. **红队规则审计（`run_red_team_audit`）**：拦截 X7R 滤波电容、欠压/非轨到轨风险、缺少 1% 精密件与非法 `U?` 测试点，要求 `100/100 PASS`。
6. **嘉立创 CLI 成板与视觉审板（`build_afe_in_jlceda` + `engine/visual_auditor.py`）**：先以 `dry_run=true` 校验确定性分区布局、50×40mm PCB 防碰撞、`INA333` `pin_map` 解耦与 `TP_*` 位号，再按需成板导出 Gerber/BOM/CPL。
7. **容性稳定 / ADC 反冲联合寻优与校准（`design_adc_kickback_filter` + `generate_firmware_calibration`）**：同时满足采集相反冲 `< 0.5 LSB` 与保持相 Middlebrook `PM ≥ 45°`，再按需生成 ADS1115 校准驱动（须如实注明 `~0.010%` 为理想量化残差，实物需两点标定）及调试手册。

### 路径 B：存量 `.eprj3` 工程无模板原生闭环重构
- **`audit_and_refactor_eprj3` / `engine/native_closed_loop.py`**：计算源 `.eprj3` 全树 SHA-256 并隔离克隆，执行无模板原生网表直译 SPICE + 红队 + 视觉体检，写回后冷重开做语义网表 Diff 意图守卫（`0` 越界改动）与 `lceda-pro format validate` 复核。

### 路径 C / D：动态器件准入、寄生反标与示波器反演
- 新器件准入走 `onboard_custom_part` 四重门禁；PCB 寄生复核走 `back_annotate_pcb_parasitics`；实板探针/示波器排错走 `diagnose_bench_measurements` / `diagnose_oscilloscope_csv`。

---

## 三、四条不可违背的硬件铁律

1. **`INA333_AFE` 端口与物理引脚严格解耦**：映射到原理图/PCB 时必须动态读取 [`configs/jlc_basic_parts.json`](configs/jlc_basic_parts.json) 的 `pin_map`，严禁硬编码引脚号。
2. **`NE5532`/`TL072` 供电硬约束与动态子符号读取**：`NE5532`（`vcc_min_v=10.0V`）与 `TL072`（`vcc_min_v=7.0V`）在 3.3V/5V 单电源必须排除；双运放必须动态读取 `pin_map.channel_a/b.sub_part_name`。
3. **`TP_SMD_5015` 强制覆写 `TP_*` 位号**：`C2906768` 库默认 `U?`，必须强制改写为 `TP_GND`、`TP_VBIAS`、`TP_S1`、`TP_VOUT`。
4. **只读 SHA-256 隔离与记忆零污染**：严禁原地修改源 `.eprj3`；测试与试跑必须通过 `memory_path` 隔离，禁止写脏 [`memory/lessons_learned.json`](memory/lessons_learned.json)。

---

## 四、v3.0.0 决策账本（S0）与诚实置信度规范（S4）

1. **模型边界 vs 工具边界**：模型负责需求权衡、修复假设与缺参反问，严禁心算编造阻容值或未经工具校验自宣 `PASS`；每步关键决策写入 [`decisions.jsonl`](engine/decision_ledger.py) 并由工具回填 `PASS / REJECTED / STOPPED_FOR_CLARIFICATION`。
2. **S4 证据类型与置信度强制标注（[`engine/confidence_layer.py`](engine/confidence_layer.py)）**：
   - 每条工程结论必须区分 `evidence_type`（`simulation` | `closed_form_calc` | `rule_check` | `datasheet` | `bench_measured`）与 `confidence_tier`（`verified_physics` | `proxy_degraded_confidence` | `heuristic_rule` | `bench_verification_required`）；
   - 国产平替代理模型（`GS8552`、`TP5552`、`COS722`）及非输出级闭环器件强制标为 `proxy_degraded_confidence`；
   - 实板铜箔温升、真实硅片 `1/f` 噪声与空间 EMI、助焊剂漏电与探针寄生振铃一律强制输出 `bench_verification_required` 声明。
