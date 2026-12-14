# AFE-Pilot v3.0.0 目标验收总表与可运行案例手册（ACCEPTANCE.md）

本文件为 **AFE-Pilot v3.0.0** 的官方立项目标验收台账与零门槛复现指南。所有实测数据均由本机真实 `ngspice-47`、`JLCEDA Pro 4.1.126` CLI 与 `pytest` 产出，严禁虚构未实测数据；v1.0 三组全链路成板与 PCB 视觉审板明细附表见 [`outputs/acceptance_summary.md`](outputs/acceptance_summary.md)，五大核心数字独立物理审计口径见 [`outputs/s3_physical_audit.md`](outputs/s3_physical_audit.md)。

---

## 一、立项目标 vs 实测验收总表（Phase 1 – Phase 11E，v3.0.0 定型）

| # | 立项目标项 | 核心实现模块 | 真实实测数据 | 一键复现命令 | 仓库内证据路径 |
| :---: | :--- | :--- | :--- | :--- | :--- |
| 1 | **立创分层硬件白名单 & 物理 SPICE 模型** | [`configs/jlc_basic_parts.json`](configs/jlc_basic_parts.json)<br>[`models/opamp_models.lib`](models/opamp_models.lib)<br>[`models/ina_models.lib`](models/ina_models.lib)<br>[`models/afe_aux_models.lib`](models/afe_aux_models.lib) | v4.0.0 共 **40 颗**立创 CLI 实测料号（严格冻结）；全部运放/仪放含轨限幅、带宽与噪声行为模型，`.op/.ac/.noise` 冒烟 100% 收敛 | `.venv\Scripts\pytest.exe -v tests/test_v2_whitelist.py` | [`configs/jlc_basic_parts.json`](configs/jlc_basic_parts.json)<br>[`outputs/jlc_whitelist_verify_report.json`](outputs/jlc_whitelist_verify_report.json) |
| 2 | **SPICE 物理自愈闭环（削波/偏置/带宽）** | [`engine/calc_afe.py`](engine/calc_afe.py)<br>[`engine/netlist_gen.py`](engine/netlist_gen.py)<br>[`engine/afe_loop.py`](engine/afe_loop.py) | 5V / 50× / 84mVpp 场景下：`LM358` 暴露 3.50V 顶轨削波（THD `23.96%`），第 2 轮自动切换 `MCP6002` 自愈通过（增益 `49.44×`、fc `997.7 Hz`、THD `0.13%`） | `.venv\Scripts\python.exe -m engine.afe_loop --demo-self-heal` | [`outputs/iter01_fail_transient_plot.png`](outputs/iter01_fail_transient_plot.png)<br>[`outputs/transient_plot.png`](outputs/transient_plot.png)<br>[`outputs/sim_report.json`](outputs/sim_report.json) |
| 3 | **工业量产级 `.noise` 与 100 次蒙特卡洛寻优** | [`engine/monte_carlo.py`](engine/monte_carlo.py) | 基于 $R^2$ 敏感度排序仅定向升级 4 颗关键阻容为 1%，联合良率由 `60%–65%` 跃升至 **`98.0%`**，较全板盲升 1% 节省 `66.9%` 无源 BOM 成本 | `.venv\Scripts\pytest.exe -v tests/test_monte_carlo.py` | [`outputs/mc_yield_hist.png`](outputs/mc_yield_hist.png)<br>[`outputs/mc_cost_yield_report.json`](outputs/mc_cost_yield_report.json) |
| 4 | **多拓扑专业仿真引擎（INA / TIA / 50Hz Notch）** | [`engine/spec_parser.py`](engine/spec_parser.py)<br>[`engine/topologies.py`](engine/topologies.py) | 3 种独立拓扑全部通过 `ngspice-47` 实测：`ina_afe` 严格经 `pin_map` 解耦；`tia_afe` 自动检出欠补偿峰化并给稳定 `Cf`；`notch_50hz` 50Hz 陷波深度 `≥ 20 dB` | `.venv\Scripts\pytest.exe -v tests/test_v2_topologies_and_pareto.py` | [`engine/topologies.py`](engine/topologies.py)<br>[`tests/test_v2_topologies_and_pareto.py`](tests/test_v2_topologies_and_pareto.py) |
| 5 | **平行三分支帕累托成本-性能博弈** | [`engine/pareto_explorer.py`](engine/pareto_explorer.py) | 5V 自动剔除 `vcc_min=10V` 的 `NE5532`；淘汰削波 `LM358`（`¥0.69`）；推荐 `MCP6002`（`¥2.14` / 良率 `96.0%`）；精密点 `OPA2376`（`¥13.89` / `100.0%`） | `.venv\Scripts\python.exe -m engine.pareto_explorer` | [`outputs/pareto_frontier.png`](outputs/pareto_frontier.png)<br>[`outputs/pareto_report.json`](outputs/pareto_report.json) |
| 6 | **嘉立创 CLI 原理图/PCB 成板与视觉审板** | [`engine/jlc_cli.py`](engine/jlc_cli.py)<br>[`engine/eda_bridge.py`](engine/eda_bridge.py)<br>[`engine/visual_auditor.py`](engine/visual_auditor.py) | Case A/B/C 3 组差异化工程均达 **ERC=0 / 网表 0 差异 / PCB DRC=0 / 飞线=0** 并导出 Gerber/BOM/CPL；视觉审板由 0 分自愈至 **100/100** | `.venv\Scripts\pytest.exe -v tests/test_eda_bridge.py tests/test_visual_auditor.py` | [`outputs/acceptance_summary.md`](outputs/acceptance_summary.md)<br>[`outputs/afe_mcp6002_5v_g50_fc1k/visual_audit/before_after_comparison.png`](outputs/afe_mcp6002_5v_g50_fc1k/visual_audit/before_after_comparison.png) |
| 7 | **ADS1115 软硬联合校准 & 上电调试手册** | [`engine/firmware_cal_gen.py`](engine/firmware_cal_gen.py)<br>[`engine/debug_guide_gen.py`](engine/debug_guide_gen.py) | 生成 C99/Python 校准驱动（ADS1115 `0xC0E3`），消除 E24 标称偏差（`-1.12%`）后理想 16-bit 量化残差约 **`0.010%`**（实物误差下界见 S3 审计）；`TP_SMD_5015` 强制覆写 `TP_*` | `.venv\Scripts\pytest.exe -v tests/test_v2_phase3_cal_critic_memory.py` | [`outputs/calibration_report.json`](outputs/calibration_report.json)<br>[`outputs/debug_manual.md`](outputs/debug_manual.md)<br>[`outputs/s3_physical_audit.md`](outputs/s3_physical_audit.md) |
| 8 | **红队规则审查 & 跨任务长期记忆库** | [`engine/red_team_critic.py`](engine/red_team_critic.py)<br>[`engine/memory_store.py`](engine/memory_store.py) | 拦截 X7R 滤波、欠压运放、非轨到轨风险与非法 `U?` 位号；长期记忆将二次大摆幅自愈从 2 轮缩至 **1 轮直通**；Phase 11D 起全量测试零写脏仓库 | `.venv\Scripts\pytest.exe -v tests/test_v2_phase3_cal_critic_memory.py` | [`outputs/red_team_report.json`](outputs/red_team_report.json)<br>[`memory/lessons_learned.json`](memory/lessons_learned.json) |
| 9 | **存量 `.eprj3` 只读隔离体检与自动重构** | [`engine/project_auditor.py`](engine/project_auditor.py)<br>[`engine/audit_refactor.py`](engine/audit_refactor.py) | 源 `.eprj3` 全树 SHA-256 100% 不变；1 轮收敛，缺陷 **`14 → 0`**（`LM358→MCP6002`、`X7R→C0G`、`U?→TP_*`）、Red-Team/Visual 均 **`100/100`**、`format validate = ok` | `.venv\Scripts\pytest.exe -v tests/test_v2_phase4_audit_refactor.py` | [`outputs/audit_before_after.png`](outputs/audit_before_after.png)<br>[`outputs/audit_refactor_summary.md`](outputs/audit_refactor_summary.md) |
| 10 | **零依赖 MCP Server / 极简 3 图看板 / 兼容档案** | [`engine/mcp_server.py`](engine/mcp_server.py)<br>[`engine/dashboard_gen.py`](engine/dashboard_gen.py)<br>[`tests/run_benchmark_case.py`](tests/run_benchmark_case.py) | 纯标准库 stdio JSON-RPC 2.0 冻结 **14 个**工具；v3.0.0 看板收束至 **3 张核心杀手图**零 CDN；Google Case A 实测 PASS，其余 4 厂商诚实标 `PENDING` | `.venv\Scripts\pytest.exe -v tests/test_v2_phase5_dashboard_and_docs.py tests/test_v3_phase6a_mcp_and_acceptance.py` | [`outputs/dashboard.html`](outputs/dashboard.html)<br>[`COMPATIBILITY.md`](COMPATIBILITY.md)<br>[`SKILL.md`](SKILL.md) |
| 11 | **国产平替 SMT 换料费帕累托 & 动态入库引擎** | [`engine/pareto_explorer.py`](engine/pareto_explorer.py)<br>[`engine/part_onboarder.py`](engine/part_onboarder.py) | 40 颗 CLI 实测料号（含国产 `TP5552`/`GS8552`/`COS722`）；建模扩展库 ¥20 换料费；`part_onboarder.py` 4 重校验 + `ngspice-47` 冒烟门禁 | `.venv\Scripts\pytest.exe -v tests/test_v3_phase6b_hardware_and_onboarder.py` | [`outputs/pareto_frontier_domestic_smt.png`](outputs/pareto_frontier_domestic_smt.png)<br>[`outputs/pareto_domestic_smt_summary.md`](outputs/pareto_domestic_smt_summary.md) |
| 12 | **PCB 高阻寄生反标 SPICE & Bench-to-SPICE 反演** | [`engine/parasitic_backannotator.py`](engine/parasitic_backannotator.py)<br>[`engine/bench_debugger.py`](engine/bench_debugger.py) | TIA 长走线寄生 `27.48 pF` 诱发 `+2.94 dB` 峰化并自动补偿自愈至 **`0.14 dB`**；Bench-to-SPICE 9 假设并行反演 **100% Top-1 命中** | `.venv\Scripts\pytest.exe -v tests/test_v3_phase7a_parasitics_and_bench_debug.py` | [`outputs/post_layout_parasitic_bode.png`](outputs/post_layout_parasitic_bode.png)<br>[`outputs/bench_diagnosis_demo_report.json`](outputs/bench_diagnosis_demo_report.json) |
| 13 | **多拓扑成板扩展 & ADC 电荷反冲双目标闭环** | [`engine/eda_bridge.py`](engine/eda_bridge.py)<br>[`engine/adc_driver_loop.py`](engine/adc_driver_loop.py) | `ina_afe`/`tia_afe`/`notch_50hz` 确定性布局与 `TP_*`；`ngspice-47` 联合寻优同时满足 **反冲 `< 0.5 LSB`** 与 **保持相 `PM ≥ 45°`** | `.venv\Scripts\pytest.exe -v tests/test_v3_phase7b_multitopo_board_and_adc_driver.py` | [`outputs/adc_kickback_settling.png`](outputs/adc_kickback_settling.png)<br>[`outputs/adc_kickback_report.json`](outputs/adc_kickback_report.json) |
| 14 | **24 变异体全链路故障注入召回压测** | [`engine/mutation_benchmark.py`](engine/mutation_benchmark.py) | 6 大维度 × 4 物理故障变异体全跑真实引擎：检出 **`24/24 (100.0%)`**、修复/拦截 **`24/24 (100.0%)`** | `.venv\Scripts\pytest.exe -v tests/test_v3_phase8a_mutation_and_dashboard.py` | [`outputs/mutation_recall_chart.png`](outputs/mutation_recall_chart.png)<br>[`outputs/mutation_recall_report.json`](outputs/mutation_recall_report.json) |
| 15 | **双板 Sim-to-Real 制造包 & 外部 ZIP 隔离** | [`engine/sim_to_real_pack.py`](engine/sim_to_real_pack.py)<br>[`engine/project_auditor.py`](engine/project_auditor.py) | Board A（`LM358+X7R`）与 Board B（`MCP6002+C0G+4×TP_*`）14 层 Gerber/BOM/CPL 5 重门禁全过；ZIP 只读 SHA-256 与 Zip-Slip 防护 | `.venv\Scripts\pytest.exe -v tests/test_v3_phase8b_sim2real_and_external_audit.py` | [`outputs/sim_to_real/sim_to_real_pack_report.json`](outputs/sim_to_real/sim_to_real_pack_report.json)<br>[`outputs/sim_to_real_bench_checklist.md`](outputs/sim_to_real_bench_checklist.md) |
| 16 | **多品牌示波器 `.csv` FFT 解析与反演 (MCP #13)** | [`engine/oscilloscope_parser.py`](engine/oscilloscope_parser.py)<br>[`engine/bench_debugger.py`](engine/bench_debugger.py) | 兼容 Rigol/Tektronix/Keysight CSV；非整周期 Hann-FFT THD 误差 `< 0.08%`，直驱 9 假设反演 **100% Top-1 命中** | `.venv\Scripts\pytest.exe -v tests/test_v3_phase9a_oscilloscope_csv_debug.py` | [`outputs/bench_csv_diagnosis_plot.png`](outputs/bench_csv_diagnosis_plot.png)<br>[`outputs/bench_csv_diagnosis_report.json`](outputs/bench_csv_diagnosis_report.json) |
| 17 | **逐级精密噪声/温漂预算 + CSA/负压/ESD (MCP #14)** | [`engine/error_budget_analyzer.py`](engine/error_budget_analyzer.py)<br>[`engine/topologies.py`](engine/topologies.py) | 4 源白噪声 RSS `49.9 µVrms` vs `ngspice .noise` 代码自洽 **`0.02%`**（不含 `1/f`）；`-20°C~+85°C` 零漂温漂对比；扩展 `INA199B1`/`TPS60403`/`USBLC6` | `.venv\Scripts\pytest.exe -v tests/test_v3_phase9b_precision_budget_and_csa.py` | [`outputs/precision_error_budget_chart.png`](outputs/precision_error_budget_chart.png)<br>[`outputs/precision_error_budget_report.json`](outputs/precision_error_budget_report.json) |
| 18 | **野生多页 `.eprj3` 实战体检** | [`engine/wild_eprj3_bench.py`](engine/wild_eprj3_bench.py) | 跨页 `.esch2` 聚合、欧标 `4k7/4n7/0.1u`、电源别名与数字外围安全隔离；W1/W2/W3 **`3/3` 精准判别 + 0 误报** | `.venv\Scripts\pytest.exe -v tests/test_v3_phase9c_wild_eprj3_and_sync.py` | [`outputs/wild_eprj3_audit_report.json`](outputs/wild_eprj3_audit_report.json)<br>[`outputs/wild_eprj3_audit_summary.md`](outputs/wild_eprj3_audit_summary.md) |
| 19 | **生态一键体检 (Doctor) & 7 厂商 Schema 严审** | [`engine/afe_doctor.py`](engine/afe_doctor.py)<br>[`engine/mcp_schema_linter.py`](engine/mcp_schema_linter.py) | 端到端 stdio 握手验证 14 工具就绪；5 客户端一键脱敏配置；7 厂商 Function Calling 严审 **`0 Error / 0 Warning`**；压测零额度预检与熔断 | `.venv\Scripts\pytest.exe -v tests/test_v3_phase10a_doctor_and_schema_lint.py` | [`outputs/mcp_schema_audit_report.json`](outputs/mcp_schema_audit_report.json) |
| 20 | **S0 决策账本 / Agent 编排 & S6 10 任务评测骨架** | [`engine/decision_ledger.py`](engine/decision_ledger.py)<br>[`engine/agent_runner.py`](engine/agent_runner.py)<br>[`configs/eval_tasks_v3.json`](configs/eval_tasks_v3.json) | 结构化 `decisions.jsonl` 双向验证；14 MCP 工具返回载荷瘦身；10 任务评测骨架支持 `--mode model\|script`、`--memory off` 默认对照与断点续跑 | `.venv\Scripts\pytest.exe -v tests/test_v3_phase11a_agent_ledger_and_eval.py` | [`outputs/test_suite_audit.md`](outputs/test_suite_audit.md)<br>[`configs/eval_tasks_v3.json`](configs/eval_tasks_v3.json) |
| 21 | **S1 无模板原生网表 ↔ SPICE 双会话冷重开闭环** | [`engine/netlist_translator.py`](engine/netlist_translator.py)<br>[`engine/netlist_diff.py`](engine/netlist_diff.py)<br>[`engine/native_closed_loop.py`](engine/native_closed_loop.py) | 零模板直译 `.eprj3` 真实暴露反接 `IN+/IN-` 与断线；数字件显式打桩；语义 Diff Intent Guard `0` 越界改动；真机 `lceda-pro 4.1.126` 双独立会话冷重开通过 | `.venv\Scripts\pytest.exe -v tests/test_v3_phase11b_native_netlist_closed_loop.py` | [`outputs/s1_closed_loop/s1_suite_summary.md`](outputs/s1_closed_loop/s1_suite_summary.md) |
| 22 | **S2 容性负载 Middlebrook 稳定性 & 模型可信度台账** | [`engine/stability_analyzer.py`](engine/stability_analyzer.py)<br>[`configs/spice_model_provenance.json`](configs/spice_model_provenance.json) | `MCP6002 + 10 nF` 断环 `PM 18.22° → 60.38°`、50 mV 阶跃过冲 `58.55% → 7.43%`；22 颗模型诚实分级（国产代理强制 `proxy_degraded_confidence`） | `.venv\Scripts\pytest.exe -v tests/test_v3_phase11c_stability_and_provenance.py` | [`outputs/s2_stability_r_iso_comparison.png`](outputs/s2_stability_r_iso_comparison.png)<br>[`outputs/s2_stability_report.json`](outputs/s2_stability_report.json) |
| 23 | **S3 独立留出集/AST 变异/物理审计 & S4/S5/S7 封板** | [`engine/holdout_eval_suite.py`](engine/holdout_eval_suite.py)<br>[`engine/physics_mutation_audit.py`](engine/physics_mutation_audit.py)<br>[`engine/confidence_layer.py`](engine/confidence_layer.py)<br>[`engine/afe_demo.py`](engine/afe_demo.py) | 28 样本留出集 **`Recall 100% / FPR 0.0%`**；AST 代码变异 **`89.13%`** 杀死率；S4 置信度与缺参阻断；`afe_demo golden` 6 秒纯离线出报告；**128 项 `pytest` 全绿零脏文件** | `.venv\Scripts\pytest.exe -v tests/test_v3_phase11d_evidence_credibility.py tests/test_v3_phase11e_golden_demo_and_v3_freeze.py` | [`outputs/golden_demo_report.html`](outputs/golden_demo_report.html)<br>[`outputs/s3_physical_audit.md`](outputs/s3_physical_audit.md)<br>[`configs/community_blind_manifest.json`](configs/community_blind_manifest.json) |

---

## 二、10 个零门槛可运行案例（复制即跑）

### 环境前置检查
```powershell
.venv\Scripts\python.exe --version
ngspice -v
```
> 以下案例全部可在数秒至十余秒内完成，严格隔离写盘，跑完后 `git status -s` 零脏文件。

### 案例 1：5V 单电源大摆幅顶轨削波物理自愈（`LM358 → MCP6002`）
```powershell
.venv\Scripts\pytest.exe -v -s tests/test_afe_loop.py -k "test_self_heal_lm358_rail_clipping_to_mcp6002"
```

### 案例 2：5V 三分支帕累托成本-性能-良率博弈（自动剔除 `NE5532`）
```powershell
.venv\Scripts\python.exe -m engine.pareto_explorer
```

### 案例 3：多拓扑真实 `ngspice-47` 物理仿真（`INA333` 仪放 / 光电 `TIA` / `50Hz` 陷波）
```powershell
.venv\Scripts\pytest.exe -v tests/test_v2_topologies_and_pareto.py -k "topology"
```

### 案例 4：存量多缺陷 `.eprj3` 工程只读隔离反向体检与自动重构（`14 → 0` 缺陷）
```powershell
.venv\Scripts\pytest.exe -v tests/test_v2_phase4_audit_refactor.py
```

### 案例 5：PCB 高阻寄生反标 SPICE 自愈 + Bench-to-SPICE 实板探针故障反演
```powershell
.venv\Scripts\pytest.exe -v tests/test_v3_phase7a_parasitics_and_bench_debug.py
```

### 案例 6：24 变异体模拟电路全链路故障注入召回压测（`24/24 = 100.0%`）
```powershell
.venv\Scripts\python.exe -m engine.mutation_benchmark
```

### 案例 7：双板 Sim-to-Real 投板制造包 5 重门禁校验 & 外部 `.eprj3` ZIP 只读隔离审计
```powershell
.venv\Scripts\pytest.exe -v tests/test_v3_phase8b_sim2real_and_external_audit.py
```

### 案例 8：多品牌示波器 `.csv` 原始波形直连 FFT 解析 & Bench-to-SPICE 自动反演
```powershell
.venv\Scripts\pytest.exe -v tests/test_v3_phase9a_oscilloscope_csv_debug.py
```

### 案例 9：精密噪声/温漂误差预算 + 野生多页 `.eprj3` 压测 + S3 独立留出集与 AST 变异审计
```powershell
.venv\Scripts\python.exe -m engine.error_budget_analyzer
.venv\Scripts\python.exe -m engine.wild_eprj3_bench
.venv\Scripts\python.exe -m engine.holdout_eval_suite
.venv\Scripts\python.exe -m engine.physics_mutation_audit
```

### 案例 10：v3.0.0 3 分钟离线一键 Golden Demo（含 `REPLAY_RECORDED_SESSION`、`decisions.jsonl` 与 S4 置信度标签）
```powershell
.venv\Scripts\python.exe -m engine.afe_demo golden
Start-Process outputs\golden_demo_report.html
```

---

## 三、全量一键回归与相关文档索引

```powershell
# 运行全栈回归门禁（涵盖 Phase 1 - Phase 11E 全部 128 项测试，跑完零脏文件）
.venv\Scripts\pytest.exe -v

# 一键环境体检与 14 MCP 工具 stdio 握手校验
.venv\Scripts\python.exe -m engine.afe_doctor

# 重新生成并打开极简 3 图离线工程看板
.venv\Scripts\python.exe -m engine.dashboard_gen
Start-Process outputs\dashboard.html
```

- **单文件离线 Golden Demo 报告**：[`outputs/golden_demo_report.html`](outputs/golden_demo_report.html)
- **v3.0.0 极简 3 图工程看板**：[`outputs/dashboard.html`](outputs/dashboard.html)
- **五大核心数字独立物理审计**：[`outputs/s3_physical_audit.md`](outputs/s3_physical_audit.md)
- **锁定依赖清单**：[`requirements-lock.txt`](requirements-lock.txt)
- **多厂商模型兼容性档案（零伪造）**：[`COMPATIBILITY.md`](COMPATIBILITY.md)
- **Agent 技能卡与仓库规范**：[`SKILL.md`](SKILL.md) / [`AGENTS.md`](AGENTS.md)
- **演示视频分镜脚本**：[`docs/DEMO_SCRIPT.md`](docs/DEMO_SCRIPT.md)
