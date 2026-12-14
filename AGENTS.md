# AFE-Pilot v3.0.0 多厂商 Agent 仓库操作强制规范（AGENTS.md）

本文件适用于所有接入本仓库的 AI Agent 宿主与框架（**Claude Code / Codex / Trae / Qoder / Antigravity / Cline / Roo Code**），规范 **MCP 工具调用、嘉立创 EDA 专业版（JLCEDA Pro）CLI 控制与 `ngspice` 物理仿真闭环** 的强制边界。

---

## 0. 多厂商 Agent 统一接入策略（MCP 优先，CLI 兜底）

### 0.1 MCP Server 优先策略
- 本项目内置**零第三方依赖**的标准 MCP Server（纯 Python 标准库 JSON-RPC 2.0 over stdio）：[`engine/mcp_server.py`](engine/mcp_server.py)。
- 客户端即插即用配置模板见 [`configs/mcp_client_examples.json`](configs/mcp_client_examples.json)，标准技能工作流见 [`SKILL.md`](SKILL.md)。
- **优先原则**：凡是宿主支持 MCP 协议，优先调用以下 14 个结构化工具，禁止绕过工具手写拍脑袋阻容值或编造器件 UUID：
  1. `query_engineering_memory` — 检索 [`memory/lessons_learned.json`](memory/lessons_learned.json) 历史避坑经验
  2. `parse_afe_spec` — 解析自然语言需求与缺失边界反问清单
  3. `explore_pareto_candidates` — 多分支帕累托成本/SNR/良率博弈（支持国产平替 `include_domestic_alt` 与嘉立创 SMT 换料费摊销 `batch_qty`）
  4. `simulate_and_heal_afe` — 确定性算参 + `ngspice-47` 仿真自愈（支持 `standard_afe` / `ina_afe` / `tia_afe` / `notch_50hz`）
  5. `run_red_team_audit` — 红队规则审计（拦截 X7R 滤波、欠压运放、非法 `U?` 测试点等）
  6. `audit_and_refactor_eprj3` — 存量 `.eprj3` 只读 SHA-256 隔离体检与自动重构
  7. `generate_firmware_calibration` — 生成 ADS1115 C99/Python 校准驱动与上电调试手册
  8. `build_afe_in_jlceda` — 嘉立创 EDA Pro 多拓扑（`standard_afe`/`ina_afe`/`tia_afe`/`notch_50hz`）布局/成板（默认 `dry_run=true` 安全离线校验）
  9. `onboard_custom_part` — 白名单外新器件 4 重门禁动态入库（静态校验 + 元数据验证 + 物理 `.subckt` 合成 + 真实 `ngspice-47` 冒烟）
  10. `back_annotate_pcb_parasitics` — PCB 高阻节点寄生电容提取 + `ngspice-47` 版图后复核与 TIA 自动补偿
  11. `diagnose_bench_measurements` — Bench-to-SPICE 实板探针（`TP_VBIAS`/`TP_S1`/`TP_VOUT`）9 假设真实 `ngspice-47` 故障反演
  12. `design_adc_kickback_filter` — ADC 采样电荷反冲（Kickback）E24/C0G RC 缓冲算参与 `ngspice-47` `< 0.5 LSB` 瞬态建立闭环
  13. `diagnose_oscilloscope_csv` — 示波器原始 `.csv` 波形（Rigol/Tektronix/Keysight/通用）直连解析、Hann 窗 FFT THD / 削波 / 高频自激判定与 Bench-to-SPICE 故障反演
  14. `analyze_precision_error_budget` — 逐级 4 源噪声预算（`ngspice-47 .noise` 交叉核验）与 `-20°C ~ +85°C` 全温区直流失调/温漂预算对比

