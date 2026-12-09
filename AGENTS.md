# 嘉立创 EDA 专业版 CLI 操作强制规范（AGENTS.md）

本文件为本项目中通过命令行工具操作 **嘉立创 EDA 专业版（JLCEDA Pro）** 工程的强制行为规范。任何 AI Agent 或自动化脚本在读取、修改、校验工程前，必须严格遵守以下全部条款。

---

## 1. CLI 真实环境、调用路径与已验证命令语法

### 1.1 本机已验证环境基线
- **产品与发行版**：嘉立创 EDA 专业版国内版 `lceda-pro`（不存在独立的 `easyeda-client-cli` 可执行文件；国际版为 `easyeda-pro`，禁止混用）
- **可执行文件真实路径**：`D:/vscode/jialichuang/lceda-pro/lceda-pro.exe`（已加入系统 `PATH`，可直接调用 `lceda-pro`）
- **桌面快捷方式**：`C:/ProgramData/Microsoft/Windows/Start Menu/Programs/嘉立创EDA(专业版)/嘉立创EDA(专业版).lnk`（指向同一可执行文件）
- **已验证客户端版本**：`JLCEDA Pro 4.1.126.e878aa07`（`buildId: v41.2.1-jlc-sa-win-x64.6`）
- **全局 Skill 与检测脚本**：`C:/Users/93528/.gemini/config/skills/easyeda-cli/SKILL.md`
  - 每次新会话开工前，先运行只读检测脚本确认安装路径与版本未变化：
    ```powershell
    powershell -NoProfile -ExecutionPolicy Bypass -File "C:\Users\93528\.gemini\config\skills\easyeda-cli\scripts\detect-easyeda-cli.ps1" -Text
    ```
- **内置官方文档**：`D:/vscode/jialichuang/lceda-pro/docs/`（`cli-for-ai.md`、`easyeda-cli.md`、`easyeda-format.md`）

### 1.2 Windows 调用与通用约束
1. **PowerShell 输出捕获（强制）**：`lceda-pro.exe` 是 Windows GUI 子系统程序，PowerShell 无法直接捕获其 stdout。
   - **禁止**：`$x = & lceda-pro --help` 或 `& lceda-pro --help > out.txt`（结果必为空）
   - **必须**：通过管道捕获 `lceda-pro <命令> | Out-String`，或使用 `Start-Process -Wait -RedirectStandardOutput`，或在 Git Bash 中调用。
2. **路径格式（强制）**：传入 CLI 参数或 JS 脚本的所有路径统一使用**正斜杠**（如 `D:/work/proj.eprj3`），含空格路径加引号。
3. **禁止凭记忆编造参数（强制）**：
   - 任何命令、选项、API 方法签名、枚举值、文件格式字段，使用前必须通过本机 `lceda-pro <cmd> --help` 或 `lceda-pro doc ...` 现场核实；客户端升级后必须重新核实（例如 `4.1.117` 中的 `config` 命令在 `4.1.126` 中已移除）。
   - 查询 `doc` 必须采用**渐进式查询**：`--search <keyword>` → `--class-name <Class>` → `--class-name <Class> --method-name <method>`。**禁止**在对话中直接裸跑 `lceda-pro doc api` 或 `lceda-pro doc format`（全量转储可达数万字符）。
4. **JSON 返回信封校验（强制）**：
   - 每个命令均返回统一 JSON（`{ "ok": true|false, ... }`），必须先检查顶层 `ok`；失败时读取 `error.code` 与 `error.message`，不得无视错误继续执行。
   - 对 `invoke`：顶层 `ok: true` 仅表示 JS 代码运行完毕，**不代表业务成功**；必须在 JS 内部检查业务返回值（如 Source API 的 `res.ok`），失败时主动 `throw new Error(...)`。
   - 对 `format validate`：顶层 `ok` 可能为 `true` 而嵌套 `value.ok` 为 `false`，必须检查 `value.ok`、`value.summary` 与 `value.problems`。

### 1.3 已验证可用命令速查（基线：`JLCEDA Pro 4.1.126.e878aa07`）

#### 全局标志与 MCP 模式
```powershell
lceda-pro --help | Out-String
lceda-pro <command> [subcommand] --help | Out-String
lceda-pro --search <query> | Out-String
lceda-pro --mcp stdio
lceda-pro --mcp http [--host 127.0.0.1] [--port 3030] [--token <token>] [--cors <origin>]
```

