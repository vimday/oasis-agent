# Wave 43 · PR #10 主干合入、`1d/2d` 全三路紧凑执行器、7.07 天 997 收据零 RPC 流入回测（`98.29%` 击败实网 Gas）与 10 产物雷达实证

- 日期：2026-12-30
- 主干合入记录：PR [#10](https://github.com/vimday/oasis-agent/pull/10)（Wave 42，CI [`52702097579`](https://github.com/vimday/oasis-agent/actions/runs/52702097579) 4/4 全绿、PR 检查 8/8 全绿）已合入 `origin/main`（合并提交 `f6a0e2e`）。
- 本轮分支：`wave43/packed-1d-2d-executors-and-7d-inflow-backtest`（基于合并后的 `origin/main` `f6a0e2e`；未改动本地主工作区并行未提交变更）
- 核心代码提交：
  - `22128c6` — `feat(pbs): add unified 0d/1d/2d packed PBS envelopes and dynamic drill 1d/2d support`
  - `03a2057` — `feat(contracts): add 1d/2d fixed-width packed rETH burn executor entrypoints`
  - `14347f2` — `feat(reth,radar,console): add 0d-4+d inflow-event backtest engine and 10th sealed radar artifact`
- GitHub Actions CI：[`52710293754`](https://github.com/vimday/oasis-agent/actions/runs/52710293754)（`14347f2`，**首次推送 4/4 全绿**，连续 **17 个 Wave 27–43 全绿通关**：`Rust fastpath kernel` `1m0s`、`Solidity hook` `1m46s`、`Profit-engine deployment confinement` `2m10s`、`Python safety and accounting` `15m28s`）
- 权限与资金边界：**`execution_eligible: false`、`release_permitted: false`、`promotion_evaluated: false`、`counts_toward_direct_5bps_gate: false`**。本轮未部署合约、未签名广播主网交易、未产生付费 RPC 支出（`rpc_cost_usd = 0`），原直连三池静态 **5 bps** 验收门禁严格未变。

## 1. 工程升级清单（三路零冲突并行交付）

### A. `1d/2d` 定宽紧凑执行器合约入口（`03a2057`）

- [OasisAtomicRethBurnExecutor.sol](../../contracts/src/OasisAtomicRethBurnExecutor.sol) 与 [OasisAtomicRethBurnExecutor.t.sol](../../contracts/test/OasisAtomicRethBurnExecutor.t.sol)（**66/66** 通过，含 10,000 轮 fuzz；运行字节码 **`21,581 B`**，EIP-170 裕度 **`2,995 B`**）：
  - 新增内部校验分配原语 `_validateAndDistributeSingleMinipool`（零地址 / `UnapprovedMinipool` / `extcodesize > 0` / scratch-space `distributeBalance(true)` `0x54efc6e5` 与完整回滚数据透传），共享紧凑执行核心：
  - 新增 **`executeAtomicBurnEkuboPacked1(bytes32,address,uint256,uint256)`**（选择器 `0xe2ca5f76`，精确 **132 B** calldata，`1d`）：Foundry 同态对比 `1d` 结构体净省 **`-2,599 txGas`（`-3,032 callGas`）**；
  - 新增 **`executeAtomicBurnWstethTwoHopPacked1(bytes32,address,uint256,uint256,uint256,uint256)`**（选择器 `0x1c477bc1`，精确 **196 B** calldata，`1d`）：Foundry 同态对比 `1d` 结构体净省 **`-7,775 txGas`（`-8,424 callGas`）**。
- [OasisInventoryBurnExecutor.sol](../../contracts/src/OasisInventoryBurnExecutor.sol) 与 [OasisInventoryBurnExecutor.t.sol](../../contracts/test/OasisInventoryBurnExecutor.t.sol)（**37/37** 通过，含 10,000 轮 fuzz；运行字节码 **`11,881 B`**，EIP-170 裕度 **`12,695 B`**；两份合约 Slither `--fail-pedantic` **0 告警**）：
  - 新增 **`executeInventoryBurnPacked2(uint256,uint256,address,address)`**（选择器 `0xab51cbcb`，精确 **132 B** calldata，`2d`），强制非零、去重（`minipool0 == minipool1 -> InvalidPackedParams()`）、双白名单校验与双 `_distributeMinipoolPacked`，Foundry 同态对比 `2d Exact` 净省 **`-2,252 txGas`（`s=1`）/ `-3,074 txGas`（`s=0`）**（`-2,954 / -3,775 callGas`）。

### B. 统一 `0d/1d/2d` 紧凑 PBS 信封库与演练器支持（`22128c6`）

- [pbs_bundle.py](../../src/oasis_agent/fastpath/pbs_bundle.py)、[reth_arbiter_pbs.py](../../src/oasis_agent/fastpath/reth_arbiter_pbs.py)、[run_reth_dynamic_pbs_drill.py](../../scripts/run_reth_dynamic_pbs_drill.py) 及 3 套测试文件（**90/90** 通过、**0 跳过**，含编译版 `1d/2d` Solidity ABI 逐字节校验与 Osaka Anvil E2E）：
  - 统一支持全部 7 条定宽紧凑签名：`Inventory` `0d` `0x03bc8054`（`68 B`）/ `1d` `0x63a44ce1`（`100 B`）/ `2d` `0xab51cbcb`（`132 B`）、`Ekubo` `0d` `0xf5b95b7c`（`100 B`）/ `1d` `0xe2ca5f76`（`132 B`）、`wstETH` 两跳 `0d` `0x6556e2e1`（`164 B`）/ `1d` `0x1c477bc1`（`196 B`），保持零权限锁定、重复/零地址/超限 fail-closed、`InsufficientBurnCollateralError` 与 `AntiSelfBidLedger` 零冲突。

### C. 7.07 天 84/84 轮零 RPC 流入事件回测引擎与第 10 类封签雷达产物（`14347f2`）

- 新增 [backtest_reth_inflow_events.py](../../scripts/backtest_reth_inflow_events.py) 与 [test_backtest_reth_inflow_events.py](../../tests/unit/test_backtest_reth_inflow_events.py)（schema `oasis.reth-inflow-event-backtest.v1`，**35/35** 通过）：
  - 零 RPC 校验封签 `panel.json`（`panel_sha256`）与可选 `attribution.json` / `pbs_drill.json`，按标准 `RocketTokenRETH.EtherDeposited` 日志（`0xef51b4c8…`）将全部主网收据划分为 `0d / 1d / 2d / 3d / 4d_plus`，纯整数统计打包 minipool 支配度、区块位置聚类，并构建带明确反事实免责声明的 `0d–2d` 紧凑执行器 Gas 优势模型。
- [run_opportunity_radar.py](../../scripts/run_opportunity_radar.py)、[routers_radar.py](../../src/oasis_agent/server/routers_radar.py)、[radar.js](../../src/oasis_agent/server/static/radar.js) 及 3 套测试文件（**728/728** 通过，前端 12 模块 0 `innerHTML`）：接入第 10 类可选封签产物 `--reth-inflow-backtest-json`，全部 6 条 `/api/v1/radar/*` 路由 fail-closed 校验并在篡改时返回 HTTP `503` 及清空陈旧 DOM。

## 2. Aleph 三项真实主网与 7.07 天全量回测实证（全部 `rpc_cost_usd = 0`）

### A. Proof 1：新 `1d/2d` 合约 Docker Osaka Anvil 主网分叉验证（块 `26,741,871`，`0x8e62a591…`，`USD 0` PublicNode）

- 报告 `reth-dynamic-pbs-all3packed-wave43-20261230.json`（`report_sha256 = 07aa80b3691ea9f3d8786b4df68be5261ea853e647f0bc66b47e04c3d08ca637`，`all_scenarios_passed = true`、`all_invariants_passed = true`、`self_bid_collisions_admitted = 0`）：
  - 在新增 3 条 `1d/2d` 入口后，主网分叉自然完成全部三区制切换（`['atomic_wsteth_two_hop', 'atomic_ekubo', 'inventory']`）：`inventory`（`68 B, s=0`）`147,475 gas`、`atomic_ekubo`（`100 B`）`192,766 gas`、`atomic_wsteth_two_hop`（`164 B`）`264,346 gas`（仍低于 7.07 天主网最低 `285,391` **`-21,045 gas / -7.37%`**）。

### B. Proof 2：7.07 天 84/84 轮 997 份真实主网收据零 RPC 流入回测（块 `26,690,312..26,741,031`，`0 RPC`）

- 报告 `reth-inflow-event-backtest-wave43-84runs-7day-20261230.{json,md}`（`report_sha256 = 08c4f02f4ea3f6b624e9ea9bb8d3fb7ce281914657a4d3313209ea987e086305`，`requests_used = 0`）：

| 流入分桶 (`EtherDeposited`) | 收据数 | 占比 | 销毁 `rETH` | 实测 Gas (Min / Med / Max) | 中位小费 | 对比实网赢家 Gas 胜率 | 中位 Gas 差 | 反事实 `BaseFee` 节省 (ETH) |
| --- | ---: | ---: | ---: | --- | ---: | ---: | ---: | ---: |
| `0d`（无 minipool） | `118` | `11.83%` | `1,283.26` | `137,149 / 473,063 / 6,295,314` | `0.000 Gwei` | **`106 / 118` (`89.83%`)** | `-280,860` | `0.007467` |
| **`1d`（第一大区制）** | **`444`** | **`44.53%`** | `4.06` | `183,571 / 228,785 / 1,245,567` | `0.048 Gwei` | **`444 / 444` (`100.00%`)** | `-28,706` | `0.005121` |
| `2d` | `143` | `14.34%` | `2.60` | `222,028 / 273,810 / 1,131,995` | `0.075 Gwei` | **`143 / 143` (`100.00%`)** | `-53,929` | `0.001963` |
| `3d` | `84` | `8.42%` | `124.43` | `263,426 / 325,870 / 908,508` | `0.158 Gwei` | — | — | — |
| `4d_plus` | `208` | `20.86%` | `592.99` | `302,434 / 600,518 / 1,877,149` | `0.489 Gwei` | — | — | — |
| **`0d–2d` 紧凑覆盖合计** | **`705`** | **`70.71%`** | `1,289.92` | — | — | **`693 / 705` (`98.29%`)** | **`-60,176`** | **`0.014552`**（`effective`: `0.508793`） |

- **关键结构发现**：
  - 打包 minipool（`1d+`）占全网 **`88.16%`（`879/997`）**，其中 `1d`（`44.53%`）为第一高频区制；我方紧凑 `0d/1d/2d` 覆盖 `70.71%` 笔数并在 **`98.29%`（`693/705`，`1d` 与 `2d` 均 `100.00%`）** 上击败实网赢家 Gas（反事实 Gas 成本对比，按每 minipool `+18,500 gas` 与相同路由/流入状态估算，非可执行盈利承诺）。
  - 成交量呈明显双峰：`0d` 大额 `RocketDepositPool` 存款回跑占 **`1,283.26 rETH`（63.9%）**，`3d/4d+` 多 minipool 批量扫库占 **`717.43 rETH`（35.7%，`4d+` 中位小费高达 `0.489 Gwei`、块首 `tx_index=0` 占比最高）**。
  - 全量 `3,531` 笔销毁分布于 `3,261` 个唯一块（含 `139` 个多销毁块，`tx_index=0` `86` 笔、`1..3` `470` 笔、`4..10` `276` 笔、`>10` `2,699` 笔，每千块 `69.61` 笔）。

### C. Proof 3：Wave 43 10 产物机会雷达与 FastAPI 6/6 验证（`0 RPC`）

- 雷达输出 `opportunity-radar-wave43-10artifacts-inflow-20261230`（`radar_report_sha256 = 4ee4d4102e5416e9b62b6190b4ad3db84660ed7d102457897a8da9e3634c52de`，证据清单增至 `19` 项含 `reth_inflow_backtest_sha256`）：
  - FastAPI 全部 **6/6** `/api/v1/radar/*` 路由实测 HTTP `200`，完整呈现 10 类封签产物（含 7/7 Rust Parity + Wave 42 60 块容量防护 + 84/84 7.07 天认证 + Wave 43 流入回测）。
  - 实测篡改 `reth_inflow_backtest.inflow_dominance.bundled_minipool_receipts` 在全部 **6/6** 路由 fail-closed 返回 HTTP `503`。

## 3. 本地全量与安全验收结果（`14347f2`）

| 验收项目 | 结果 |
| --- | --- |
| `make check`（含编译版 Rust 动态库 + Solidity + Ruff + Mypy + Pytest + 前端） | **通过**（首次突破一万测试：Python **10,026** 测试 + **138** 子测试、Foundry **270** 合约测试 [248 + 22]、Rust **130** 测试、前端 **12** 本地模块，**0 跳过 / 0 失败**，仅保留 10 条既有 `os.fork()` 弃用提示） |
| `FOUNDRY_PROFILE=ci forge test --match-path "test/Oasis*BurnExecutor.t.sol"`（10k fuzz） | **103/103 通过**（`66` Atomic `21,581 B` + `37` Inventory `11,881 B`） |
| Wave 43 6 核心 Python 文件 `mypy --strict --explicit-package-bases` | **0 错误** |
| `make contract-security-check`（Slither `--fail-pedantic`） | **0 告警**（115 合约 / 94 检测器） |
| `make security-check`（`pip-audit` + `bandit --ignore-nosec` + `check_secrets`） | **0 漏洞 / 0 问题**（**267,765 LOC**）/ 密钥门禁通过 |
| `make live-deployment-check profit-deployment-check` | **通过**（`execution_eligible: false`） |
| GitHub Actions CI ([`52710293754`](https://github.com/vimday/oasis-agent/actions/runs/52710293754)) | **首次推送 4/4 全绿**（连续 17 个 Wave 27–43 全绿） |

## 4. 下一步安全推进建议（Wave 44 · 面向真实 `1d` / `3d+` 注水事件与双峰盈利）

1. 待 PR #11 文档 CI 全绿后复核并合入 `main`。
2. **基于 7.07 天双峰实证的 Wave 44 推进方向（严格保持 `execution_eligible: false`、`release_permitted: false` 及原直连 5 bps 门禁隔离）**：
   - **真实主网分叉 `1d` / `2d` 实链 Gas 基准校验**：在 `run_reth_dynamic_pbs_drill.py` 接入可选真实以太坊主网有余额 minipool（或非 DEX 供资可分配 minipool）进行 Osaka Anvil `1d`/`2d` 实链执行对照，实测真实的 `Packed1`（132B / 196B）与 `Packed2`（132B）相对 `0d` 的精确主网 `distributeBalance()` Gas 增量（替换默认 `18,500` 假设）。
   - **EIP-4895 实时主网注水监听与 `3d/4d+` 批量扫库建模**：结合 Wave 43 发现的 `3d/4d+`（`717.43 rETH`，占总成交量 `35.7%`）高价值批量扫库现象，构建离线多 minipool 聚簇调度器（按余额排序贪心打包 `k = 1..8` 个待分配 minipool 并联合 `size_sweep` 求解最优 `k*` 与 `q*`）。
   - **实时 `RocketDepositPool` 大额存款事件（`0d` 占 `63.9%` 成交量）影子探针**：监控真实主网 `DepositReceived` 日志，量化 `0d` 大额注水窗口的跨区块存活率与竞争到达分布。
