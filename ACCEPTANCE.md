# AFE-Pilot v2.0 目标验收总表与可运行案例手册（ACCEPTANCE.md）

本文件为 **AFE-Pilot v2.0** 的官方立项目标验收台账与零门槛复现指南。所有实测数据均由本机真实 `ngspice-47`、`JLCEDA Pro 4.1.126` CLI 与 `pytest` 产出，严禁虚构未实测数据；v1.0 三组全链路成板与 PCB 视觉审板明细附表见 [`outputs/acceptance_summary.md`](outputs/acceptance_summary.md)。

---

## 一、立项目标 vs 实测验收总表（Phase 1 – Phase 9C）

| # | 立项目标项 | 核心实现模块 | 真实实测数据 | 一键复现命令 | 仓库内证据路径 |
| :---: | :--- | :--- | :--- | :--- | :--- |
| 1 | **立创分层硬件白名单 & 物理 SPICE 模型** | [`configs/jlc_basic_parts.json`](configs/jlc_basic_parts.json)<br>[`models/opamp_models.lib`](models/opamp_models.lib)<br>[`models/ina_models.lib`](models/ina_models.lib)<br>[`models/afe_aux_models.lib`](models/afe_aux_models.lib) | v4.0.0 共 **40 颗**立创 CLI 实测料号（含 `OPA2333`/`OPA2376`/`NE5532`/`INA333`/`REF3025`/`TL431`/`BAT54S`/`ADS1115`/`TP_SMD_5015` 及国产平替/高速/JFET/电流检测/负压泵）；全部运放/仪放含轨限幅、带宽与噪声物理模型，`.op/.ac/.noise` 冒烟 100% 收敛 | `.venv\Scripts\pytest.exe -v tests/test_v2_whitelist.py` | [`configs/jlc_basic_parts.json`](configs/jlc_basic_parts.json)<br>[`outputs/jlc_whitelist_verify_report.json`](outputs/jlc_whitelist_verify_report.json) |
| 2 | **SPICE 物理自愈闭环（削波/偏置/带宽）** | [`engine/calc_afe.py`](engine/calc_afe.py)<br>[`engine/netlist_gen.py`](engine/netlist_gen.py)<br>[`engine/afe_loop.py`](engine/afe_loop.py) | 5V / 50× / 84mVpp 场景下：`LM358` 暴露 3.50V 顶轨削波（THD `23.96%`），第 2 轮自动切换 `MCP6002` 自愈通过（增益 `49.44×`、fc `997.7 Hz`、THD `0.129%`、SNR `90.66 dB`） | `.venv\Scripts\python.exe -m engine.afe_loop --demo-self-heal` | [`outputs/iter01_fail_transient_plot.png`](outputs/iter01_fail_transient_plot.png)<br>[`outputs/transient_plot.png`](outputs/transient_plot.png)<br>[`outputs/sim_report.json`](outputs/sim_report.json) |
| 3 | **工业量产级 `.noise` 与 100 次蒙特卡洛寻优** | [`engine/monte_carlo.py`](engine/monte_carlo.py) | 基于 $R^2$ 敏感度排序仅定向升级 4 颗关键阻容为 1%，联合良率由 `60.0%–65.0%` 跃升至 **`98.0%`**，较全板盲升 1% **节省 66.86% 无源 BOM 成本** | `.venv\Scripts\pytest.exe -v tests/test_monte_carlo.py` | [`outputs/mc_yield_hist.png`](outputs/mc_yield_hist.png)<br>[`outputs/mc_cost_yield_report.json`](outputs/mc_cost_yield_report.json) |
| 4 | **多拓扑专业仿真引擎（INA / TIA / 50Hz Notch）** | [`engine/spec_parser.py`](engine/spec_parser.py)<br>[`engine/topologies.py`](engine/topologies.py) | 3 种独立拓扑全部通过 `ngspice-47` 实测：`ina_afe` 严格经 `pin_map` 解耦；`tia_afe` 自动检测欠补偿峰化并给出稳定 `Cf`；`notch_50hz` 实测 50Hz 陷波深度 `> 20 dB` 且通带平坦 | `.venv\Scripts\pytest.exe -v tests/test_v2_topologies_and_pareto.py` | [`engine/topologies.py`](engine/topologies.py)<br>[`tests/test_v2_topologies_and_pareto.py`](tests/test_v2_topologies_and_pareto.py) |
| 5 | **平行三分支帕累托成本-性能博弈** | [`engine/pareto_explorer.py`](engine/pareto_explorer.py) | 5V 自动剔除 `vcc_min=10V` 的 `NE5532`；淘汰削波 `LM358`（`¥0.69` / 良率 `58%`）；推荐 `MCP6002`（`¥2.14` / SNR `87.69 dB` / 良率 `96.0%`）；精密点 `OPA2376`（`¥13.89` / `94.98 dB` / `100.0%`） | `.venv\Scripts\python.exe -m engine.pareto_explorer` | [`outputs/pareto_frontier.png`](outputs/pareto_frontier.png)<br>[`outputs/pareto_report.json`](outputs/pareto_report.json)<br>[`outputs/pareto_summary.md`](outputs/pareto_summary.md) |
| 6 | **嘉立创 CLI 原理图/PCB 成板与视觉审板** | [`engine/jlc_cli.py`](engine/jlc_cli.py)<br>[`engine/eda_bridge.py`](engine/eda_bridge.py)<br>[`engine/visual_auditor.py`](engine/visual_auditor.py) | Case A/B/C 3 组差异化工程均达 **ERC=0 / 网表 0 差异 / PCB DRC=0 / 飞线=0** 并导出 Gerber/BOM/CPL；视觉审板融合 Pad/Via 像素 ROI，将 14 缺陷/0 分自愈至 **0 缺陷 / 100 分 / 0px 误报** | `.venv\Scripts\pytest.exe -v tests/test_eda_bridge.py tests/test_visual_auditor.py` | [`outputs/acceptance_summary.md`](outputs/acceptance_summary.md)<br>[`outputs/afe_mcp6002_5v_g50_fc1k/visual_audit/before_after_comparison.png`](outputs/afe_mcp6002_5v_g50_fc1k/visual_audit/before_after_comparison.png) |
| 7 | **ADS1115 软硬联合校准 & 上电调试手册** | [`engine/firmware_cal_gen.py`](engine/firmware_cal_gen.py)<br>[`engine/debug_guide_gen.py`](engine/debug_guide_gen.py) | 生成 C99 (`afe_cal_driver.h/.c`) 与 Python 驱动（ADS1115 `C37593` 配置字 `0xC0E3`），最大还原误差由 `1.131%` 压降至 **`0.01028%`（110× 压降，`<0.05%`）**；`TP_SMD_5015` 强制覆写 `TP_*` 并输出上电手册 | `.venv\Scripts\pytest.exe -v tests/test_v2_phase3_cal_critic_memory.py` | [`outputs/calibration_report.json`](outputs/calibration_report.json)<br>[`outputs/debug_manual.md`](outputs/debug_manual.md)<br>[`outputs/firmware/afe_cal_driver.h`](outputs/firmware/afe_cal_driver.h) |
| 8 | **红队规则审查 & 跨任务长期记忆库** | [`engine/red_team_critic.py`](engine/red_team_critic.py)<br>[`engine/memory_store.py`](engine/memory_store.py) | 精准拦截 X7R 滤波、欠压运放、非轨到轨风险与非法 `U?` 位号；记忆库已沉淀 5 条结构化经验，使二次同类大摆幅任务由 2 轮试错缩减为 **1 轮直通** | `.venv\Scripts\pytest.exe -v tests/test_v2_phase3_cal_critic_memory.py` | [`outputs/red_team_report.json`](outputs/red_team_report.json)<br>[`memory/lessons_learned.json`](memory/lessons_learned.json) |
| 9 | **存量 `.eprj3` 只读隔离体检与自动重构** | [`engine/project_auditor.py`](engine/project_auditor.py)<br>[`engine/audit_refactor.py`](engine/audit_refactor.py) | 源 `.eprj3` 全树 SHA-256 100% 不变；1 轮收敛，缺陷 **`14 → 0`**（`LM358→MCP6002`、`X7R→C0G`、`U?→TP_*`）、THD `22.04% → 0.108%`、Yield `56% → 100%`、Red-Team/Visual 均 **`100/100`**、`lceda-pro format validate = ok` | `.venv\Scripts\pytest.exe -v tests/test_v2_phase4_audit_refactor.py` | [`outputs/audit_before_after.png`](outputs/audit_before_after.png)<br>[`outputs/audit_refactor_summary.md`](outputs/audit_refactor_summary.md)<br>[`outputs/audit_refactor_report.json`](outputs/audit_refactor_report.json) |
| 10 | **零依赖 MCP Server / 离线看板 / 多厂商兼容** | [`engine/mcp_server.py`](engine/mcp_server.py)<br>[`engine/dashboard_gen.py`](engine/dashboard_gen.py)<br>[`tests/run_benchmark_case.py`](tests/run_benchmark_case.py) | 纯标准库 stdio JSON-RPC 2.0 暴露 **14 个**真实工具；7-Tab 离线看板双击即开零 CDN；Google Case A 实测 PASS（`85.21s`），其余 4 厂商诚实标 `PENDING`；全仓库 **92 项 `pytest -v`** 0 报错 | `.venv\Scripts\pytest.exe -v tests/test_v2_phase5_dashboard_and_docs.py tests/test_v3_phase6a_mcp_and_acceptance.py` | [`outputs/dashboard.html`](outputs/dashboard.html)<br>[`COMPATIBILITY.md`](COMPATIBILITY.md)<br>[`SKILL.md`](SKILL.md)<br>[`configs/mcp_client_examples.json`](configs/mcp_client_examples.json) |
| 11 | **国产平替 SMT 换料费帕累托 & 动态入库引擎** | [`configs/jlc_basic_parts.json`](configs/jlc_basic_parts.json)<br>[`engine/pareto_explorer.py`](engine/pareto_explorer.py)<br>[`engine/part_onboarder.py`](engine/part_onboarder.py) | 扩展至 40 颗 CLI 实测料号（含思瑞浦 `TP5552`/聚洵 `GS8552`/`COS722`/`OPA2350`/`TL072`/`INA199B1`/`TPS60403`）；建模嘉立创扩展库 ¥20 换料费（`qty=5` vs `qty=100`）；`part_onboarder.py` 4 步校验 + `ngspice-47` 冒烟合格方可入库 | `.venv\Scripts\pytest.exe -v tests/test_v3_phase6b_hardware_and_onboarder.py` | [`outputs/pareto_frontier_domestic_smt.png`](outputs/pareto_frontier_domestic_smt.png)<br>[`outputs/pareto_domestic_smt_summary.md`](outputs/pareto_domestic_smt_summary.md)<br>[`engine/part_onboarder.py`](engine/part_onboarder.py) |
| 12 | **PCB 高阻寄生反标 SPICE & Bench-to-SPICE 故障反演** | [`engine/parasitic_backannotator.py`](engine/parasitic_backannotator.py)<br>[`engine/bench_debugger.py`](engine/bench_debugger.py) | 真实 50×40mm 双面板后仿 Δfc `-0.031%`；TIA 长走线寄生 `27.48 pF` 诱发 `+2.94 dB` 峰化并自动补偿 `Cf: 2.7pF → 4.7pF` 自愈至 **`0.14 dB`**；Bench-to-SPICE 9 假设真实 `ngspice-47` 反演 **3/3 + 健康样本 100% Top-1 命中** | `.venv\Scripts\pytest.exe -v tests/test_v3_phase7a_parasitics_and_bench_debug.py` | [`outputs/post_layout_parasitic_bode.png`](outputs/post_layout_parasitic_bode.png)<br>[`outputs/post_layout_parasitic_report.json`](outputs/post_layout_parasitic_report.json)<br>[`outputs/bench_diagnosis_demo_report.json`](outputs/bench_diagnosis_demo_report.json) |
| 13 | **多拓扑全链路成板扩展 & ADC 电荷反冲 RC 闭环** | [`engine/eda_bridge.py`](engine/eda_bridge.py)<br>[`engine/adc_driver_loop.py`](engine/adc_driver_loop.py) | `ina_afe`/`tia_afe`/`notch_50hz` 全拓扑确定性原理图/PCB 布局、零重叠、`INA333` `pin_map` 解耦与强制 `TP_*`；`ngspice-47` 开关电容瞬态仿真将 12-bit SAR 误差由 `1.277 → 0.488 LSB`（`22Ω+3.3nF C0G`）、ADS1115 由 `0.745 → 0.337 LSB` | `.venv\Scripts\pytest.exe -v tests/test_v3_phase7b_multitopo_board_and_adc_driver.py` | [`outputs/adc_kickback_settling.png`](outputs/adc_kickback_settling.png)<br>[`outputs/adc_kickback_report.json`](outputs/adc_kickback_report.json)<br>[`engine/eda_bridge.py`](engine/eda_bridge.py) |
| 14 | **24 变异体全链路故障注入召回压测 & 全栈看板** | [`engine/mutation_benchmark.py`](engine/mutation_benchmark.py)<br>[`engine/dashboard_gen.py`](engine/dashboard_gen.py) | 6 大维度 × 4 真实物理故障变异体全跑真实引擎：检出召回率 **`24/24 (100.0%)`**、自动修复/门禁拦截率 **`24/24 (100.0%)`**（耗时 `~11.2s`）；同步刷新 7-Tab 零依赖单文件离线看板 | `.venv\Scripts\pytest.exe -v tests/test_v3_phase8a_mutation_and_dashboard.py` | [`outputs/mutation_recall_chart.png`](outputs/mutation_recall_chart.png)<br>[`outputs/mutation_recall_report.json`](outputs/mutation_recall_report.json)<br>[`outputs/dashboard.html`](outputs/dashboard.html) |
| 15 | **双板 Sim-to-Real 制造包 & 外部 `.eprj3` ZIP 隔离审计** | [`engine/sim_to_real_pack.py`](engine/sim_to_real_pack.py)<br>[`engine/project_auditor.py`](engine/project_auditor.py) | 本地 `lceda-pro 4.1.126` 实机导出 **Board A（`LM358+X7R`）** 与 **Board B（`MCP6002+C0G+4×TP_*` + 国产 `TP5552` BOM）**：双板 14 层 Gerber/BOM/CPL 5 重门禁全过、50×40mm 零越界；支持 ZIP 归档只读 SHA-256 与 Zip-Slip 防护 | `.venv\Scripts\pytest.exe -v tests/test_v3_phase8b_sim2real_and_external_audit.py` | [`outputs/sim_to_real/sim_to_real_pack_report.json`](outputs/sim_to_real/sim_to_real_pack_report.json)<br>[`outputs/sim_to_real_bench_checklist.md`](outputs/sim_to_real_bench_checklist.md) |
| 16 | **多品牌示波器 `.csv` FFT 解析 & 波形直连反演（MCP #13）** | [`engine/oscilloscope_parser.py`](engine/oscilloscope_parser.py)<br>[`engine/bench_debugger.py`](engine/bench_debugger.py) | 兼容 Rigol/Tektronix/Keysight/通用 CSV；自动提取 DC/Vpp/基频/Hann-FFT THD/削波/高频自激，直驱 9 组 `ngspice-47` 假设 **3/3 故障 + 健康基线 100% Top-1 命中**（MCP 工具 #13 `diagnose_oscilloscope_csv`） | `.venv\Scripts\pytest.exe -v tests/test_v3_phase9a_oscilloscope_csv_debug.py` | [`outputs/bench_csv_diagnosis_plot.png`](outputs/bench_csv_diagnosis_plot.png)<br>[`outputs/bench_csv_diagnosis_report.json`](outputs/bench_csv_diagnosis_report.json) |
| 17 | **逐级精密噪声 & 全温区温漂预算 + CSA/负压/ESD（MCP #14）** | [`engine/error_budget_analyzer.py`](engine/error_budget_analyzer.py)<br>[`engine/topologies.py`](engine/topologies.py)<br>[`engine/eda_bridge.py`](engine/eda_bridge.py) | 4 源噪声 RSS `49.922` vs `ngspice-47` `.noise` `49.911 µVrms`（**偏差仅 `0.02%`**）；`-20°C~+85°C` 对比 `MCP6002` vs `OPA2333`/`GS8552`/`OPA2376`；扩展 `INA199B1` 电流检测、`TPS60403` 负压泵与 `USBLC6` ESD 规则（MCP 工具 #14） | `.venv\Scripts\pytest.exe -v tests/test_v3_phase9b_precision_budget_and_csa.py` | [`outputs/precision_error_budget_chart.png`](outputs/precision_error_budget_chart.png)<br>[`outputs/precision_error_budget_report.json`](outputs/precision_error_budget_report.json) |
| 18 | **野生 `.eprj3` 多页/非标/混合信号实战体检 & 终局看板** | [`engine/project_auditor.py`](engine/project_auditor.py)<br>[`engine/wild_eprj3_bench.py`](engine/wild_eprj3_bench.py)<br>[`engine/dashboard_gen.py`](engine/dashboard_gen.py) | 支持跨页 `.esch2` 聚合、欧标 `4k7/4n7/0.1u`、野生电源别名（`+5V/5V0/AVCC/VEE/AGND`）与数字外围安全隔离；W1/W2/W3 压测 **`3/3` 精准判别 + 工业双电源健康板 0 误报** + `format validate = ok` + 源 SHA-256 100% 不变 | `.venv\Scripts\pytest.exe -v tests/test_v3_phase9c_wild_eprj3_and_sync.py` | [`outputs/wild_eprj3_audit_report.json`](outputs/wild_eprj3_audit_report.json)<br>[`outputs/wild_eprj3_audit_summary.md`](outputs/wild_eprj3_audit_summary.md)<br>[`outputs/dashboard.html`](outputs/dashboard.html) |