#### 探测、运行模式与会话管理
```powershell
# 探测本地桥接服务状态（connected / bridgeVersion / versionMatch）
lceda-pro doctor | Out-String

# 查询或切换运行模式（仅 offline 与 half_offline 可互切；online 不可切入或切出）
lceda-pro mode query | Out-String
lceda-pro mode switch --target <offline|half_offline> | Out-String

# 打开工程并获取 sessionId（支持 .eprj/.eprj2/.eprj3/.elib；省略 --path 打开空编辑器）
lceda-pro open [--path <project_path>] [--headless <true|false>] | Out-String

# 列出会话（含 origin: cli/user、工程路径、窗口标题）
lceda-pro session list | Out-String

# 关闭脚本创建的会话（必须带 --destroy 销毁窗口，避免渲染进程泄漏）
lceda-pro session close --session <id> --destroy | Out-String
```
> **受限命令**：`lceda-pro stop`（停止本地服务）、`lceda-pro session abort --session <id>`（强杀会话，丢失未保存修改）、`lceda-pro activate [--new-window <bool>]` **未经用户明确要求严禁擅自调用**；对 `origin: user` 的用户窗口严禁关闭或中止。

#### 编辑器内脚本执行与扩展查询
```powershell
# 列出当前会话已知扩展
lceda-pro functions --session <id> | Out-String

# 在指定会话中执行异步 JS 函数体（默认 ext-uuid=eda, fn=run, timeout=60000ms）
# 短代码可用 --code；较长或生成代码必须使用 --code-file（或 `-` 读 stdin），避开 Windows ~32KB 命令行上限
lceda-pro invoke --session <id> --code-file <script.js> [--args '{"k":"v"}'] [--timeout 60000] | Out-String
```
> `--args` 必须是合法 JSON 对象字符串，在脚本内通过 `__CLI__.args` 读取；`--timeout` 范围 `1–86400000` ms，超时不会中断已在编辑器内运行的代码。

#### 内置文档查询与 `.eprj3` 源码校验（无需打开编辑器即可执行 `doc api` / `doc format` / `format validate`）
```powershell
# 静态 eda 扩展 API 查询（--search 与 --class-name/--method-name 互斥）
lceda-pro doc api --search <keyword> | Out-String
lceda-pro doc api --class-name <ClassName> | Out-String
lceda-pro doc api --class-name <ClassName> --method-name <methodName> | Out-String

# 扩展注入的 external API 查询（需要活跃会话）
lceda-pro doc external --session <id> [--class-name <group>] [--method-name <interface>] | Out-String

# 设计文件格式定义查询（编写 .esch2/.epcb2/.epan2 前必查）
lceda-pro doc format --search <keyword> | Out-String
lceda-pro doc format --class-name <TypeName> | Out-String

# 校验完整 eprj3 源码文本文件（如 .esch2/.epcb2/.epan2 的完整 DOCHEAD 记录流）
lceda-pro format validate --file <path> [--lenient <bool>] [--no-schema <bool>] [--max-problems <n>] | Out-String
```

---

## 2. 工程备份与修改前安全红线

1. **先备份再修改（零例外）**：
   - 在对任何 `.eprj3` 文件夹工程、`.eprj2` / `.eprj` / `.elib` 文件或其中的 `.esch2` / `.epcb2` / `.epan2` 执行写操作前，**必须先完整备份原工程**（建议复制到带时间戳的备份目录，例如 `backups/<工程名>_YYYYMMDD_HHMMSS/`），或明确在**独立的测试副本**上操作。
   - 备份完成后，先确认备份文件完整可读，再开始修改。
2. **警惕 `.eprj3` 双向实时同步**：
   - `.eprj3` 文件夹工程被 `open` 后与编辑器保持双向自动同步（磁盘改动自动重载，编辑器保存即时落盘）。严禁直接对未备份的原工程目录进行批量脚本写入或试错。
3. **写路径白名单校验**：
   - 通过客户端 API 导出或写入文件前，先调用 `eda.sys_FileSystem.getProjectsPaths()` 确认允许的工程根目录，只写入白名单内且经用户确认的目标路径，严禁越界写入或静默覆盖已有文件。
4. **会话清理义务**：
   - 每次任务完成后，必须用 `lceda-pro session close --session <id> --destroy` 关闭由脚本创建的会话，并汇报关闭结果。

---

## 3. 严禁瞎猜硬件设计数据（证据先行）

