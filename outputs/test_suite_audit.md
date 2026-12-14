# AFE-Pilot v3.0 — S3 既有测试套件物理判据与快照审计报告 (`test_suite_audit.md`)

- **审计基线版本**：`v2.4.0`（21 个测试文件，79 个 `def test_*` 函数，参数化展开后共 **97 项** `pytest` 测试用例）
- **审计核心目标**：甄别「真实物理/解析公式判据（Type-P）」、「工程契约与安全隔离门禁（Type-W）」与「静态快照/文档存在性检查（Type-S）」，定位自证循环（Self-Referential Oracle）与工作区写脏隐患，明确下一阶段 **S3 独立解析判据加固** 与 **`mutmut` 变异测试** 目标模块。

---

## 一、97 项基线测试三维分类总览

| 类别代码 | 判据性质定义 | 用例项数 | 占比 | 质量评估 |
| :---: | :--- | :---: | :---: | :--- |
| **Type-P** | **物理仿真 / 解析公式 / 手册边界判据**：真实调用 `ngspice-47` 或几何/频域数学算法，检验轨限幅削波、GBW 滚降、50Hz 陷波深度、TIA 欠补偿峰化、ADC 反冲建立 `< 0.5 LSB`、4 源噪声 RSS 等物理规律。 | **51** | **52.6%** | 主干扎实，但 5 个模块存在容差偏宽或缺少独立闭式手算等式交叉校核。 |
| **Type-W** | **流程契约 / 安全隔离 / 协议 Schema 门禁**：检验 `.eprj3` SHA-256 只读零篡改、Zip-Slip 路径穿越拦截、Gerber/BOM/CPL 缺层拒收、MCP JSON-RPC 2.0 错误码、7 厂商 Schema `0 Error`、熔断器触发。 | **36** | **37.1%** | 边界严密；Step 0 额外补抓了 2 个此前漏测的 MCP Handler 分支并在 Phase 11A 修复。 |
| **Type-S** | **快照比对 / 预生成产物 / 文档字面量检查**：仅断言仓库已落盘 `outputs/*` JSON/PNG/HTML 存在或包含固定数字字面量（如 `"0.01028%"`、`"0xC0E3"`）。 | **10** | **10.3%** | 仅能防文档失步，不能证明物理引擎修改后重算仍正确；需与动态重算解耦。 |
| **合计** | **全库基线（不含 Phase 11A 新增 6 项）** | **97** | **100.0%** | — |

---

## 二、21 个基线测试文件逐项分类台账（精确对齐 97 项）