---

## 二、9 个零门槛可运行案例（复制即跑）

### 环境前置检查
在仓库根目录打开 PowerShell，先确认虚拟环境与 `ngspice` 可用：
```powershell
.venv\Scripts\python.exe --version
ngspice -v
```
> **说明**：以下 9 个案例全部基于真实 `ngspice-47` 与离线/CLI 校验逻辑，均可在数秒至十余秒内完成，不修改任何用户既有工程；涉及记忆库时使用隔离临时目录，不污染仓库状态。

---

### 案例 1：5V 单电源大摆幅顶轨削波物理自愈（`LM358 → MCP6002`）
- **验证目标**：故意选用非轨到轨 `LM358` 应对 `5V / 50× / 1kHz / 84 mVpp` 大摆幅输入，观察 `ngspice-47` 真实暴露 3.50V 正半周平顶削波，并由闭环自动切换为轨到轨 `MCP6002` 恢复线性输出。
- **执行命令**：
```powershell
.venv\Scripts\pytest.exe -v -s tests/test_afe_loop.py -k "test_self_heal_lm358_rail_clipping_to_mcp6002"
```
- **预期输出**：
  - `1 passed`；
  - 迭代 1：`LM358` 检出 `CLIPPING_HIGH_RAIL` 与 `THD_EXCESSIVE`（THD `> 20%`）；
  - 迭代 2：自动切换为 `MCP6002` 后 `status == "PASS"`，实测增益约 `49.44×`（误差 `< 2%`）、`fc ≈ 997.7 Hz`、无削波、THD `< 0.5%`。

