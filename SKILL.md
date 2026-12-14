---
name: afe-pilot
description: End-to-end Analog Front-End (AFE) automated hardware design, ngspice-47 closed-loop self-healing, 3-branch Pareto cost/SNR/yield exploration, JLCEDA Pro CLI schematic/PCB/visual-audit delivery, ADS1115 joint firmware calibration, and read-only SHA-256 isolated legacy `.eprj3` reverse audit & auto-refactor. Trigger on analog circuit design, op-amp/INA/TIA/50Hz notch synthesis, SPICE simulation & clipping self-healing, JLCEDA Pro PCB automation, or legacy `.eprj3` circuit auditing.
---

# AFE-Pilot v2.0 Skill — 多闭环模拟前端自动设计与存量工程重构

本技能定义任何兼容 MCP / Skill 生态的 AI Agent（Claude Code / Antigravity / Trae / Codex / Cline / Qoder）在操作 **AFE-Pilot v2.0** 时的标准触发边界、强制工程闭环顺序与四条不可违背的硬件铁律。

---

## 一、触发场景

当用户提出以下任一需求时启用本技能：
1. **正向模拟前端设计**：单电源同相放大 + 二阶 Sallen-Key 低通、电桥差分仪表放大（`ina_afe`）、光电二极管跨阻放大（`tia_afe`）、50Hz 工频双 T 有源陷波（`notch_50hz`）、高/低边电流检测（`current_sense_afe`、`INA199B1` + `TPS60403` 负压/ESD）。
2. **多方案权衡选型**：要求对比 BOM 成本、通带底噪 / SNR、削波失真与蒙特卡洛量产良率，输出帕累托最优方案。
3. **物理仿真与自愈纠错**：通过 `ngspice-47` 真实 `.op/.ac/.noise/.tran` 暴露轨限幅削波、带宽滚降或峰化自激并自动修正。
4. **嘉立创 EDA 专业版成板与视觉审板**：基于白名单器件自动生成原理图、通过 ERC/网表核对、同步 50mm×40mm PCB 并通过 DRC=0 与像素级视觉审板。
5. **存量 `.eprj3` 反向体检与自动重构**：在不改动原始文件的前提下，诊断并自动修复老工程中的欠压/非轨到轨运放、X7R 滤波电容、5% 关键电阻、非法 `U?` 测试点与缺失校准问题。

---

## 二、强制工程闭环顺序（MCP 优先，CLI 兜底）

优先通过 [`engine/mcp_server.py`](engine/mcp_server.py) 暴露的 14 个 MCP 工具执行（配置模板见 [`configs/mcp_client_examples.json`](configs/mcp_client_examples.json)）；无 MCP 宿主时执行 [`AGENTS.md`](AGENTS.md) 中的等价 Python CLI 命令。

### 路径 A：正向全新设计闭环（7 步严格顺序）
1. **先查长期记忆（`query_engineering_memory`）**：算参前检索 [`memory/lessons_learned.json`](memory/lessons_learned.json)，提前注入历史避坑约束（如 5V 大摆幅直接跳过会削波的 `LM358`）。
2. **解析需求与补全边界（`parse_afe_spec`）**：解析自然语言需求；若供电电压、输入幅值/电流、目标带宽等关键边界缺失，必须先向用户反问确认或显式声明默认假设。
3. **帕累托多方案博弈（`explore_pareto_candidates`）**：依据 `vcc_min_v` 硬约束过滤不合规运放（如 5V/3.3V 自动排除 `NE5532` 与 `TL072`），支持开启 `include_domestic_alt=true` 评估国产平替分支（`TP5552`/`GS8552`）及嘉立创 SMT 扩展库换料费摊销（`batch_qty=5` vs `100`），并行跑通真实 `ngspice-47` + 蒙特卡洛良率评估。
4. **物理仿真自愈与精密误差预算（`simulate_and_heal_afe` + `analyze_precision_error_budget`）**：执行 E24/0805 确定性算参与 `ngspice-47` 仿真自愈（支持 `standard_afe`、`ina_afe`、`tia_afe`、`notch_50hz`、`current_sense_afe`），并可通过逐级噪声拆解（与 `.noise` 交叉核验）与 `-20°C ~ +85°C` 全温区直流温漂预算定位电阻热噪瓶颈与零漂运放选型。
5. **红队规则审计（`run_red_team_audit`）**：拦截原生 ERC/DRC 无法发现的隐蔽硬伤（滤波级 X7R 电容、运放欠压/非轨到轨风险、缺少 1% 精密件、缺少 `TP_*` 测试点或软件校准），要求达到 `100/100 PASS`。
6. **嘉立创 CLI 成板与视觉审板（`build_afe_in_jlceda` + `engine/visual_auditor.py`）**：支持 `standard_afe`、`ina_afe`、`tia_afe`、`notch_50hz` 四种拓扑；先以 `dry_run=true` 校验确定性分区布局、50×40mm PCB 防碰撞、`INA333` `pin_map` 解耦与 `TP_*` 位号，再按需驱动本地 `lceda-pro` 完成成板与 Gerber/BOM/CPL 导出。
7. **ADC 电荷反冲缓冲与软硬联合校准（`design_adc_kickback_filter` + `generate_firmware_calibration`）**：先通过 `ngspice-47` 开关电容瞬态闭环匹配 `R_kick + C_kick`（C0G）将 ADC 采样建立误差压至 `< 0.5 LSB`，再生成 ADS1115 C99/Python 校准驱动（`< 0.05%`）及调试手册。

