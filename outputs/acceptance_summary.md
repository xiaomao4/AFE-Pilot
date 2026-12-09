# 多级模拟前端（AFE）SPICE + 视觉双闭环自动设计 Agent — v1.0 总验收汇总表

- **项目根目录**：`C:/Users/93528/.gemini/antigravity/scratch/jlceda-ai-warmup`
- **工具链基线**：`ngspice-47`、`Python 3.11.9`（`.venv`）、`JLCEDA Pro 4.1.126.e878aa07`（`HALF_OFFLINE`）
- **自动化单元测试门禁**：`.venv\Scripts\pytest.exe -v` — **`17 passed`（0 failed）**

---

## 一、3 组差异化端到端回归用例横向验收总表（`tests/run_regression.py`）

三组用例均走完「确定性算参 → `ngspice` `.op/.ac/.noise/.tran` 仿真/自愈 → 嘉立创 CLI 独立工程原理图/PCB/铺地/DRC 清零 → 导出 Gerber/BOM/CPL/2D 图」全链路，所有产物严格隔离存放在 `outputs/regression/<case_id>/`，互不覆盖。

| 验收维度 | Case A（常规基准）<br>`case_a_baseline_5v_g20_fc1k` | Case B（物理自愈高光）<br>`case_b_selfheal_5v_g50_fc1k` | Case C（量产优化）<br>`case_c_massprod_3v3_g50_fc5k` |
| :--- | :--- | :--- | :--- |
| **目标规格** | `5.0V` / `Vbias 2.5V` / `20×` / `1 kHz` / `50 mVpp` | `5.0V` / `Vbias 2.5V` / `50×` / `1 kHz` / `84 mVpp` | `3.3V` / `Vbias 1.65V` / `50×` / `5 kHz` / `40 mVpp` |
| **运放与迭代轮次** | `MCP6002`（1 轮直通） | `LM358` → **自愈切换 `MCP6002`**（2 轮收敛） | `MCP6002`（1 轮直通 + 2 轮 MC 寻优） |
| **关键阻容标称值** | `R_f=82kΩ`, `R_g=4.3kΩ`, `C_in=470nF`<br>`R_sk1=30kΩ`, `R_sk2=18kΩ`, `C_sk1=10nF`, `C_sk2=4.7nF` | `R_f=330kΩ`, `R_g=6.8kΩ`, `C_in=470nF`<br>`R_sk1=30kΩ`, `R_sk2=18kΩ`, `C_sk1=10nF`, `C_sk2=4.7nF` | `R_f=330kΩ`, `R_g=6.8kΩ`, `C_in=220nF`<br>`R_sk1=13kΩ`, `R_sk2=7.5kΩ`, `C_sk1=4.7nF`, `C_sk2=2.2nF` |
| **实测增益（误差）** | **`20.043×`**（`+0.21%`） | **`49.440×`**（`-1.12%`） | **`49.483×`**（`-1.03%`） |
| **实测 $f_{-3\text{dB}}$（误差）** | **`998.38 Hz`**（`-0.16%`） | **`997.67 Hz`**（`-0.23%`） | **`4856.50 Hz`**（`-2.87%`） |
| **瞬态摆幅 / THD** | `1.009 Vpp` / **`0.123%`** | Iter1 削波 `2.936 Vpp / 23.96%`<br>→ Iter2 **`4.183 Vpp / 0.129%`** | `1.993 Vpp` / **`0.114%`** |
| **通带底噪 / SNR** | `17.24 μVrms` / **`86.32 dB`** | `43.36 μVrms` / **`90.66 dB`** | `95.56 μVrms` / **`77.35 dB`** |
| **100 次蒙特卡洛良率** | 未启用（常规模式） | 未启用（单独验证 `65% → 98%`） | **`60.0% → 98.0%`**（仅升 4 颗件：`C_sk2, R_sk1, R_f, R_sk2`；无源 BOM `¥0.224`，较全 1% `¥0.676` **省 66.86%**） |
| **原理图 ERC / 网表** | `ERC Error = 0` / **`0` 差异（28/28）** | `ERC Error = 0` / **`0` 差异（28/28）** | `ERC Error = 0` / **`0` 差异（28/28）** |
| **PCB DRC / 未布飞线** | **`DRC = 0`** / **`0` 飞线**（18/18 器件） | **`DRC = 0`** / **`0` 飞线**（18/18 器件） | **`DRC = 0`** / **`0` 飞线**（18/18 器件） |
| **制板生产文件** | `gerber.zip` (`41.7 KB`) / `BOM` / `CPL` | `gerber.zip` (`41.7 KB`) / `BOM` / `CPL` | `gerber.zip` (`41.7 KB`) / `BOM` / `CPL` |
| **独立工程与输出路径** | `outputs/regression/case_a_baseline_5v_g20_fc1k/` | `outputs/regression/case_b_selfheal_5v_g50_fc1k/` | `outputs/regression/case_c_massprod_3v3_g50_fc5k/` |
| **端到端总耗时 / 结论** | `107.31 s` — **PASS** | `85.51 s` — **PASS** | `90.85 s` — **PASS** |

