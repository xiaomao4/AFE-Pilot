# 多厂商大模型兼容性评测记录（COMPATIBILITY.md）

本文件用于记录多级模拟前端（AFE）自动设计 Agent 在不同大模型厂商/编排客户端下的标准化兼容性实测结果。

- **标准基准任务**：固定执行 [`tests/test_cases.json`](tests/test_cases.json) 中的 **Case A**（`case_a_baseline_5v_g20_fc1k`：5V 单电源 / 20× 同相放大 / 1 kHz 二阶 Sallen-Key 巴特沃斯低通 / `MCP6002`）。
- **标准压测脚本**：[`tests/run_benchmark_case.py`](tests/run_benchmark_case.py)（全流程串联确定性算参 + `ngspice` 仿真 + 嘉立创 EDA 专业版 CLI 原理图/PCB/铺地/DRC 与 Gerber/BOM/CPL 导出，结果自动落盘至 `outputs/benchmarks/`）。
- **通过门槛**：`SPICE = PASS`、`ERC Error = 0`、`网表差异 = 0`、`PCB DRC = 0`、`未布飞线 = 0`、`Gerber/BOM/CPL 非空`、`CLI 会话零残留`。

---

## 五大厂商兼容性实测汇总表

| 厂商（Vendor） | 模型 / 运行环境（Model） | 评测状态 | 迭代轮次 | SPICE 实测（Gain / $f_c$ / THD / SNR） | 原理图 ERC / 网表 | PCB DRC / 飞线 | 总耗时（仿真 + EDA） | 结构化基准日志 |
| :--- | :--- | :---: | :---: | :--- | :---: | :---: | :---: | :--- |
| **Google** | `Gemini-Pro-Antigravity`<br>（Windows 11 / JLCEDA Pro `4.1.126` / `ngspice-47`） | **PASS** | `1` | `20.043×` (`+0.21%`) / `998.38 Hz` (`-0.16%`) / `0.123%` / `86.32 dB` | `0` / `0` 差异 | `0` / `0` | **`85.21 s`**<br>(`0.93 s` + `84.28 s`) | [`bench_google_gemini-pro-antigravity_20261209_190813.json`](outputs/benchmarks/bench_google_gemini-pro-antigravity_20261209_190813.json) |
| **Anthropic** | `Claude-Sonnet-4` *(待实测)* | `PENDING` | — | — | — | — | — | 待执行写入 `outputs/benchmarks/` |
| **DeepSeek** | `DeepSeek-R1 / V3` *(待实测)* | `PENDING` | — | — | — | — | — | 待执行写入 `outputs/benchmarks/` |
| **OpenAI** | `GPT-5 / o3` *(待实测)* | `PENDING` | — | — | — | — | — | 待执行写入 `outputs/benchmarks/` |
| **阿里巴巴（Qwen）** | `Qwen3-Coder / Qwen-Max` *(待实测)* | `PENDING` | — | — | — | — | — | 待执行写入 `outputs/benchmarks/` |

---

## 标准化一键复现命令

在任意支持本项目的模型/Agent 环境下，于项目根目录执行对应命令即可自动完成 Case A 端到端压测并生成结构化日志：

```powershell
# Google
.venv\Scripts\python.exe tests\run_benchmark_case.py --vendor Google --model "Gemini-Pro-Antigravity" --notes "Windows 11 / JLCEDA Pro 4.1.126 / ngspice-47"

# Anthropic
.venv\Scripts\python.exe tests\run_benchmark_case.py --vendor Anthropic --model "Claude-Sonnet-4"

# DeepSeek
.venv\Scripts\python.exe tests\run_benchmark_case.py --vendor DeepSeek --model "DeepSeek-V3"

# OpenAI
.venv\Scripts\python.exe tests\run_benchmark_case.py --vendor OpenAI --model "GPT-5"

# 阿里巴巴（Qwen）
.venv\Scripts\python.exe tests\run_benchmark_case.py --vendor Alibaba --model "Qwen3-Coder"
```

> **提示**：如在无桌面端 CI 环境下仅验证 SPICE 仿真链路兼容性，可追加 `--skip-eda` 参数；完整赛事评审请保持默认不加 `--skip-eda`，以验证嘉立创 EDA CLI 全链路成板能力。