---

### 案例 2：5V 三分支帕累托成本-性能-良率博弈（自动剔除 `NE5532`）
- **验证目标**：对同一 `5V / 50× / 1kHz` 需求自动过滤欠压运放（`NE5532` 要求 `Vcc >= 10V`），并行仿真经济/均衡/精密三条硬件分支并跑真实蒙特卡洛良率对比。
- **执行命令**：
```powershell
.venv\Scripts\python.exe -m engine.pareto_explorer
```
- **预期输出**：
  - 终端输出 3 分支帕累托对比表，并在 `outputs/` 刷新 `pareto_report.json`、`pareto_summary.md` 与 `pareto_frontier.png`；
  - `excluded_opamps` 包含 `NE5532`（`Supply Vcc=5.0V < vcc_min_v=10.0V`）；
  - 分支 1（`LM358`，`¥0.69`）因顶轨削波标记 `ELIMINATED`（良率 ~`58%`）；
  - 分支 2（`MCP6002`，`¥2.14`）为推荐帕累托最优点（SNR ~`87.7 dB`、良率 `≥ 95%`）；
  - 分支 3（`OPA2376`，`¥13.89`）为精密低噪帕累托最优点（SNR ~`95.0 dB`、良率 `100%`）。

---

### 案例 3：多拓扑真实 `ngspice-47` 物理仿真（`INA333` 仪放 / 光电 `TIA` / `50Hz` 陷波）
- **验证目标**：验证 v2.0 扩展的 3 种专业模拟拓扑均真实收敛且满足物理铁律（含 `INA333_AFE` 端口与 `pin_map` 严格解耦、`TIA` 欠补偿峰化检出、`50Hz` 陷波深度 `≥ 20 dB`）。
- **执行命令**：
```powershell
.venv\Scripts\pytest.exe -v tests/test_v2_topologies_and_pareto.py -k "topology"
```
- **预期输出**：
  - `3 passed`：
    1. `test_topology_ina_afe_real_ngspice_and_pin_decoupling` — `PASSED`（差分增益达标、输出不削波、`pin_map` 解耦无硬编码）；
    2. `test_topology_tia_afe_stability_and_undercompensated_peaking_detection` — `PASSED`（正常补偿平稳无自激，故意减小 `Cf` 精准检出闭环峰化超标）；
    3. `test_topology_notch_50hz_real_ngspice_depth_and_flatness` — `PASSED`（50Hz 实测衰减 `≥ 20 dB`，通带平稳）。