- 回归汇总 JSON：`outputs/regression/regression_summary.json`（3/3 全通过，总耗时 `283.68 s`，残留 CLI 会话数 `0`）

---

## 二、第二重闭环：多模态视觉审板与自愈复验（像素 ROI 零误报加固后）

在隔离克隆工程 `afe-visual-audit-demo-20261209_190123.eprj3` 上故意注入去耦过远、丝印压焊盘、排针歪斜及缺失极性丝印等超越原生 DRC 的工程缺陷，经像素 ROI 掩码（严格限定真实 `pads` + `vias`，排除盖阻焊油墨的普通走线）复验：

| 检验维度 | 修复前（Before，缺陷态） | 修复后（After，自愈态） | 结论 |
| :--- | :---: | :---: | :---: |
| **原生 DRC 违规 / 未布飞线** | `0` / `0`（原生 DRC 放行） | **`0` / `0`**（重布线 + 底层铺地完好） | **PASS** |
| **视觉审板结论与得分** | **`FAIL`（0 / 100，14 项缺陷）** | **`PASS`（100 / 100，0 项缺陷）** | **PASS** |
| **几何丝印压焊盘 / 互叠 / 超板框** | `6` / `0` / `0` | **`0` / `0` / `0`** | **PASS** |
| **像素级真实焊盘/过孔接触（标红数）** | `1478 px`（`3` 项标红） | **`0 px`（`0` 项标红，与几何判据 100% 一致）** | **PASS** |
| **去耦电容 `C_DEC → U1.8 (VCC)` 距离** | `20.024 mm`（> 5.0 mm） | **`3.537 mm`**（VCC 焊盘间距 `3.535 mm`） | **PASS** |
| **接口排针歪斜 / 缺失功能丝印** | `1`（`J_IN` 15°） / `6` 处缺失 | **`0` / `0`**（`0°` 归正，补齐 `+5V/VIN/VOUT/GND`） | **PASS** |
| **`.epcb2` 源码校验 (`--lenient true`)** | — | **`ok: true`（`error: 0`）** | **PASS** |

- 关键产物：
  - 对比标注图：`outputs/afe_mcp6002_5v_g50_fc1k/visual_audit/before_after_comparison.png`
  - 修复后 2D 渲染图：`outputs/afe_mcp6002_5v_g50_fc1k/visual_audit/after_pcb_top_2d.png` & `after_pcb_bottom_2d.png`
  - 修复前后审板报告：`outputs/afe_mcp6002_5v_g50_fc1k/visual_audit/before_visual_audit_report.json`、`visual_audit_report.json`、`visual_audit_loop_log.json`

---

## 三、基线演示、单元测试与兼容性索引

- **基础自愈与量产演示产物**：
  - 削波自愈前后波形：`outputs/iter01_fail_transient_plot.png` vs `outputs/transient_plot.png`、`outputs/bode_plot.png`
  - 蒙特卡洛良率直方图：`outputs/mc_yield_hist.png`、`outputs/mc_cost_yield_report.json`
  - 基础成板制板交付包：`outputs/afe_mcp6002_5v_g50_fc1k/manufacturing/`（`gerber.zip`, `bom.xlsx`, `bom_utf8.csv`, `cpl_pick_and_place.xlsx`, `cpl_utf8.csv`）
- **多厂商模型兼容性评测**：见根目录 `COMPATIBILITY.md` 与 `outputs/benchmarks/`
- **单元测试（`pytest -v`）**：覆盖 `test_afe_core.py`（3）、`test_afe_loop.py`（3）、`test_eda_bridge.py`（3）、`test_jlc_whitelist.py`（2）、`test_monte_carlo.py`（2）、`test_visual_auditor.py`（4）— 全部 **17/17 PASS**。