| # | 测试文件 (`tests/`) | 函数数 | 展开项数 | P | W | S | 关键验证内容与审计批注 |
| :---: | :--- | :---: | :---: | :---: | :---: | :---: | :--- |
| 1 | `test_afe_core.py` | 3 | **3** | 3 | 0 | 0 | `LM358` `VOH <= 3.55V` 正半周削波、`GBW` 滚降；注：`L77` 增益对比引用自身 `gain_actual_db`，待补独立 `1 + R_f/R_g` 闭式重算。 |
| 2 | `test_afe_loop.py` | 3 | **3** | 3 | 0 | 0 | 削波换轨到轨运放自愈、非对称偏置重居中、5V 轨过载降增益闭环。 |
| 3 | `test_eda_bridge.py` | 3 | **3** | 1 | 2 | 0 | 原理图分区布局、`pin_map` 网表比对器抓错脚、结构化 PCB 布局与坐标解码。 |
| 4 | `test_jlc_whitelist.py` | 2 | **2** | 0 | 2 | 0 | 初版双运放 8 脚映射与基础阻容排针字段完整性。 |
| 5 | `test_monte_carlo.py` | 2 | **2** | 2 | 0 | 0 | `.noise` 积分 SNR 与蒙特卡洛灵敏度公差优化；注：`L42` `40 < snr < 120` 区间过宽（跨 80 dB）。 |
| 6 | `test_v2_phase3_cal_critic_memory.py` | 5 | **5** | 2 | 2 | 1 | 校准 `< 0.05%`、红队抓 `X7R`、记忆加速；**缺陷**：未用 `tmp_path`，运行会直接写脏仓库 4 个跟踪文件！ |
| 7 | `test_v2_phase4_audit_refactor.py` | 4 | **4** | 2 | 1 | 1 | 多缺陷 `.eprj3` 重构、`NE5532` 5V 欠压拦截；含 1 项 `test_default_phase4_deliverables_exist_and_valid` 快照检查。 |
| 8 | `test_v2_phase5_dashboard_and_docs.py` | 3 | **3** | 0 | 1 | 2 | `COMPATIBILITY.md` 防伪造门禁（W）；2 项 HTML/README 硬编码快照字符串断言（S）。 |
| 9 | `test_v2_topologies_and_pareto.py` | 5 | **5** | 4 | 1 | 0 | `INA333` 电桥、`TIA` 欠补偿峰化、`50Hz` 双 T 陷波实跑 `ngspice-47` 与帕累托三分支搜索。 |
| 10 | `test_v2_whitelist.py` | 7 | **9** | 5 | 4 | 0 | 参数化实跑新运放、`INA333` 与辅助参考源 `.op/.ac/.noise` 轨钳位烟雾仿真（5P）+ 白名单契约（4W）。 |
| 11 | `test_v3_phase6a_mcp_and_acceptance.py` | 3 | **3** | 0 | 2 | 1 | MCP stdio 协议握手、错误码与记忆隔离（2W）+ 配置文档检查（1S）。 |
| 12 | `test_v3_phase6b_hardware_and_onboarder.py` | 6 | **12** | 9 | 3 | 0 | 7 颗扩展运放 + 电流检测/电荷泵/ESD 真实 SPICE 烟雾（8P）、SMT ¥20 换料费摊销模型（1P）、器件准入拦截（3W）。 |
| 13 | `test_v3_phase7a_parasitics_and_bench_debug.py` | 5 | **5** | 4 | 1 | 0 | PCB 走线寄生电容提取、TIA 寄生峰化自愈、实测探针故障贝叶斯反演（4P）+ MCP 通道（1W）。 |
| 14 | `test_v3_phase7b_multitopo_board_and_adc_driver.py` | 4 | **7** | 2 | 5 | 0 | SAR ADC 开关电容电荷反冲直连失败 vs RC 缓冲 `< 0.5 LSB` 建立（2P）+ 多拓扑成板离线核验（5W）。 |
| 15 | `test_v3_phase8a_mutation_and_dashboard.py` | 3 | **3** | 1 | 0 | 2 | 24 变异体 100% 召回物理基准（1P）+ 看板/验收文档同步快照断言（2S）。 |
| 16 | `test_v3_phase8b_sim2real_and_external_audit.py` | 4 | **4** | 1 | 3 | 0 | 双拓扑真板 Gerber/BOM/CPL 物理一致性（1P）+ 负向注入拒收与外部 `.eprj3` Zip-Slip 只读隔离（3W）。 |
| 17 | `test_v3_phase9a_oscilloscope_csv_debug.py` | 5 | **5** | 3 | 1 | 1 | Rigol/Tek/Keysight CSV 解析与三故障反演（3P）+ MCP 调用（1W）+ 默认交付物存在性快照（1S）。 |
| 18 | `test_v3_phase9b_precision_budget_and_csa.py` | 5 | **5** | 4 | 1 | 0 | 4 源噪声 RSS vs SPICE `.noise`、全温区温漂、`INA199B1` 高边电流检测、`TPS60403` 纹波（4P）+ MCP 调用（1W）。 |
| 19 | `test_v3_phase9c_wild_eprj3_and_sync.py` | 5 | **5** | 2 | 1 | 2 | 野生多页混信号 `.eprj3` 简写阻容/电源别名与零误杀（2P）+ CLI 只读（1W）+ 7-Tab 看板与文档快照（2S）。 |
| 20 | `test_v3_phase10a_doctor_and_schema_lint.py` | 5 | **5** | 0 | 5 | 0 | `afe_doctor` 端到端 stdio 14 工具握手、5 客户端脱敏配置、7 厂商 Schema 严审 `0 Error`、熔断器预检（5W）。 |
| 21 | `test_visual_auditor.py` | 4 | **4** | 4 | 0 | 0 | 器件越界/重叠/去耦过远几何检测、PNG 像素级红黄重叠检测与安全去耦坐标求解（4P）。 |
| — | **总计** | **79** | **97** | **51** | **36** | **10** | **100% 覆盖全部 21 个基线测试文件** |

---

## 三、已识别的 10 项快照测试（Type-S）与工作区污染整改清单

### 3.1 必须隔离改造的“写脏正式跟踪文件”反模式（P0 优先级）
- **问题文件**：`tests/test_v2_phase3_cal_critic_memory.py`
  - `test_pareto_frontier_png_regenerated_cleanly()`（`L32`，Type-S）：无条件重新渲染仓库根目录 `outputs/pareto_frontier.png`；
  - `test_firmware_calibration_driver_and_sub_0p05pct_error()`（`L38`）：未传 `tmp_path`，直接覆写正式 `outputs/calibration_report.json`；
  - `test_eda_bridge_test_points_forced_tp_designators_and_debug_manual()`（`L62`）：未传 `tmp_path`，直接覆写正式 `outputs/debug_manual.md`；
  - `test_red_team_critic_catches_x7r_filter_cap_and_passes_clean_design()`（`L102`）：直接覆写正式 `outputs/red_team_report.json`；
  - `test_long_term_memory_turns_2iter_self_heal_into_1iter_direct_pass()`（`L149`）：污染正式 `memory/lessons_learned.json` 时间戳。