在放置元件、修改属性、绘制导线、贴网络标签或调整 PCB 封装前，**严禁凭经验或记忆猜测以下任何信息**：

1. **芯片引脚定义与编号**：严禁盲猜引脚号、引脚名（如电源/地/复位/BOOT/SWD/UART/I2C 引脚）、方向或电气类型。必须先从当前工程读取元件引脚几何与属性（如 `SCH_SourcePin.getGeometry()` / 原理图图元查询），并与官方 Datasheet 或立创器件库核对。
2. **器件封装与器件属性**：严禁臆造封装名称、立创商城编号（LCSC Part #）、UUID 或内部保留键（`Symbol`、`Device`、`Footprint`、`Unique ID` 等不得塞入 Source API 的 `properties`）。必须通过 CLI 查询现有工程/器件库确认。
3. **网络标签（Net Label）与连接关系**：严禁凭猜测拼写网络名（如 `3V3` vs `+3.3V` vs `VCC_3V3`，`GND` vs `AGND`）。修改前必须先读取当前工程网表（`SCH_Netlist.getNetlist()` / `PCB_Net.getNetlist()`）和已有网络符号，确保命名严格一致。
4. **画布坐标与连线规则**：Source API 写入是字面量操作，不会自动吸附或清理重叠线；导线端点必须与引脚端点精确重合，且仅使用水平/垂直线段。连线前必须读取实际引脚坐标，禁止凭感觉估算坐标。
5. **信息缺失立即停手确认**：当目标工程路径、器件选型、引脚映射或设计约束不明确时，先向用户核实，严禁擅自拍板补全。

---

## 4. 「执行 → 校验 → 汇报」强制闭环

任何原理图或 PCB 修改都必须完整走完以下四个阶段，**缺少校验阶段或校验未通过时，严禁宣称修改完成**：

### 阶段一：执行（写入 + 屏障等待）
1. **API 选型**：
   - **原理图**：优先使用异步 `SCH_Source*` API（`SCH_SourceDocument`、`SCH_SourcePrimitiveComponent`、`SCH_SourcePrimitiveWire`、`SCH_SourcePrimitiveAttribute`、`SCH_SourcePin`），每次调用前用 `doc api` 核对参数与 `callPath`，显式传入 `{ projectId, schematicName, pageName }` 三元组（通过 `DMT_Project.getCurrentProjectInfo()` 和 `DMT_Schematic.getAllSchematicsInfo()` 读取，不得猜测）。
   - **PCB**：当前版本 `PCB_Source*` 处于 alpha 阶段，优先使用稳定的 `PCB_Primitive*` 画布 API。
2. **等待同步屏障（禁止用固定 `sleep` 替代）**：
   - 需落盘读取、关闭会话或由外部进程读取 `.eprj3` 前：等待 `await eda.sch_SourceDocument.waitForPersistReady({ projectId })` 并检查 `ok`。
   - 需运行网表、DRC/ERC 或区域查询前：等待 `await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 60000 })`（须在原理图编辑器激活状态下调用）。

### 阶段二：校验（不可跳过）
按修改对象执行对应的实测校验（调用前均须用 `doc api` 确认当前版本参数签名）：
1. **源码格式校验**（若直接生成/修改了 `.esch2` / `.epcb2` / `.epan2` 文件）：
   - 运行 `lceda-pro format validate --file <path> | Out-String`，必须确认 `value.ok === true` 且无残留 `ERROR`。
2. **原理图校验（ERC / 原理图 DRC + 网表）**：
   - 执行原理图设计规则检查：`SCH_Drc.check`（先用 `lceda-pro doc api --class-name SCH_Drc --method-name check` 核对参数）。
   - 读取并核对网表：`SCH_Netlist.getNetlist`（或导出 `SCH_ManufactureData.getNetlistFile`），逐项核对关键电源/地/信号引脚归属与悬空引脚。
3. **PCB 校验（PCB DRC + 网表一致性）**：
   - 执行 PCB 设计规则检查：`PCB_Drc.check` / `PCB_Drc.checkDetailed` / `PCB_Drc.getDrcResult`（先查 `doc api` 确认参数）。
   - 读取并核对网络：`PCB_Net.getNetlist` 或 `SYS_Tool.netlistComparison`，确认与原理图网表一致。
4. **磁盘落盘核验**：确认修改或导出的目标文件真实存在于磁盘且非空。