### 0.2 无 MCP 宿主时的等价 CLI 兜底命令
```powershell
# 3 分钟纯离线 Golden Demo 与环境一键体检（v3.0.0）
.venv\Scripts\python.exe -m engine.afe_demo golden
.venv\Scripts\python.exe -m engine.afe_doctor

# S2 容性稳定性 / S3 留出集 / AST 代码变异 / 物理审计 / 社区盲测指纹冻结
.venv\Scripts\python.exe -m engine.stability_analyzer
.venv\Scripts\python.exe -m engine.holdout_eval_suite
.venv\Scripts\python.exe -m engine.physics_mutation_audit
.venv\Scripts\python.exe -m engine.physical_audit_report
.venv\Scripts\python.exe -m engine.community_blind_bench --freeze

# 查看全部 14 个冻结 MCP 工具定义
.venv\Scripts\python.exe -m engine.mcp_server --list-tools

# 帕累托寻优（含国产平替与 SMT 换料费） / SPICE 自愈 / 软硬校准 / 红队审计 / 存量 .eprj3 重构 / 离线看板 / 动态入库 / 版图寄生反标 / 实板故障反演 / ADC 反冲缓冲
.venv\Scripts\python.exe -m engine.pareto_explorer --include-domestic-alt --batch-qty 5
.venv\Scripts\python.exe -m engine.afe_loop --demo-self-heal --production-opt
.venv\Scripts\python.exe -m engine.firmware_cal_gen
.venv\Scripts\python.exe -m engine.red_team_critic
.venv\Scripts\python.exe -m engine.audit_refactor --mode offline --mc-trials 50
.venv\Scripts\python.exe -m engine.dashboard_gen
.venv\Scripts\python.exe -m engine.part_onboarder --help
.venv\Scripts\python.exe -m engine.parasitic_backannotator --topology both
.venv\Scripts\python.exe -m engine.bench_debugger
.venv\Scripts\python.exe -m engine.bench_debugger --demo-csv
.venv\Scripts\python.exe -m engine.error_budget_analyzer
.venv\Scripts\python.exe -m engine.adc_driver_loop --preset both
```

### 0.3 四条硬件铁律（所有 Agent 强制遵守）
1. **`INA333_AFE` 引脚解耦**：SPICE 逻辑端口与 JLC 物理引脚必须经 [`configs/jlc_basic_parts.json`](configs/jlc_basic_parts.json) `pin_map` 映射，禁止硬编码引脚号。
2. **供电硬约束与动态子符号**：`NE5532`（`C7426`, `vcc_min_v=10.0V`）与 `TL072`（`C6962`, `vcc_min_v=7.0V`）在 5V/3.3V 单电源强制排除；`NE5532` 子符号为 `.2`/`.3`、`MCP6002`/`OPA2350` 存在 ChA=`.2`/ChB=`.1` 交换，所有双运放必须动态读取 `pin_map.channel_a/b.sub_part_name`。
3. **`TP_SMD_5015` 强制 `TP_*` 位号**：`C2906768` 库默认 `U?`，布放/重构必须强制改写为 `TP_GND`、`TP_VBIAS`、`TP_S1`、`TP_VOUT`。
4. **只读隔离与测试记忆保护**：原始 `.eprj3` 严禁原地修改（全树 SHA-256 守卫）；单元测试与外部试跑必须通过 `memory_path` 隔离，禁止污染仓库 [`memory/lessons_learned.json`](memory/lessons_learned.json)。

---

## 1. 嘉立创 EDA 专业版 CLI 基线与已验证语法

### 1.1 客户端版本与环境基线
- **产品与发行版**：嘉立创 EDA 专业版国内版 `lceda-pro`（国际版为 `easyeda-pro`，禁止混用；通过系统 `PATH` 或 `engine/jlc_cli.py` 自动定位）。
- **已验证客户端基线**：`JLCEDA Pro 4.1.126.e878aa07`（模式 `HALF_OFFLINE`）。
- **内置官方文档**：位于客户端安装目录下的 `docs/`（`cli-for-ai.md`、`easyeda-cli.md`、`easyeda-format.md`）。

### 1.2 Windows 调用与通用约束
1. **PowerShell 输出捕获（强制）**：`lceda-pro.exe` 为 Windows GUI 子系统程序，PowerShell 无法直接用 `$x = & lceda-pro ...` 捕获 stdout；**必须**使用管道 `lceda-pro <命令> | Out-String`（或 `subprocess.run` 捕获）。
2. **路径格式（强制）**：传入 CLI 参数或 JS 脚本的路径统一使用正斜杠（`/`），含空格路径加引号。
3. **禁止凭记忆编造参数（强制）**：调用未确认命令或 API 前必须先通过 `lceda-pro <cmd> --help | Out-String` 或渐进式 `lceda-pro doc api`（`--search` → `--class-name` → `--method-name`）现场核实，禁止一次性全量转储 `doc api`。
4. **JSON 返回信封校验（强制）**：检查顶层 `ok`；对 `invoke` 必须同时在 JS 内部校验业务返回值（如 `res.ok`）；对 `format validate` 必须检查嵌套 `value.ok` 与 `value.problems`。

