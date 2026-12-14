# AFE-Pilot v3.0.0 演示视频分镜脚本（总时长：2 分 30 秒）

> **目标受众**：嘉立创 EDA AI 生态热身赛评委与硬件工程师  
> **录制建议**：1920×1080（60fps），提前打开浏览器标签页 `outputs/dashboard.html` 与终端窗口（已激活 `.venv`、字号 16pt 以上），所有画面切换紧凑干脆，拒绝冗长等待。

---

## 全片节奏总览

| 分段 | 时间轴 | 主题 | 核心展示素材 / 命令 | 评委记忆点 |
| :--- | :---: | :--- | :--- | :--- |
| **Scene 1** | `0:00 – 0:25` | 痛点开场 + 一键 Golden Demo 与无模板原生 `.eprj3` 重构 | `python -m engine.afe_demo golden` + `audit_before_after.png` + 语义网表 Diff | 6 秒离线出报告（`REPLAY_RECORDED_SESSION`）、真抓反接 `IN+/IN-` 与漏线、`0` 越界改动 |
| **Scene 2** | `0:25 – 1:05` | 容性负载 Middlebrook 稳定性自愈 & 精密误差预算 | `outputs/s2_stability_r_iso_comparison.png` + `outputs/precision_error_budget_chart.png` + `outputs/bench_csv_diagnosis_plot.png` | `10 nF` 负载 `PM 18.2° → 60.4°`、阶跃过冲 `58.6% → 7.4%`；白噪声代码自洽 `0.02%` + `-20°C~+85°C` 温漂 |
| **Scene 3** | `1:05 – 1:50` | 极简 3 图看板 + 28 留出集 `0%` 误报 & AST 变异测试 | `outputs/dashboard.html` + `s3_holdout_eval_report.json` + `s3_mutation_audit_report.json` | 28 留出集 `Recall 100% / FPR 0.0%`、AST 代码变异 `89.13%` 杀死率、S4 置信度与实板复核诚实分级 |
| **Scene 4** | `1:50 – 2:30` | 14 冻结 MCP 工具 + 零伪造多模型兼容 + 128 测试全绿 | `outputs/dashboard.html` + `COMPATIBILITY.md` + `pytest -v` 128 全绿零脏文件 | 14 工具 7 厂商 `0 Error`、社区盲测 SHA-256 预注册、全量跑完 `git status` 零脏文件 |

---

## 逐段分镜与口播提纲

### Scene 1：痛点开场 + 存量/野生多页 `.eprj3` 重构（`0:00 – 0:25`，25 秒）
- **画面安排**：
  - `0:00–0:12`：全屏展示 `README.md` 首屏指标表与 `outputs/audit_before_after.png` 冲击对比画面（红线 `LM358` 3.50V 平顶削波 THD `22.0%` → 绿线 `MCP6002` THD `0.11%`）。
  - `0:12–0:25`：切换看板 `outputs/dashboard.html` **Tab 1「存量 .eprj3 重构 & 野生体检」**，展示 1 轮 14→0 缺陷清零与 Phase 9C 野生多页/混合信号 `.eprj3` 三例压测表（W1 跨页隔离 STM32、W2 拦下 `5V0` 下 `NE5532DR` 与缺去耦、W3 工业双电源健康板 0 误报 `PASS`）。
- **口播提纲**：
  > “让大模型直接画模拟电路，最容易踩四个致命坑：瞎编芯片引脚、单电源顶轨削波、滤波级误用 X7R 电容，或者原生 DRC 全绿但丝印压焊盘、板子根本调不通。  
  > **AFE-Pilot v3.0.0** 打通了无模板原生 `.eprj3` 网表直译 `ngspice-47` 仿真、Middlebrook 容性稳定性自愈、决策账本与 S4 诚实置信度全闭环——不仅 6 秒离线复现完整 Golden Demo，还能在 SHA-256 零改动原件的前提下直接接管野生多页 `.eprj3` 老工程并保证 0 越界改动。”

---

### Scene 2：示波器 `.csv` 10 秒 FFT 反演 & 精密噪声/温漂预算（`0:25 – 1:05`，40 秒）
- **画面安排**：
  - `0:25–0:45`：切到看板 `outputs/dashboard.html` **Tab 3「寄生 / 示波器 / 噪声温漂 / ADC」**，点击放大 `outputs/bench_csv_diagnosis_plot.png`：展示 Rigol 示波器原始 `.csv` 自动检出平顶削波与 `24.98%` THD，10 秒内经 9 组 `ngspice-47` 物理假设并行反演 Top-1 锁定“错贴非轨到轨 `LM358`”并给出热风枪返修动作。
  - `0:45–1:05`：向下滚动点击放大 `outputs/precision_error_budget_chart.png`：展示 4 源逐级噪声拆解（解析 RSS `49.922` vs `ngspice` `49.911 µVrms`，偏差仅 `0.02%`）与 `-20°C ~ +85°C` 全温区直流温漂对比（零漂移 `OPA2333`/`GS8552`/`OPA2376` 压制通用 `MCP6002` 失调误差），顺带扫过 TIA 长走线寄生自愈（`+2.94 dB → 0.14 dB`）与 ADC 反冲 RC 建立（`< 0.5 LSB`）。