### 阶段三：报错分析与修复循环
- 若 `format validate`、ERC/DRC 或网表核查出现任何错误、违规或非预期差异：
  1. **不得跳过、不得忽略、不得宣称完成**；
  2. 提取完整违规项（行号/图元/网络/错误码），分析根因；
  3. 制定修复方案并执行修改，重新等待屏障并再次执行完整校验；
  4. 若涉及需人工在 GUI 中处理或需用户做设计取舍的问题，停下来如实汇报原因并请求确认。

### 阶段四：结构化汇报
每次操作完成后，向用户简明汇报：
1. 客户端版本、`doctor`（`connected` / `versionMatch`）及 `mode query` 状态；
2. 备份目录路径或测试副本路径；
3. 实际执行的 CLI 命令、使用的 API 类型（Source / Canvas）与等待的屏障；
4. 校验结果摘要（`format validate`、ERC/DRC 错误与警告数、网表关键核对结论）；
5. 产出/修改文件的绝对路径与会话关闭状态（含任何失败步骤与原始报错）。

---

## 5. Python 与 ngspice 仿真模块开发规范

本规范适用于 `configs/`、`models/`、`engine/`、`workspace/`、`outputs/`、`tests/` 下的模拟前端（AFE）算参与 SPICE 自动仿真闭环开发。

### 5.1 项目目录职责与隔离边界
- `configs/`：设计指标、器件约束、容差与仿真参数配置（JSON/YAML）。
- `models/`：经核验的运放/半导体 SPICE 模型文件（`.lib`/`.subckt`/`.mod`），严禁手编未验证的芯片宏模型引脚顺序。
- `engine/`：核心 Python 模块（确定性算参器、网表生成器、ngspice 批处理执行器、结果解析与指标评估器）。
- `workspace/`：每次仿真运行的临时工作目录与生成网表（`.cir`、原始扫频数据 `.dat`/`.log`）。
- `outputs/`：最终波形图、指标对比报告与交付产物。
- `tests/`：单元测试与回归测试（`pytest`）。
- **与嘉立创工程隔离**：本地仿真阶段严禁触碰或修改任何 `.eprj2`/`.eprj3` 嘉立创工程文件；跨阶段同步时须严格遵守本文件第 1–4 节。

### 5.2 确定性算参原则
1. **公式与约束驱动**：电阻、电容、增益、极点/零点、带宽及相位裕度必须由 `engine/` 中的确定性数学公式或数值优化（`numpy`/`scipy`）算出，**严禁 LLM 凭感觉拍脑袋硬编码元件值**。
2. **显式单位与可复现**：所有参数在代码和配置中必须明确物理单位（`ohm` / `F` / `Hz` / `dB` / `V`）与标准序列（如 E24/E96），同一份 `configs/` 输入必须可 100% 复现相同网表与仿真结果。

### 5.3 ngspice 批处理仿真与校验闭环
1. **统一调用方式**：
   - 运行环境使用项目独立虚拟环境 `.venv`（Python 3.11+，`numpy`/`scipy`/`matplotlib`）与本地 `ngspice` 命令行工具（`ngspice -v` 可验证）。
   - Python 调用统一使用 `subprocess.run(["ngspice", "-b", str(cir_path)], capture_output=True, text=True, timeout=...)`（批处理模式，禁止弹出交互式 GUI 窗口阻塞流水线）。
2. **网表编写规范**：
   - 每个 `.cir` 文件顶部必须有注释标题（拓扑、关键参数、理论指标），显式包含参考地节点 `0`、完整激励源、分析指令（`.op`/`.dc`/`.ac`/`.tran`）以及可机读的输出（`.meas` 或 `wrdata`）。
   - 严禁省略 `.end` 语句；路径统一通过 `pathlib.Path` 处理并转换为正斜杠传入网表。
3. **结果解析与报错门禁（零放水）**：
   - 每次仿真后必须同时检查：(a) 进程返回码 `returncode == 0`；(b) stdout/stderr 不含 `Error:`、`Fatal`、`singular matrix`、`timestep too small`、`failed` 等仿真失败/不收敛标志；(c) 实测指标（如 `-3dB` 截止频率、通带增益、相位裕度、静态工作点）为有限实数且通过指标门槛校验。
   - 若仿真不收敛、指标提取失败或实测偏离理论值超限，**禁止宣称仿真通过**；必须先分析网表/模型/算参根因并修复，直到复跑校验通过。
4. **测试与提交门禁**：
   - 修改 `engine/` 核心算参或仿真解析逻辑后，必须运行 `pytest` 回归测试并汇报通过情况。
