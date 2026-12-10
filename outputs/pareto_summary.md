# AFE-Pilot v2.0 平行多方案帕累托博弈报告

- **设计目标**：`Vcc=5.0V`, `Vin=60.0mVpp`, `G=50x`, `fc=1000Hz`, `Vbias=2.5V`
- **供电硬约束淘汰器件**：NE5532 (Supply Vcc=5.0V < vcc_min_v=10.0V)
- **推荐方案**：`branch_2_balanced`（`MCP6002`）— Best mass-production balance on Pareto frontier: achieves 96.0% yield (>=95%) with 0 clipping and 87.7 dB SNR at lowest passing BOM (¥2.14).

| 分支 | 运放（LCSC） | 阻容与基准配置 | 总 BOM (CNY) | 通带底噪 (µVrms) | SNR (dB) | THD (%) | 削波 | 良率 (%) | 帕累托决策 |
| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| 分支1: 低成本极简 | `LM358` (`C5145450`) | 5% R + 10% X7R C (Divider Vbias) | ¥0.69 | 60.1 | 83.28 | 12.372 | YES | 58.0% | **ELIMINATED** |
| 分支2: 量产均衡 | `MCP6002` (`C116706`) | Selective 1% (C_sk2,R_f,R_sk1,R_sk2) + C0G filter | ¥2.14 | 43.4 | 87.69 | 0.017 | NO | 96.0% | **PARETO_OPTIMAL** (RECOMMENDED) |
| 分支3: 精密低噪 | `OPA2376` (`C46316`) | All 1% R + 1% C0G filter + REF3025 | ¥13.89 | 18.7 | 94.98 | 0.017 | NO | 100.0% | **PARETO_OPTIMAL** |