- **S3 改造动作**：全部注入 `pytest` `tmp_path` 夹具写入隔离临时目录，彻底实现全量 `pytest` 运行后 `git status -s` **零脏文件**！

### 3.2 其余 9 项纯快照 / 文档字面量测试（保留用于发版一致性，不计入物理覆盖率）
1. `test_v2_phase4_audit_refactor.py::test_default_phase4_deliverables_exist_and_valid`
2. `test_v2_phase5_dashboard_and_docs.py::test_dashboard_gen_offline_html_metrics_assets_and_sanitization`（注：其中硬编码检查 `"0.01028%"`、`"0xC0E3"`、`"96.0%"` 属于快照字面量）
3. `test_v2_phase5_dashboard_and_docs.py::test_readme_first_line_links_images_and_no_absolute_path_leak`
4. `test_v3_phase6a_mcp_and_acceptance.py::test_phase6a_docs_mcp_configs_and_zero_path_leaks`
5. `test_v3_phase8a_mutation_and_dashboard.py::test_dashboard_html_includes_phase6b_to_8a_assets_and_zero_leaks`
6. `test_v3_phase8a_mutation_and_dashboard.py::test_acceptance_and_readme_phase8a_completeness_and_links`
7. `test_v3_phase9a_oscilloscope_csv_debug.py::test_default_phase9a_deliverables_and_zero_path_leaks`
8. `test_v3_phase9c_wild_eprj3_and_sync.py::test_phase9c_dashboard_integrates_8b_to_9c_and_zero_leaks`
9. `test_v3_phase9c_wild_eprj3_and_sync.py::test_phase9c_acceptance_readme_demo_sync_and_no_memory_pollution`

### 3.3 Step 0 审计已捕获并在 Phase 11A 当场修复的 2 处漏测盲区
1. `engine/mcp_server.py::_tool_simulate_and_heal_afe(topology="standard_afe")`：此前 MCP 测试仅覆盖 `ina_afe`/`notch_50hz`，漏测 `standard_afe` 分支 `KeyError: 'final_report'`（**已在 Phase 11A 修复并纳入全 14 工具实调回归测试**）。
2. `engine/mcp_server.py::_tool_generate_firmware_calibration(generate_debug_manual=True)`：此前测试均传 `generate_debug_manual=False`，漏测 `True` 分支将字典传给 `_rel_or_name()` 抛 `TypeError`（**已在 Phase 11A 修复并纳入回归测试**）。

---

## 四、5 大核心物理模块独立解析判据加固清单（S3 改造目标）