- **口播提纲**：
  > “实板焊回来波形不对怎么办？直接把普源、泰克或是德示波器导出的 `.csv` 喂给 AFE-Pilot：系统自动跑 Hann 窗 FFT 算谐波、抓平顶削波，10 秒内通过 9 组真 SPICE 假设反向定位根因并给出返修清单。  
  > 在设计前期，引擎还能把底噪精确拆解到每一颗运放和电阻——和 `ngspice` 交叉校验误差仅 `0.02%`，再结合 `-20°C` 到 `+85°C` 全温区漂移预算与 PCB 高阻寄生反标，把隐患消灭在打样前。”

---

### Scene 3：双板 Sim-to-Real 制造包对比 & 国产平替 SMT 帕累托（`1:05 – 1:50`，45 秒）
- **画面安排**：
  - `1:05–1:25`：切到 **Tab 2「帕累托 & 国产平替 SMT」**，点击放大 `outputs/pareto_frontier_domestic_smt.png` 与 `outputs/mc_yield_hist.png`：展示 5V 自动剔除 `NE5532`/`TL072`、引入嘉立创扩展库 ¥20 换料费摊销模型（5 片打样 vs 100 片量产）下思瑞浦 `TP5552` 国产平替降本优势，以及 100 次蒙特卡洛定向升级 4 件实现 `98%` 良率、省 `66.86%` 无源成本。
  - `1:25–1:50`：切到 **Tab 6「视觉审板 / 双板打样 & 记忆库」**，并列展示 `before_after_comparison.png`（原生 `DRC=0` 下自动修好去耦电容过远与丝印压焊盘，视觉 `0 → 100 分`）及 Phase 8B **Board A（`LM358+X7R`）vs Board B（`MCP6002+C0G+4×TP_*` + `TP5552` BOM）** 双板 2D 渲染图与 14 层 Gerber/BOM/CPL 5 重门禁全过表格。
- **口播提纲**：
  > “在选型与成本博弈上，系统内置 40 颗嘉立创实测白名单料号，真实建模扩展库 20 元换料费，自动对比主流 `MCP6002`、国产平替 `TP5552` 与精密 `OPA2376`，并通过 100 次蒙特卡洛只升级最敏感的 4 颗阻容就把良率拉到 98%。  
  > 落板阶段，我们直接用嘉立创 CLI 导出了重构前后的 Board A 与 Board B 两套完整 14 层 Gerber、BOM 和贴片坐标，再叠加超越原生 DRC 的多模态视觉审板，实现真正可制造、可点测的 Sim-to-Real 交付。”

---

### Scene 4：24/24 变异体召回 + 14 MCP 工具生态 & 终局收尾（`1:50 – 2:30`，40 秒）
- **画面安排**：
  - `1:50–2:08`：切到 **Tab 4「24 变异体召回 & MCP 生态」** 与 **Tab 5「软硬校准 & 调试手册」**，展示 24/24（`100%`）故障注入召回矩阵、纯标准库 **14 个 MCP 工具**清单、ADS1115（`0xC0E3`）软硬联合校准将误差由 `1.131%` 压至 `0.01028%`（`110×` 压降）及自动《上电调试手册》。
  - `2:08–2:20`：快速切换 **Tab 7「回归 & 多模型兼容」**，展示 3 组差异化成板回归与零虚构的 `COMPATIBILITY.md` 跨厂商实测档案。
  - `2:20–2:30`：切回 PowerShell 终端展示 `.venv\Scripts\pytest.exe -v` 底部 **92 passed** 全绿画面，定格项目名称与开源仓库地址。
- **口播提纲**：
  > “最后，我们用 24 个覆盖全链路的真实物理故障变异体验证了 **100% 检出与拦截召回**；针对 E24 阻容固有误差，系统自动生成 C99/Python ADS1115 校准驱动把误差压低到 `0.01%`。  
  > 全部能力已封装为 **14 个零依赖标准 MCP 工具**，即插即用接入主流编程 Agent，并在 92 项全栈自动化测试中全绿通过。感谢各位评委！”

---

## 录屏前检查清单（Pre-Flight Check）
- [ ] 确认 `.venv\Scripts\pytest.exe -v` 全部 128 项全绿通过且 `git status -s` 零脏文件；
- [ ] 确认已执行 `.venv\Scripts\python.exe -m engine.afe_demo golden` 与 `.venv\Scripts\python.exe -m engine.dashboard_gen` 刷新最新 `outputs/golden_demo_report.html` 与 3 图 `outputs/dashboard.html`；
- [ ] 浏览器打开 `outputs/dashboard.html` 依次点击 7 个 Tab 与放大灯箱确认全部图片加载清晰；
- [ ] 终端清屏（`cls`），预备好 `wild_eprj3_bench`、`mutation_benchmark` 与 `pytest -v` 命令历史记录。
