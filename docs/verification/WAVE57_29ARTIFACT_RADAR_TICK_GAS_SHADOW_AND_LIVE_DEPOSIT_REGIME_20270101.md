# Wave 57 · PR #24 主干合入、样本外 `3,305 gas/tick` 实时头部块对拍（`0.0073 bps` / 误差降 `16×`）、实时 `16.34 ETH` 存款池盈亏与路由切换临界前沿（`0.1265 Gwei`）及 29 产物 / 38 键雷达

- 日期：2027-01-01
- 主干合入记录：PR [#24](https://github.com/vimday/oasis-agent/pull/24)（Wave 56，代码 CI [`53015643816`](https://github.com/vimday/oasis-agent/actions/runs/53015643816) 4/4 全绿、PR 检查 8/8 全绿）已合入 `origin/main`（合并提交 `7cb22e5`）。
- 本轮分支：`wave57/radar-29th-joint-watch-tick-gas-shadow-wiring-and-live-deposit-regime`（基于合并后的 `origin/main` `7cb22e5`；未改动本地主工作区并行未提交变更）
- 核心代码提交：
  - `7020469` — `feat(reth,radar): wire 29th Saturn-1 CL+EL joint rolling watch artifact`
  - `64857b3` — `feat(fastpath,shadow): wire optional cross-tick dynamic gas calibration into 2-tx shadow bundle and drift monitor`
  - `1a82561` — `feat(reth): add Live DepositPool exact-size regime and breakeven base-fee frontier analyzer`
- GitHub Actions CI：[`53022141331`](https://github.com/vimday/oasis-agent/actions/runs/53022141331)（`1a82561`，**首次推送 4/4 全绿**，连续 **31 个 Wave 27–57 全绿通关**：`Rust fastpath kernel` `1m0s`、`Solidity hook` `2m39s`、`Profit-engine deployment confinement` `2m42s`、`Python safety and accounting` `23m21s`）
- 权限与资金边界：**`execution_eligible: false`、`release_permitted: false`、`promotion_evaluated: false`、`counts_toward_direct_5bps_gate: false`**，且永久锁定 `unsigned_only: true`、`raw_signed_tx_present: false`、`broadcast_attempted: false`、`shadow_only: true`、`observation_only: true`。本轮未修改合约字节码、未部署合约、未签名广播主网交易、未产生付费 RPC 支出（`rpc_cost_usd_micros = 0`），原直连三池静态 **5 bps** 验收门禁严格未变。

## 1. 工程升级清单（三路零冲突并行交付，15 文件 `+10,141 / -70`）

### A. 跨 Tick 动态 Gas 校准全链路透传至影子捆绑编排器与多块漂移观察器（`64857b3`）

- 升级 [reth_dual_deep_shadow.py](../../src/oasis_agent/fastpath/reth_dual_deep_shadow.py)、[run_reth_dual_deep_2tx_shadow.py](../../scripts/run_reth_dual_deep_2tx_shadow.py)、[reth_dual_deep_shadow_monitor.py](../../src/oasis_agent/fastpath/reth_dual_deep_shadow_monitor.py)、[run_reth_dual_deep_2tx_shadow_monitor.py](../../scripts/run_reth_dual_deep_2tx_shadow_monitor.py) 与两套测试（[test_reth_dual_deep_shadow.py](../../tests/unit/test_reth_dual_deep_shadow.py)、[test_reth_dual_deep_shadow_monitor.py](../../tests/unit/test_reth_dual_deep_shadow_monitor.py)，新增 29 项动态 Gas 篡改矩阵，`mypy --strict` 0 错，纯整数 0 浮点/0 `assert`）：
  - 在单块影子捆绑编排器与多块滚动漂移观察器两端新增 `--ekubo-per-crossed-tick-gas` 与 `--wsteth-per-crossed-tick-gas`（严格整数 `0..=200_000`，默认 `0` 不输出任何新增序列化字段，**100% 保持 Wave 53–56 默认报告逐比特一致**）；
  - 启用校准后，动态有效 Gas 直接进入 `AntiSelfBidLedger`、`shadow_bundle.total_estimated_gas`、贿赂偿付力预算及 `osaka_anvil_parity.matched_checks[].gas_diff`。

### B. 实时 `RocketDepositPool` 精确规模制度与盈亏临界 `baseFee` 前沿分析器（`1a82561`）

- 新增 [reth_live_deposit_regime.py](../../src/oasis_agent/fastpath/reth_live_deposit_regime.py)、[run_reth_live_deposit_regime.py](../../scripts/run_reth_live_deposit_regime.py) 与 [test_reth_live_deposit_regime.py](../../tests/unit/test_reth_live_deposit_regime.py)（schema `oasis.reth-live-deposit-regime.v1`，51 项新测含 42 项篡改矩阵，`mypy --strict` 0 错，纯整数 0 浮点/0 `assert`）：
  - 支持离线零 RPC（`--el-balance-watch-json` 或 `--live-deposit-pool-eth`）与 `--live-capture`（同块 `9` 次免费 `Multicall3` 同时采集三池多 Tick 快照与 `RocketDepositPool.getBalance()`，`USD 0`），通过单次编译态 Rust FFI（支持 `--verify-python-parity` 与动态跨 Tick Gas）评估含精确实时存款池余额在内的完整规模 × `baseFee` 前沿矩阵；
  - 精确整数计算每档规模的盈亏平衡 `base_fee_wei`（`gross_spread_wei // effective_gas`）、`2-tx` 相对最佳单笔的切换临界 `dual_vs_single_crossover_base_fee_wei`（`(dual_gross - single_gross) // (dual_gas - single_gas)`）与 5 级 `live_actionability` 分类。

### C. 第 29 类 CL+EL 联合滚动巡检产物接入 Opportunity Radar、FastAPI 6/6 与纯 DOM 控制台（`7020469`）

- 升级 [run_opportunity_radar.py](../../scripts/run_opportunity_radar.py)、[routers_radar.py](../../src/oasis_agent/server/routers_radar.py)、[radar.js](../../src/oasis_agent/server/static/radar.js) 及三套雷达测试（[test_opportunity_radar.py](../../tests/unit/test_opportunity_radar.py)、[test_server_radar_api.py](../../tests/unit/test_server_radar_api.py)、[test_console_radar.py](../../tests/unit/test_console_radar.py)，新增 51 项测试，12 个前端模块 0 `innerHTML`）：
  - 新增 `--reth-saturn-joint-watch-json`（第 **29** 类：`oasis.reth-saturn-joint-watch.v1` → `reth_saturn_joint_watch` + `reth_saturn_joint_watch_sha256`），清单扩展至 **38 项**，原始与重签语义篡改均触发 **6/6** fail-closed HTTP `503` 与陈旧 DOM 清除。

## 2. Aleph 三项 2027-01-01 真实以太坊主网零成本实证（全部 `USD 0`）

### A. Proof 1：样本外 `3,305 gas/tick` 实时头部块 `26,752,230` 自动 Docker Osaka EVM 对拍（`59520c40…`，`USD 0`）

- 对未参与 Wave 56 校准拟合的全新 2027-01-01 主网新块（`26,752,217 .. 26,752,230`，`17` 次免费 RPC，`USD 0`）直接启用 `--ekubo-per-crossed-tick-gas 3305 --wsteth-per-crossed-tick-gas 3305 --live-osaka-verify-latest --live-osaka-anvil-mode docker`，报告自哈希 `report_sha256 = 59520c40a159e2f34f939576322fd7e899b1dcd6f2d0cd483f534c8381abc085`：
  - **`2/2`（`100.00%`）`dual_deep_sequential_2tx` 全胜**，纯热路径端到端计算 **`p50 = 6.693 ms`**（Rust 决策 `p50 = 3.373 ms`）；
  - **全新样本外头部块 `26,752,230`**（`0x6002070f1e…`、`0.1732 Gwei`、自动演练 `13ed7f4f…`）：
    - 校准后离线 Gas **`613,325`** vs 实时 Docker Osaka EVM **`606,767`**（`gas_diff = +6,558` = 仅 `1.08%` 保守上界，相对未校准 Wave 55 `-62,791` 大幅收敛）；
    - 离线 Rust 净利 **`1.3904706906 ETH`**（Ekubo `43.26%`）vs 实时未改字节码 Docker Osaka EVM **`1.3904717060 ETH`**（Ekubo `43.22%`、零残差、无共享池验证通过）；
    - 样本外绝对净利误差仅 **`0.000001015 ETH`（`1,015,336,990,843 wei` = 净利 `0.0073 bps` / 规模 `0.00014 bps`）**，较 Wave 55 未校准误差（`0.000016346 ETH` / `0.115 bps`）**样本外收窄 `16×`**，通过 `verified_within_threshold`。

### B. Proof 2：主网块 `26,752,237` 同块 `9` 次免费 `Multicall3` 精确 `16.336320 ETH` 存款池盈亏与路由切换临界前沿（`7aa9d13d…`，`USD 0`）

- 实时采集 2027-01-01 主网块 **`26,752,237`**（`0x1649fde4dc…`，`effective_base_fee = 0.1687 Gwei`，`rETH = 1.178916`，`9` 次免费 RPC，`USD 0`），启用 `3,305 gas/tick` 校准与 `--verify-python-parity` 完成 `56` 单元（`7` 规模 × `8` `baseFee`）**0 wei Rust == Python 对齐**，报告自哈希 `report_sha256 = 7aa9d13d6f126c846e9604994beb2e917d3d584358ddeb05dd3f58974835ae31`：
  - 实时 `RocketDepositPool.getBalance()` = **`16.336320 ETH`**（理论对应 `13.857069 rETH`）；
  - **精确路由切换临界结论**：在当前主网实时 `0.1687 Gwei` 下，若该 `16.34 ETH` 可直接用于 `rETH.burn()`，单笔 **`ekubo_direct_only`（`+0.381122 ETH`，盈亏临界 `1,571.97 Gwei`）严格优于 `dual_deep_sequential_2tx`（`+0.381108 ETH`，差额 `-0.000014 ETH`，盈亏临界 `660.70 Gwei`）**；
  - 精确 **`dual_vs_single_crossover_base_fee_wei = 126,493,541 wei`（`0.1265 Gwei`）**：仅当 `baseFee < 0.1265 Gwei` 时 `16.34 ETH` 档才应切入 `2-tx`，而在常规 `0.13..2.0 Gwei` 区间内 **`smallest_dual_2tx_winning_reference_deposit_wei = 24.00 ETH`** 确认 `24 ETH` 是单笔直烧与双深池 `2-tx` 的精确经济分界线。
  - **关键协议研究发现**：`RocketDepositPool.getBalance()`（`16.34 ETH`）包含排队待分配给 minipool 的 ETH，并不等同于可直接调用 `rETH.burn()` 的立即可烧抵押品（`RocketTokenRETH.getTotalCollateral()` / `RocketDepositPool.getExcessBalance()`），下一轮将在同一 `Multicall3` 批次中补齐这两个字段以实现“名义余额 vs 立即可烧抵押品”双轨分流。

### C. Proof 3：Wave 57 29 产物 / 38 键雷达与 FastAPI 6/6 原始+重签语义双组篡改核验（`3b911091…`，`0 RPC`）

- 雷达输出 `opportunity-radar-wave57-29artifacts-joint-20270101`（`radar_report_sha256 = 3b91109110503b4bf92b8652cb633bf867cfc1a371e74273de19cdc304cf27a2`，清单扩展至 **`38` 项**，第 29 项 `reth_saturn_joint_watch_sha256 = b68e7f53ae37…`）：
  - FastAPI 全部 **6/6** `/api/v1/radar/*` 路由返回 HTTP `200`；
  - 对第 29 类联合巡检产物执行未重签原始篡改（`joint_verdict`）与重签 `radar_report_sha256` 语义篡改（`cumulative_el_block_delta`），均触发全部 **6/6** 路由 fail-closed 返回 HTTP `503`。

## 3. 本地全量与安全验收结果（`1a82561`）

| 验收项目 | 结果 |
| --- | --- |
| `make check`（含 Release Rust 动态库 + Solidity + Ruff + Mypy + Pytest + 前端） | **通过**（Python **11,442** 通过 / 21 项沙箱 Unix 套接字跳过 / **138** 子测试、Foundry **286** 合约测试、Rust **149** 测试、前端 **12** 本地模块，仅保留 10 条既有 `os.fork()` 弃用提示） |
| `make contract-security-check`（Slither `--fail-pedantic`） | **0 告警**（115 合约 / 94 检测器） |
| `make security-check`（`pip-audit` + `bandit --ignore-nosec` + `check_secrets`） | **0 漏洞 / 0 问题**（**349,044 LOC**）/ 密钥门禁通过 |
| `make live-deployment-check profit-deployment-check` | **通过**（`execution_eligible: false`） |
| GitHub Actions CI ([`53022141331`](https://github.com/vimday/oasis-agent/actions/runs/53022141331)) | **首次推送 4/4 全绿**（连续 **31 个 Wave 27–57** 全绿！） |

## 4. 下一步安全推进建议（Wave 58 · 立即可烧抵押品 `getTotalCollateral` + `getExcessBalance` 同批双轨探针、第 30 类存款池前沿雷达接入与 `0x3fe49eae` 解锁倒计时实时压测）

1. 待 PR #25 文档检查全绿后复核并合入 `main`。
2. **Wave 58 三线推进（严格保持 `execution_eligible: false`、`release_permitted: false` 及原直连 5 bps 门禁隔离）**：
   - **路线 1 — 将 `oasis.reth-live-deposit-regime.v1` 接入第 30 类封签雷达产物（`38 -> 39` 清单键）与纯 DOM 控制台**：一屏呈现当前主网存款池精确规模、最优路由、盈亏平衡 `baseFee` 与 `2-tx` 切换临界 `baseFee`；
   - **路线 2 — 在 `reth_saturn_el_balance_watch.py` 与 `reth_live_deposit_regime.py` 同批 `Multicall3` 中补齐 `RocketTokenRETH.getTotalCollateral()` 与 `RocketDepositPool.getExcessBalance()`（仍保持零增量 RPC 调用次数、`USD 0`）**：严格区分“排队名义存款池余额”与“当下立即调用 `rETH.burn()` 可用抵押品”，杜绝把队列锁定余额误判为可立即原子套利的假阳性；
   - **路线 3 — 单笔直烧 (`100 B`) vs 双深池 `2-tx` (`264 B`) 跨规模自动切换路由器回归**：结合 `0.1265 Gwei` 切换临界点，在 `run_reth_dual_deep_2tx_shadow` 中补充中等规模（`16..24 ETH`）下按实时 `baseFee` 精准在 `100 B` 单笔与 `264 B` 双笔间自适应切换并对接 Docker Osaka Anvil 双模式全验证。