---

### 案例 4：存量多缺陷 `.eprj3` 工程只读隔离反向体检与自动重构（`14 → 0` 缺陷）
- **验证目标**：在 `tmp_path` 隔离目录构造含多重暗雷的存量 `.eprj3`（`LM358` 5V 顶轨削波 + `X7R` 滤波电容 + 5% 关键电阻 + 非法 `U?` 测试点 + 缺失校准），验证原文件 SHA-256 100% 不变、自动增量修板 1 轮清零并通过 `lceda-pro format validate` 校验，同时验证仓库正式记忆库不被污染。
- **执行命令**：
```powershell
.venv\Scripts\pytest.exe -v tests/test_v2_phase4_audit_refactor.py
```
- **预期输出**：
  - `4 passed`；
  - 源 `.eprj3` 全树 SHA-256 前后 100% 一致（`source_immutable_verified == True`）；
  - 重构前：`FAIL`（检出削波、`FILTER_CAP_DIELECTRIC_X7R`、`UNANNOTATED_DESIGNATOR`、`MISSING_TEST_POINTS`、`SOFTWARE_CALIBRATION_MISSING` 等）；
  - 重构后：`PASS`（`0` 缺陷、`MCP6002`、`C0G/C0G`、`TP_GND/TP_S1/TP_VBIAS/TP_VOUT`、THD `< 1%`、MC 良率 `≥ 95%`、校准误差 `< 0.05%`、Red-Team `100/100`、Visual `100/100`、`format validate = ok`）；
  - `NE5532` 5V 欠压样本同步验证动态读取 `.2`/`.3` 子符号并安全替换为 `MCP6002`。