| 序号 | 核心物理模块 | 现存判据薄弱点 | S3 独立数学/手册判据升级标准 |
| :---: | :--- | :--- | :--- |
| **1** | **算参引擎**<br>`engine/calc_afe.py` | `test_afe_core.py:L77` 将 SPICE 通带增益与 `params` 自身预计算的 `gain_actual_db` 比对（若算参公式与 `gain_actual_db` 同步写错会漏检）。 | 直接从落盘 E24 阻容标称值 `R_f, R_g, R_1, R_2, C_1, C_2` 独立按闭式公式重算 $G = 1 + R_f/R_g$、$f_c = \frac{1}{2\pi\sqrt{R_1 R_2 C_1 C_2}}$、$Q = \frac{\sqrt{R_1 R_2 C_1 C_2}}{(R_1+R_2)C_2}$，与 SPICE `.ac` 交叉断言误差 `< 1.5%`。 |
| **2** | **噪声与温漂预算**<br>`engine/error_budget_analyzer.py` | `test_monte_carlo.py:L42` `40 < SNR < 120 dB` 过宽；`test_v3_phase9b:L69` 噪声交叉容差 `< 12%` 偏松；温漂仅验零漂移 `< MCP6002 / 8` 相对不等式。 | ① 按二阶 Butterworth 等效噪声带宽 $\text{ENBW} = \frac{\pi}{2\sqrt{2}} f_c \approx 1.1107 f_c$ 独立积分 4 源功率密度，将 RSS vs `.noise` 容差收紧至 **`< 2.5%`**；<br>② 按手册 $V_{os,25^\circ\text{C}} + |\frac{dV_{os}}{dT}|\Delta T + I_b R_{\text{eq,th}} + \text{TCR}\cdot\Delta T$ 独立手算理论值做 `< 1e-6 V` 精确等式断言。 |
| **3** | **示波器 FFT/THD**<br>`engine/oscilloscope_parser.py` | 现有测试使用 `export_hypothesis_waveform_to_csv` 产波再读回（存在生成与解析同源倾向），仅断言 `THD < 1%` 或 `>= 15%`。 | 构造纯数学已知谐波合成信号 $v(t) = V_0 + A_1\sin(2\pi f_0 t) + A_2\sin(4\pi f_0 t) + A_3\sin(6\pi f_0 t)$（含非整周期采样测试 Hann 窗能量恢复系数），断言提取的 `fundamental_hz`、`vpp_v` 与理论 $\text{THD} = \frac{\sqrt{A_2^2+A_3^2}}{A_1}\times 100\%$ 绝对误差 **`< 0.08%`**。 |
| **4** | **PCB 寄生反标**<br>`engine/parasitic_backannotator.py` | `test_v3_phase7a:L46` 仅检查 `0.2 < c_par_total_pf < 5.0` 宽泛区间。 | 独立代入 IPC-2141 微带线公式（$\varepsilon_r=4.5$、介质厚 $h$、线宽 $w$、焊盘面积平板电容）核验提取精度 `< 1%`，并校验自愈后补偿电容满足极点稳定判据 $C_f \ge \sqrt{\frac{C_{\text{in}}+C_{\text{pd}}+C_{\text{par}}}{2\pi R_f \cdot \text{GBW}}}$ 且相位裕度 $\text{PM} \ge 45^\circ$。 |
| **5** | **SAR ADC 反冲建立**<br>`engine/adc_driver_loop.py` | 仅检查直连 `FAIL`、加 RC 后末态误差 `< 0.5 LSB`。 | 增加开关合闸瞬间电荷重分配初态跌落电压理论校验 $\Delta V(0^+) \approx \frac{C_{\text{sh}}}{C_{\text{filt}} + C_{\text{sh}}}(V_{\text{afe}} - V_{\text{cap0}})$ 及一阶时间常数 $\tau = R_{\text{iso}} \frac{C_{\text{filt}} C_{\text{sh}}}{C_{\text{filt}} + C_{\text{sh}}}$ 解析包络断言。 |

---

## 五、`mutmut` / AST 代码变异测试（Mutation Testing）目标规划

为杜绝“行覆盖率高但断言抓不住算式退化”，下一阶段 S3 将针对以下 **7 个纯物理计算与规则判定核心模块** 执行 `mutmut` / AST 代码级变异测试（区别于 Phase 8A 的电路网表变异基准）：

| 优先级 | 目标源码模块 | 重点变异函数 | 计划注入的 AST 变异算子 | 目标变异杀死率 (Mutation Score) |
| :---: | :--- | :--- | :--- | :---: |
| **P0** | `engine/calc_afe.py` | `calculate_afe_design` | `+ ↔ -`（如 $1+R_f/R_g \to 1-R_f/R_g$）、`* ↔ /`、$2\pi$ 常数偏移、GBW 安全裕量系数扰动 | **$\ge 85\%$** |
| **P0** | `engine/verify_sim.py` | `evaluate_simulation` | `< ↔ <= / >` 门限翻转、VOH/VOL 余量加减号翻转、增益/THD 误差百分比分母替换 | **$\ge 90\%$** |
| **P0** | `engine/error_budget_analyzer.py` | `compute_analytic_4source_noise`、`compute_thermal_drift_budget` | 玻尔兹曼常数 $4kT$ 系数扰动、RSS 平方和漏项、温漂 $\Delta T$ 区间极值丢失 | **$\ge 85\%$** |
| **P1** | `engine/oscilloscope_parser.py` | `extract_channel_features` | Hann 窗幅值补偿系数 `* 2.0` 移除、谐波搜索窗口偏移、平顶削波直方图阈值翻转 | **$\ge 85\%$** |
| **P1** | `engine/parasitic_backannotator.py` | `extract_node_parasitics`、`backannotate_tia_afe` | 走线长度毫米转英寸系数错误、焊盘寄生电容漏加、峰化 `1.5 dB` 自愈触发不等号翻转 | **$\ge 80\%$** |
| **P1** | `engine/adc_driver_loop.py` | `simulate_adc_kickback` | $0.5\text{ LSB}$ 满量程位数 $2^N$ 偏移、采样保持开关导通电阻数量级偏移 | **$\ge 80\%$** |
| **P1** | `engine/red_team_critic.py` | `run_red_team_review` | `X7R` 介质黑名单条件短路、`vcc_min / vcc_max` 越界判定翻转、`TP_*` 强制检查跳过 | **$\ge 90\%$** |
