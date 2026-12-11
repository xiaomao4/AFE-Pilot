# AFE-Pilot v2.0 存量 `.eprj3` 工程反向体检与自动重构报告

- **原始工程（只读隔离）**：`C:/Users/93528/.gemini/antigravity/scratch/jlceda-ai-warmup/workspace/audit_samples/legacy-bad-afe-sample/legacy-bad-afe-sample.eprj3`（SHA-256 哈希前后 100% 一致：`True`）
- **隔离克隆工程**：`C:/Users/93528/.gemini/antigravity/scratch/jlceda-ai-warmup/workspace/audit_refactor/refactored-legacy-bad-afe-sample-20261210_132451_151128/refactored-legacy-bad-afe-sample-20261210_132451_151128.eprj3`
- **执行模式**：`offline` | **收敛轮次**：`1` / `3` | **最终状态**：**`PASS`**
- **记忆库命中**：`['red_team_filter_cap_must_be_c0g', 'spice_self_heal_avoid_lm358_single_supply_large_swing', 'audit_refactor_avoid_lm358_single_supply_large_swing', 'audit_refactor_filter_cap_must_be_c0g', 'audit_refactor_force_tp_designator_prefix']` | **新沉淀经验**：`['audit_refactor_avoid_lm358_single_supply_large_swing', 'audit_refactor_filter_cap_must_be_c0g', 'audit_refactor_force_tp_designator_prefix']`

## 一、修复前后核心指标逐项对比

| 维度 | 修复前 (Before) | 修复后 (After) | 变化说明 |
| :--- | :--- | :--- | :--- |
| 综合体检结论 | **FAIL** (14 项缺陷) | **PASS** (0 项缺陷) | 全部三重门禁清零 |
| 主运放器件 | `LM358` | `MCP6002` | 轨到轨替换消除顶轨削波 |
| 滤波电容材质 (`C_SK1/C_SK2`) | `X7R` / `X7R` | `C0G` / `C0G` | Class-II X7R → Class-I C0G/NP0 |
| 测试点位号 (`TP_*`) | `['U?']` | `['TP_GND', 'TP_S1', 'TP_VBIAS', 'TP_VOUT']` | 强制覆写 `U?` 并补全 4 关键测试点 |
| 瞬态削波 & THD | 削波=True, THD=`22.04%` | 削波=False, THD=`0.108%` | 波形失真彻底消除 |
| 通带 SNR | `84.98 dB` | `90.65 dB` | 信噪比显著提升 |
| 蒙特卡洛良率 | `56.0%` | `100.0%` | 达到工业量产 `>= 95%` 门槛 |
| 软硬校准精度 | `1.081% (未校准)` | **`0.01514%`** | 软硬联合补偿 `< 0.05%` |
| 红队规则评分 | `0/100` (REJECT) | **`100/100`** (PASS) | 隐藏模拟硬伤清零 |
| 视觉/版图体检 | `10/100` (FAIL) | **`100/100`** (PASS) | 零重叠、零 `U?`、TP 齐全 |
| 嘉立创 CLI 格式校验 | `ok=True` | **`ok=True`** | `lceda-pro 4.1.126 format validate` 0 错误 |
| 总板级 BOM 成本 | `¥1.14` | `¥4.03` | 含 1% 关键件、C0G 与 4 颗 SMD TP |

## 二、增量重构补丁日志

1. **`REPLACE_OPAMP`** — Replace LM358 with R2R MCP6002 (C116706, subPart=MCP6002-I/SN.2) to eliminate rail clipping/supply violation.
2. **`REPLACE_OPAMP`** — Replace LM358 with R2R MCP6002 (C116706, subPart=MCP6002-I/SN.1) to eliminate rail clipping/supply violation.
3. **`UPGRADE_FILTER_DIELECTRIC`** — Upgrade active filter cap C_SK1 from X7R to 0805 C0G/NP0 (C49326666).
4. **`UPGRADE_FILTER_DIELECTRIC`** — Upgrade active filter cap C_SK2 from X7R to 0805 C0G/NP0 (C49326666).
5. **`UPGRADE_CRITICAL_RESISTOR`** — Upgrade critical resistor R_F from 5% to 0805 1% Basic Part (C17414).
6. **`UPGRADE_CRITICAL_RESISTOR`** — Upgrade critical resistor R_G from 5% to 0805 1% Basic Part (C17414).
7. **`UPGRADE_CRITICAL_RESISTOR`** — Upgrade critical resistor R_SK1 from 5% to 0805 1% Basic Part (C17414).
8. **`UPGRADE_CRITICAL_RESISTOR`** — Upgrade critical resistor R_SK2 from 5% to 0805 1% Basic Part (C17414).
9. **`RENAME_TEST_POINT`** — Force-rewrite illegal TP_SMD_5015 designator 'U?' -> 'TP_VOUT'.
10. **`ADD_TEST_POINT`** — Add missing bench test point TP_VBIAS (C2906768) on net VBIAS.
11. **`ADD_TEST_POINT`** — Add missing bench test point TP_S1 (C2906768) on net S1_OUT.
12. **`ADD_TEST_POINT`** — Add missing bench test point TP_GND (C2906768) on net GND.
13. **`GENERATE_CALIBRATION`** — Generate ADS1115 C/Python joint calibration driver (error < 0.05%) and update debug manual.