### 路径 B：存量 `.eprj3` 工程反向体检与自动重构闭环
1. **只读隔离与三重体检重构（`audit_and_refactor_eprj3`）**：自动计算源 `.eprj3` 全树 SHA-256 哈希并克隆至隔离目录，执行 SPICE + 红队 + 视觉 + `lceda-pro format validate` 四重体检与记忆驱动增量修板，直到缺陷清零并二次复核源工程哈希 100% 一致。

### 路径 C：白名单外任意新器件安全动态入库
1. **四重门禁动态入库（`onboard_custom_part`）**：当任务需要黄金白名单（v4.0.0）之外的新运放、仪放或电流检测芯片时，严禁盲猜引脚或直接改写内置库；必须通过 `onboard_custom_part` 走完「静态规格与 `pin_map` 校验 → 离线或实机 CLI 元数据核查 → 物理 `.subckt` 自动合成 → 真实 `ngspice-47` OP/AC/Noise/轨限幅四项冒烟」全绿后，才注册至隔离自定义库。

### 路径 D：版图寄生反标与实板探针排错（Post-Layout & Bench-to-SPICE）
1. **PCB 高阻节点寄生反标自愈（`back_annotate_pcb_parasitics`）**：从 `pcb_layout_meta.json` 提取高阻/滤波走线与焊盘对地寄生电容 `C_par`，真实回注 `ngspice-47` 复核峰化/截止频率漂移，超限时自动重算补偿电容 `C_f` 并二次仿真验证恢复平稳。
2. **实板万用表/示波器探针故障反演（`diagnose_bench_measurements` / `diagnose_oscilloscope_csv`）**：既可输入 `TP_VBIAS`/`TP_S1`/`TP_VOUT` 手测数值，也可直接输入普源/泰克/是德/通用示波器 `.csv` 原始波形自动计算 Hann 窗 FFT THD、削波与高频自激标志，再通过 9 组 `ngspice-47` 物理假设库反演 Top-3 根因、置信度、下一步复测点与贴片返修动作。

---

## 三、四条不可违背的硬件铁律

1. **`INA333_AFE` 端口与物理引脚严格解耦**：`models/ina_models.lib` 中的 `INA333_AFE`（及 `AD620_AFE`、`INA128_AFE`）子电路采用逻辑端口顺序，映射到 PCB/原理图时必须严格读取 [`configs/jlc_basic_parts.json`](configs/jlc_basic_parts.json) 的 `pin_map`，严禁在代码中硬编码物理引脚号。
2. **`NE5532`/`TL072` 供电硬约束与动态子符号读取**：`NE5532`（`C7426`, `vcc_min_v=10.0V`）与 `TL072`（`C6962`, `vcc_min_v=7.0V`）在 3.3V/5V 单电源方案中必须强制过滤；且 `NE5532` 子部件为 `.2`/`.3`、`MCP6002` 与 `OPA2350`（`C55904`）存在 ChA=`.2` / ChB=`.1` 交换，所有双运放必须动态读取 `pin_map.channel_a/b.sub_part_name`。
3. **`TP_SMD_5015` 强制覆写 `TP_*` 位号**：立创贴片测试点 `TP_SMD_5015`（`C2906768`）库默认前缀为 `U?`，布放或修板时必须强制改写为 `TP_GND`、`TP_VBIAS`、`TP_S1`、`TP_VOUT`，严禁原理图或丝印残留 `U?` 或 `U2/U3`。
4. **存量 `.eprj3` 只读 SHA-256 隔离**：禁止对任何原始 `.eprj3` 原地修改；必须克隆至隔离目录操作，并在流程结束时验证源目录全树 SHA-256 哈希 100% 不变；单元测试或试跑时必须通过 `memory_path` 隔离记忆文件，禁止污染仓库 [`memory/lessons_learned.json`](memory/lessons_learned.json)。

---

## 四、v3.0 Agent 编排边界、停机反问与决策账本规范（S0）

1. **模型决策边界 vs 确定性工具边界**：
   - **Agent 模型职责**：解析需求歧义与物理冲突、选择拓扑与帕累托权衡分支、依据仿真/审计报错提出可证伪的修复假设、在边界不足时主动停下反问；**严禁心算编造 E24 阻容值、引脚号或未经工具校验自宣 `PASS`**。
   - **确定性工具职责**：通过冻结的 14 个 MCP 工具执行算参、`ngspice-47` 物理仿真、红队审查、`.eprj3` 隔离重构、FFT 故障反演与校准生成，并对每项模型决策回填客观 `PASS` 或 `REJECTED`。
2. **首条任务消息与强制停机反问规则（`[CLARIFICATION_REQUIRED]`）**：
   - 首步调用 `parse_afe_spec` 后，若缺少关键电气边界（**供电电压 `Vcc`、输入信号满量程幅值/电流、或目标通带带宽 `fc`**）且用户未授权使用默认假设，必须**立即停止后续成板/固件工具调用**，输出 `[CLARIFICATION_REQUIRED]` 结构化反问清单；
   - 若用户指令包含硬物理矛盾（如 `5V` 单电源强指 `NE5532`、或全温区 `<50µV` 精密测量强指 `MCP6002 + X7R` 滤波），必须引用白名单/误差预算实测证据予以驳回（记录 `REJECTED`）并给出合规替代方案。
3. **分步完成标志与结构化决策账本（`decisions.jsonl`）**：
   - 编排运行器 [`engine/agent_runner.py`](engine/agent_runner.py) 与账本模块 [`engine/decision_ledger.py`](engine/decision_ledger.py) 对每步关键决策强制记录 `decision_id`、`step`、`decision_point`、`candidates`、`selected`、`rationale`、`evidence_refs`（引用的落盘 JSON/手册条款）与 `tool_verification`（`PASS / REJECTED / STOPPED_FOR_CLARIFICATION`）；评测模式下默认关闭历史记忆（`--memory off`）以度量模型真实推理能力。