---

### 案例 5：PCB 高阻寄生反标 SPICE 自愈 + Bench-to-SPICE 实板探针故障反演
- **验证目标**：从真实 `pcb_layout_meta.json` 提取高阻节点走线与焊盘寄生电容并回注 `ngspice-47` 后仿（自动检出 TIA 长走线 `+2.94 dB` 峰化并补偿 `Cf: 2.7pF → 4.7pF` 自愈至 `0.14 dB`）；同时验证输入实板 `TP_VBIAS/TP_S1/TP_VOUT` 实测读数后，9 组 `ngspice-47` 物理假设并行反演全部 100% Top-1 命中根因。
- **执行命令**：
```powershell
.venv\Scripts\pytest.exe -v tests/test_v3_phase7a_parasitics_and_bench_debug.py
```
- **预期输出**：
  - `5 passed`；
  - 标准 50×40mm 双面板后仿 `Δfc ≈ -0.031%`；TIA 后仿 `self_heal_status == "HEALED"`（峰化 `2.94 dB → 0.14 dB`）；
  - 3 组故障实测（错贴 `LM358`、偏置电阻分压偏低、`R_F` 贴错小 10×）及健康基线全部 Top-1 精准命中并输出可执行返修动作。

---

### 案例 6：24 变异体模拟电路全链路故障注入召回压测（`24/24 = 100.0%`）
- **验证目标**：对供电运放选型、偏置增益网络、无源介质容差、多拓扑寄生稳定、ADC 反冲驱动/测试点/校准、PCB 视觉 ROI 与 `.eprj3` SHA-256 隔离 6 大维度共 24 个真实故障变异体执行端到端压测，验证零漏检与全链路自愈/拦截收敛。
- **执行命令**：
```powershell
.venv\Scripts\python.exe -m engine.mutation_benchmark
```
- **预期输出**：
  - 终端输出：`[MUTATION-BENCH] Detected=24/24 (100.0%) | Healed/Blocked=24/24 (100.0%)`（耗时约 11 秒）；
  - 刷新 [`outputs/mutation_recall_report.json`](outputs/mutation_recall_report.json) 与双面板汇总图 [`outputs/mutation_recall_chart.png`](outputs/mutation_recall_chart.png)。

