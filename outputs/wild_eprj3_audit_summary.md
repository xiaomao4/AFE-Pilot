# AFE-Pilot v2.0 野生 `.eprj3` 工程多页/非标实战体检汇总（Phase 9C）

- **生成时间（UTC）**：`2026-12-11T10:52:28.279088+00:00`
- **模式**：`builtin_wild_suite`
- **总计样本数**：`3` · **源工程 SHA-256 全部零改动**：`True` · **`format validate` 全过**：`True` · **预期判别全命中**：`3/3` · **健康工业板 0 误报**：`True`

## 一、野生 `.eprj3` 压测明细对照表

| 用例 | 场景说明 | 页数 | 推断供电轨 / 地别名 | 主运放 & 扩展模拟器件 | 安全隔离数字件 | 实测状态 (预期) | 检出核心缺陷码 | 红队 / 视觉 | SHA-256 不变 |
| :---: | :--- | :---: | :--- | :--- | :---: | :---: | :--- | :---: | :---: |
| **W1** | 多页 MCU + 传感器混合信号板 | 2 | `+5.0V` / `AGND/DGND` | `LM358_BASIC`<br>— | 5 | **FAIL** (预期 `FAIL`) | `CLIPPING_HIGH_RAIL`, `FILTER_CAP_DIELECTRIC_X7R`, `MC_YIELD_LOW`, `NON_R2R_LARGE_SWING_RISK`, `THD_EXCESSIVE` | 0 / 100 | PASS |
| **W2** | 非标 5V0 电源 + NE5532DR 欠压 + 缺去耦 + U? 位号 | 1 | `+5.0V` / `AGND` | `NE5532`<br>— | 0 | **FAIL** (预期 `FAIL`) | `CLIPPING_HIGH_RAIL`, `CLIPPING_LOW_RAIL`, `MISSING_DECOUPLING_CAP`, `MISSING_TEST_POINTS`, `NON_R2R_LARGE_SWING_RISK` | 0 / 0 | PASS |
| **W3** | 工业双电源精密采集板（TPS60403 + INA199B1 + OPA2333 + C0G — 0 误报基线） | 2 | `+5.0V / -5.0V` / `AGND` | `OPA2333`<br>D_ESD1:USBLC6_2SC6, U_CP:TPS60403, U_CSA:INA199B1 | 0 | **PASS** (预期 `PASS`) | 无（0 缺陷 / 0 误报） | 100 / 100 | PASS |

## 二、批量扫描任意外部 `.eprj3` 目录命令

```powershell
# 运行内置 3 组野生压测样本（W1/W2/W3）
.venv\Scripts\python.exe -m engine.wild_eprj3_bench

# 对任意外部文件夹内全部 .eprj3（ZIP 或解压工程）执行只读隔离批量体检
.venv\Scripts\python.exe -m engine.wild_eprj3_bench --input-dir path\to\external_eprj3_folder
```
