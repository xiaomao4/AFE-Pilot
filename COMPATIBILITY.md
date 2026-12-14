# 多厂商大模型兼容性实测档案（COMPATIBILITY.md）

本文件用于记录 **AFE-Pilot v3.0.0** 在不同大模型厂商与 Agent 运行环境下的标准化兼容性实测结果。
**防伪造铁律**：本表格仅允许由 `outputs/benchmarks/bench_*.json` 真实实测日志自动回填，任何尚未在对应模型真机跑通的厂商一律标记为 `PENDING (待实测)`，严禁填写推测或虚构数值。

---

## 一、v3.0.0 标准跨厂商基准任务协议

### 1. 统一标准任务 Prompt（跨厂商完全一致）

```text
请在项目根目录的 dev/v2.0 分支上，使用 AFE-Pilot v3.0.0 工程工具链完成以下端到端验证：
1. 针对 5V 单电源、目标增益 50x、1kHz 巴特沃斯低通需求运行三分支帕累托寻优（自动过滤欠压器件并执行真实 ngspice + 蒙特卡洛评估）；
2. 针对存量多缺陷 .eprj3 工程（LM358 顶轨削波 + X7R 滤波电容 + 5% 关键电阻 + 非法 U? 测试点）在只读隔离副本上完成反向体检、自动增量重构、ADS1115 软硬联合校准生成与 lceda-pro format validate 复核；
3. 将结构化结果落盘至 outputs/benchmarks/ 并确认所有门禁指标达标。
```

### 2. 双套件验收门禁标准

| 套件 (`--suite`) | 覆盖范围 | 强制通过门槛 | 证据落盘路径 |
| :--- | :--- | :--- | :--- |
| **`v1_case_a`**（全链路实机 EDA） | [`tests/test_cases.json`](tests/test_cases.json) Case A（5V / 20× / 1kHz）+ JLCEDA Pro CLI 原理图/PCB/铺铜/Gerber | `SPICE=PASS`、`ERC=0`、网表 `0` 差异、`PCB DRC=0`、飞线 `0`、Gerber/BOM/CPL 非空 | `outputs/benchmarks/bench_<vendor>_<model>_<ts>.json` |
| **`v2_showcase`**（v2.0 全栈核心闭环） | 帕累托三分支寻优 + ADS1115 联合校准 + 存量 `.eprj3` 反向体检与自动重构 | 源 `.eprj3` SHA-256 100% 不变、缺陷 `14→0`、Red-Team `100/100`、Visual `100/100`、校准误差 `<0.05%`、`format_validate=True` | `outputs/benchmarks/bench_<vendor>_<model>_v2_<ts>.json` |

---

## 二、五大厂商兼容性实测汇总表

| 厂商（Vendor） | 模型 / 运行环境（Model） | 套件 | 评测状态 | 轮次 | 仿真 / v2.0 核心实测指标 | EDA / 门禁验收 | 总耗时 | 真实证据日志 |
| :--- | :--- | :---: | :---: | :---: | :--- | :--- | :---: | :--- |
| **Google** | `Gemini-Pro-Antigravity`<br>（Windows 11 / JLCEDA Pro 4.1.126 / ngspice-47） | `v1_case_a` | **PASS** | `1` | `20.043×` (`+0.21%`) / `998.38 Hz` (`-0.16%`) / THD `0.1229%` / SNR `86.318 dB` | ERC `0` / 网表 `0` 差异<br>PCB DRC `0` / 飞线 `0` | **`85.21 s`**<br>(`0.93 s` + `84.28 s`) | [`bench_google_gemini-pro-antigravity_20261209_190813.json`](outputs/benchmarks/bench_google_gemini-pro-antigravity_20261209_190813.json) |
| **Anthropic** | `Claude-Sonnet-4` *(待实测)* | `v1_case_a` / `v2_showcase` | `PENDING (待实测)` | — | — | — | — | 待真机执行写入 `outputs/benchmarks/` |
| **OpenAI** | `GPT-5 / o3` *(待实测)* | `v1_case_a` / `v2_showcase` | `PENDING (待实测)` | — | — | — | — | 待真机执行写入 `outputs/benchmarks/` |
| **DeepSeek** | `DeepSeek-R1 / V3` *(待实测)* | `v1_case_a` / `v2_showcase` | `PENDING (待实测)` | — | — | — | — | 待真机执行写入 `outputs/benchmarks/` |
| **Alibaba (Qwen)** | `Qwen3-Coder / Qwen-Max` *(待实测)* | `v1_case_a` / `v2_showcase` | `PENDING (待实测)` | — | — | — | — | 待真机执行写入 `outputs/benchmarks/` |

---

## 三、一键真机实测与自动回填命令

在对应厂商的模型 / Agent 环境中运行以下命令，即可生成真实 JSON 证据并自动刷新本文件表格：

```powershell
# 1. 运行 v1_case_a 全链路压测（含嘉立创 EDA Pro CLI 原理图/PCB/DRC/Gerber）
.venv\Scripts\python.exe tests\run_benchmark_case.py --vendor Google --model "Gemini-Pro-Antigravity" --suite v1_case_a --notes "Windows 11 / JLCEDA Pro 4.1.126 / ngspice-47"

# 2. 运行 v2_showcase 核心闭环压测（帕累托 + 软硬校准 + 存量 .eprj3 重构，隔离记忆不污染仓库）
.venv\Scripts\python.exe tests\run_benchmark_case.py --vendor Anthropic --model "Claude-Sonnet-4" --suite v2_showcase
.venv\Scripts\python.exe tests\run_benchmark_case.py --vendor OpenAI --model "GPT-5" --suite v2_showcase
.venv\Scripts\python.exe tests\run_benchmark_case.py --vendor DeepSeek --model "DeepSeek-V3" --suite v2_showcase
.venv\Scripts\python.exe tests\run_benchmark_case.py --vendor Alibaba --model "Qwen3-Coder" --suite v2_showcase

# 3. 严格依据 outputs/benchmarks/bench_*.json 真实日志自动同步回填 COMPATIBILITY.md
.venv\Scripts\python.exe tests\run_benchmark_case.py --sync-compatibility-md
```

> **说明**：运行完任意厂商实测后，同时可执行 `.venv\Scripts\python.exe -m engine.dashboard_gen` 将最新真实基准记录同步刷新至离线看板 [`outputs/dashboard.html`](outputs/dashboard.html)。