---

### 案例 7：双板 Sim-to-Real 投板制造包 5 重门禁校验 & 外部 `.eprj3` ZIP 只读隔离审计
- **验证目标**：核验 Board A（`LM358+X7R` 缺陷对照组）与 Board B（`MCP6002+C0G+4×TP_*` + 国产 `TP5552` BOM）双板 14 层 Gerber、BOM/CPL 50×40mm 板框合规性，以及负向缺陷注入拦截与外部 `.eprj3` ZIP 归档 Zip-Slip/SHA-256 守卫。
- **执行命令**：
```powershell
.venv\Scripts\pytest.exe -v tests/test_v3_phase8b_sim2real_and_external_audit.py
```
- **预期输出**：
  - `4 passed`；
  - 双板 `manufacturing_validation.status == "PASS"`、14 层 Gerber 齐备、Board B 含 4 颗强制 `TP_*` 与 `TP5552 (C139523)` 替换 BOM；
  - 外部 `.eprj3` ZIP 审计前后源归档 SHA-256 100% 不变，恶意 `../` 路径穿越条目被立即拦截。

---

### 案例 8：多品牌示波器 `.csv` 原始波形直连 FFT 解析 & Bench-to-SPICE 自动反演
- **验证目标**：读取普源 Rigol / 泰克 Tektronix / 是德 Keysight 导出 `.csv` 波形，自动计算 Hann 窗 FFT 总谐波失真（THD）与平顶削波/振荡特征，并直连 9 组 `ngspice-47` 物理故障假设库完成 Top-1 根因反演与返修建议输出。
- **执行命令**：
```powershell
.venv\Scripts\pytest.exe -v tests/test_v3_phase9a_oscilloscope_csv_debug.py
```
- **预期输出**：
  - `5 passed`；
  - 3 组故障波形（`LM358` 顶轨削波 THD `~25%`、偏置分压跌落、`R_F` 错贴小 10×）及健康基线 100% Top-1 精准命中；
  - MCP 工具 #13 `diagnose_oscilloscope_csv` 端到端握手与调用返回 `PASS`。

