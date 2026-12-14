# S1 闭环交付报告：Case S1-2: Swapped U1 IN+/IN- Wiring Fault Recovery (`S1-2`)

- **总体结论**：**`PASS`** · **运行模式**：`archive_dual_session` · **源工程 SHA-256 只读零篡改**：`True`
- **无模板翻译证明**：`netlist_source = native_pin_translated`（`22` 模拟图元直译，`7` 颗外围/数字件显式打桩，`0` 颗未知件）
- **语义网表 Diff + Intent Guard**：`diff_pass = True`（意图外越界改动：`0` 项）

---

## 1. 修复前 vs 冷重开后无模板 SPICE 指标对比

| 物理指标 (`ngspice-47`) | 修复前 (Before) | 冷重开后 (After) |
| :--- | :---: | :---: |
| 仿真判定 (`status`) | **`FAIL`** (`TOPOLOGY_LATCHUP_OR_OPEN_LOOP, CLIPPING_HIGH_RAIL`) | **`PASS`** (`NONE`) |
| 通带增益 (`gain_out_vv`) | `0.0`× (`-100.0%`) | `49.4808`× (`-1.038%`) |
| -3dB 截止频率 (`fc_hz`) | `412.19` Hz | `997.5` Hz |
| 瞬态输出峰峰值 (`vout_pp_v`) | `0.0` V (`[4.97, 4.97]` V) | `4.18241` V (`[0.38347, 4.56588]` V) |
| 总谐波失真 (`thd_pct`) | `None` % | `0.1082` % |
| 集成噪声信噪比 (`snr_total_db`) | `None` dB | `89.428` dB |

![Before vs After Native SPICE Waveform](before_after_waveform.png)

---

## 2. 语义网表差异表 (`netlist_diff.py` + Intent Guard)

| 变更维度 | 位号 / 引脚 | 修复前 (Before) | 冷重开后 (After) | Intent Guard |
| :--- | :--- | :--- | :--- | :---: |
| 网络连线 (REWIRED) | `U1.2` | `S1_INP` | `S1_INN` | PASS |
| 网络连线 (REWIRED) | `U1.3` | `S1_INN` | `S1_INP` | PASS |

---

## 3. 显式数字/外围打桩清单与 S0 决策账本摘要

- **显式打桩器件（共 7 项，零静默跳过）**：`J_IN` (header), `J_OUT` (header), `J_PWR` (header), `TP_GND` (test_point_smd), `TP_S1` (test_point_smd), `TP_VBIAS` (test_point_smd), `TP_VOUT` (test_point_smd)
- **决策账本校验 (`decisions.jsonl`)**：`valid = True`（共 `2` 条：`PASS=1`, `REJECTED=1`）

- `DEC-001` [FAULT_REPAIR_HYPOTHESIS] 选用 `KEEP_ORIGINAL_NETLIST` → 工具客观验证 **`REJECTED`**（Before-repair template-free SPICE & red-team audit detected failures: ['TOPOLOGY_LATCHUP_OR_OPEN_LOOP', 'CLIPPING_HIGH_RAIL'].）
- `DEC-002` [EPRJ3_REFACTOR_PATCH] 选用 `APPLY_NATIVE_WRITEBACK_REPAIR` → 工具客观验证 **`PASS`**（Detected swapped U1 inputs (Pin 3=S1_INN on feedback network, Pin 2=S1_INP); rewiring Pin 2<->Pin 3.）