### 1.3 已验证可用命令速查（`JLCEDA Pro 4.1.126`）
```powershell
# 探测桥接与运行模式
lceda-pro doctor | Out-String
lceda-pro mode query | Out-String

# 打开工程、列出会话、关闭并销毁脚本会话
lceda-pro open --path <project.eprj3> --headless false | Out-String
lceda-pro session list | Out-String
lceda-pro session close --session <id> --destroy | Out-String

# 执行脚本（长脚本使用 --code-file 避开 Windows ~32KB 命令行上限）
lceda-pro invoke --session <id> --code-file <script.js> --args '{"k":"v"}' --timeout 60000 | Out-String

# 离线静态查询与 .esch2/.epcb2 格式校验（无需打开编辑器）
lceda-pro doc api --class-name <ClassName> --method-name <methodName> | Out-String
lceda-pro format validate --file <path/to/P1.esch2> --lenient true | Out-String
```
> **受限命令**：`lceda-pro stop`、`lceda-pro session abort`、`lceda-pro activate` **未经用户明确要求严禁擅自调用**；对 `origin: user` 用户窗口严禁关闭。

---

## 2. 工程备份与修改前安全红线

1. **先备份/克隆再修改（零例外）**：写任何 `.eprj3` / `.esch2` / `.epcb2` 前必须先完整克隆至隔离工作目录，并保留源目录全树 SHA-256 哈希快照用于收尾复核。
2. **严禁瞎猜硬件数据**：引脚编号、LCSC 编号、封装名称、网络名与坐标必须从白名单 [`configs/jlc_basic_parts.json`](configs/jlc_basic_parts.json) 或实测 CLI 读取，禁止凭记忆拼写。
3. **会话清理义务**：任何自动化脚本创建的 CLI 会话结束后必须执行 `session close --session <id> --destroy`，保证残留会话数为 `0`。

---

## 3. 「执行 → 校验 → 汇报」强制闭环

1. **执行与同步屏障**：原理图优先使用异步 `SCH_Source*` API；落盘或关闭会话前必须等待 `sch_SourceDocument.waitForPersistReady({ projectId })`，查询网表/ERC 前必须等待 `sch_Document.waitForAllDocsConsistent({ timeoutMs: 60000 })`，禁止用固定 `sleep` 替代。
2. **不可跳过的校验门禁**：
   - `.esch2`/`.epcb2` 修改后运行 `lceda-pro format validate --file <path> --lenient true`（`value.ok === true` 且 0 Error）；
   - 原理图检查 `SCH_Drc.check`（`ERC Error = 0`）+ `SCH_Netlist.getNetlist` 逐引脚拓扑比对（0 差异）；
   - PCB 检查 `PCB_Drc.checkDetailed`（`DRC = 0` 且未布飞线 `= 0`）+ `engine/visual_auditor.py` 像素 ROI 审板（`100/100`）。
3. **报错先修再报**：任一门禁不通过时严禁宣称完成，必须定位根因修复并重跑完整门禁。

---

## 4. Python 与 `ngspice` 仿真模块开发规范

1. **目录边界**：`configs/` 器件白名单与单价、`models/` 物理 `.subckt` 宏模型（必须含轨限幅/带宽/噪声）、`engine/` 确定性算参与仿真闭环、`memory/` 长期经验库、`outputs/` 交付产物、`tests/` `pytest` 回归、`workspace/` 临时仿真/克隆目录（已加入 `.gitignore`）。
2. **确定性算参原则**：所有阻容值、极点/零点、增益与补偿电容必须由公式或数值搜索确定性算出，明确物理单位并对齐 E24/0805 标准序列。
3. **批处理仿真门禁**：统一使用项目 `.venv` 与 `ngspice -b <cir>` 批处理运行；必须同时校验 `returncode == 0`、无 `Error:`/`singular matrix`/`timestep too small`/`Fatal error` 关键字、且所有实测指标为有限实数并通过门禁。
4. **提交前回归门禁**：任何核心逻辑或文档改动后必须执行 `.venv\Scripts\pytest.exe -v` 确认全绿通过；验收总表见 [`ACCEPTANCE.md`](ACCEPTANCE.md)，多厂商兼容性实测档案见 [`COMPATIBILITY.md`](COMPATIBILITY.md)。