---

### 案例 9：逐级精密噪声/温漂误差预算 + 野生多页/混合信号 `.eprj3` 批量体检（W1/W2/W3）
- **验证目标**：验证 4 源逐级噪声预算与 `ngspice-47 .noise` 偏差 `< 1%`（实测 `0.02%`）、`-20°C~+85°C` 零漂移运放温漂对比；并运行野生 `.eprj3` 3 组压测验证跨页聚合、欧标 `4k7/4n7/0.1u`、电源别名推断、数字外围安全隔离与工业双电源健康板 **0 误报**。
- **执行命令**：
```powershell
.venv\Scripts\python.exe -m engine.error_budget_analyzer
.venv\Scripts\python.exe -m engine.wild_eprj3_bench
```
- **预期输出**：
  - `error_budget_analyzer` 输出 `RSS=49.922 uVrms vs ngspice=49.911 uVrms (0.02% err)` 并刷新 `outputs/precision_error_budget_chart.png`；
  - `wild_eprj3_bench` 输出 `[WILD-EPRJ3] Cases=3 | Assertions=3/3 | Immutable=True | FormatValid=True | ZeroFP=True`（W1/W2 精准拦截，W3 0 缺陷 0 误报 `PASS`）。

---

## 三、全量一键回归与相关文档索引

```powershell
# 运行全栈离线回归门禁（涵盖 Phase 1 - Phase 9C 全部 92 项测试）
.venv\Scripts\pytest.exe -v

# 启动零依赖标准 MCP Server（列出全部 14 个工具 Schema）
.venv\Scripts\python.exe -m engine.mcp_server --list-tools

# 重新生成并打开零依赖 7-Tab 离线工程看板
.venv\Scripts\python.exe -m engine.dashboard_gen
Start-Process outputs\dashboard.html
```

- **离线工程看板**：[`outputs/dashboard.html`](outputs/dashboard.html)
- **野生 `.eprj3` 实战体检汇总**：[`outputs/wild_eprj3_audit_summary.md`](outputs/wild_eprj3_audit_summary.md)
- **双板 Sim-to-Real 实验室点测核对表**：[`outputs/sim_to_real_bench_checklist.md`](outputs/sim_to_real_bench_checklist.md)
- **v1.0 成板与视觉审板明细附表**：[`outputs/acceptance_summary.md`](outputs/acceptance_summary.md)
- **多厂商模型兼容性档案**：[`COMPATIBILITY.md`](COMPATIBILITY.md)
- **Agent 技能卡与仓库规范**：[`SKILL.md`](SKILL.md) / [`AGENTS.md`](AGENTS.md)
- **2.5 分钟演示分镜脚本**：[`docs/DEMO_SCRIPT.md`](docs/DEMO_SCRIPT.md)
