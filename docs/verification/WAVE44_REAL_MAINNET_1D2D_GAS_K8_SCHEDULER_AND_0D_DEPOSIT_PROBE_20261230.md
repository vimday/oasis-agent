# Wave 44 · PR #11 主干合入、主网真实 Minipool `1d/2d`（`+51.5k/+44.9k gas`）实测、`1.42 ms` `k=0..8` 调度器与 `RocketDepositPool` 100% 同块回跑实证

- 日期：2026-12-30
- 主干合入记录：PR [#11](https://github.com/vimday/oasis-agent/pull/11)（Wave 43，CI [`52710293754`](https://github.com/vimday/oasis-agent/actions/runs/52710293754) 4/4 全绿、PR 检查 8/8 全绿）已合入 `origin/main`（合并提交 `a6d76a4`）。
- 本轮分支：`wave44/osaka-1d-2d-gas-scheduler-and-0d-deposit-probe`（基于合并后的 `origin/main` `a6d76a4`；未改动本地主工作区并行未提交变更）
- 核心代码提交：
  - `84b4b42` — `feat(reth,radar,console): add 0d RocketDepositPool shadow probe and 11th sealed radar artifact`
  - `d56fdfa` — `feat(reth): add 0d/1d/2d packed minipool gas-increment benchmark and minipool funding to Osaka PBS drill`
  - `b58f028` — `feat(reth): add pure-integer k=0..8 multi-minipool greedy batch scheduler`
  - `974bccc` — `test(scheduler): use hardware-invariant 10ms ceiling for CI VM k=0..5 Rust benchmark`
- GitHub Actions CI：[`52716910122`](https://github.com/vimday/oasis-agent/actions/runs/52716910122)（`974bccc`，**首次推送 4/4 全绿**，连续 **18 个 Wave 27–44 全绿通关**：`Rust fastpath kernel` `57s`、`Solidity hook` `2m13s`、`Profit-engine deployment confinement` `2m14s`、`Python safety and accounting` `14m24s`）
- 权限与资金边界：**`execution_eligible: false`、`release_permitted: false`、`promotion_evaluated: false`、`counts_toward_direct_5bps_gate: false`**。本轮未部署合约、未签名广播主网交易、未产生付费 RPC 支出（`rpc_cost_usd = 0`），原直连三池静态 **5 bps** 验收门禁严格未变。

## 1. 工程升级清单（三路零冲突并行交付）

### A. Osaka Anvil 主网分叉 `0d/1d/2d` 真实 Minipool Gas 增量基准（`d56fdfa`）

- [run_reth_dynamic_pbs_drill.py](../../scripts/run_reth_dynamic_pbs_drill.py) 与 [test_reth_dynamic_pbs_drill.py](../../tests/unit/test_reth_dynamic_pbs_drill.py)（**32/32** 通过、**0 跳过**，含编译版 Osaka Anvil `0d/1d/2d` E2E）：
  - 新增 opt-in 纯整数参数 `--fund-minipools-wei`（fail-closed 拒绝 EOA/空字节码，记录 `code_sha256` 与前后余额并透明置 `real_state_only = false`）与 `--benchmark-minipool-gas-increment`（在同一回滚快照上同态实测 `0d` vs `1d` `Packed1` vs `2d` `Packed2` 精确 Gas 增量及 `reth_collateral_delta_wei`，缺省省略时与 Wave 38–43 100% 兼容）。

### B. `k = 0..8` 多 Minipool 纯整数贪心批量调度器（`b58f028`、`974bccc`）

- 新增 [reth_minipool_scheduler.py](../../src/oasis_agent/fastpath/reth_minipool_scheduler.py) 与 [test_reth_minipool_scheduler.py](../../tests/unit/test_reth_minipool_scheduler.py)（schema `oasis.reth-minipool-batch-schedule.v1`，**15/15** 通过，零浮点、零 `assert`，`mypy --strict` 0 错）：
  - 针对 Wave 43 发现的 `3d/4d+` 批量扫库高价值区制（占 7.07 天成交量 `35.7%`），按精确有理数 `ETH/Gas` 边际收益排序候选 minipool，联合 Wave 42 容量截断单次 FFI Rust `evaluate_reth_joint_block_size_sweep` 内核（`make_rust_size_sweep_batch_evaluator`）在 `k = 0..8` 上求解全局最优 `(k*, q*)` 与 `packed_0d / packed_1d / packed_2d / struct_multi_d` 调用风格，自动截断边际负收益热尘 minipool。
  - **Aleph Intel i7-13700 实测全量 `k = 0..5`（6 次容量截断 7 档 Rust 扫核，`n = 50`）**：`min = 1.369 ms`、**`p50 = 1.421 ms`**、`p95 = 1.667 ms`（Mac 本机 `p50 = 1.509 ms`）。

### C. `RocketDepositPool.DepositReceived` 0d 鲸鱼存款影子探针与第 11 类雷达产物（`84b4b42`）

- 新增 [probe_reth_deposit_pool_inflows.py](../../scripts/probe_reth_deposit_pool_inflows.py) 与 [test_probe_reth_deposit_pool_inflows.py](../../tests/unit/test_probe_reth_deposit_pool_inflows.py)（schema `oasis.reth-deposit-pool-inflow-probe.v1`，**30/30** 通过）：
  - 在确认块 `to_block` 上动态查询 `RocketStorage.getAddress(keccak256("contract.addressrocketDepositPool"))`（规避 Houston/Saturn 升级后旧地址失效陷阱），分块扫描 `DepositReceived` 与 `TokensBurned` 日志并严格配对首笔后续销毁，纯整数计算 `H+0` 同块回跑率、`H+1` / `H+5` 捕获率与 `lag_blocks_stats`，附原 SQLite `RpcBudget` 账本与 SHA-256 证据摘要。
- [run_opportunity_radar.py](../../scripts/run_opportunity_radar.py)、[routers_radar.py](../../src/oasis_agent/server/routers_radar.py) 与 [radar.js](../../src/oasis_agent/server/static/radar.js)（**764/764** 通过，前端 12 模块 0 `innerHTML`）：接入第 11 类可选封签产物 `--reth-deposit-probe-json`，6 条 `/api/v1/radar/*` 路由 fail-closed 校验并在篡改时返回 HTTP `503` 及清空陈旧 DOM。

## 2. Aleph 三项真实以太坊主网实证与两大颠覆性发现（全部 `rpc_cost_usd = 0`）

### A. Proof 1：主网真实 Rocket Pool Minipool `0d/1d/2d` Osaka Anvil 实链 Gas 基准（块 `26,742,094`，快照 `26,742,106`）

- 报告 `reth-dynamic-pbs-1d2d-bench-wave44-20261230.json`（`report_sha256 = a8d1c87e9b65696db51952bd536c310667c8957f728c1d7a76e8754cbd28482d`，`real_state_only = false` 因使用 `--fund-minipools-wei 0.5 ETH` 预充；两座真实活跃质押主网 minipool `0x00015e9c…` 与 `0x94107651…` 均为 45B EIP-1167 代理，分叉前已自带真实余额 `0.214186 ETH` 与 `0.162973 ETH`，全路径 `status = 1`、`zero_wei_residuals = true`、真实向 `RocketTokenRETH` 注入 `0.35625 ETH` / `0.71250 ETH`）：

| 执行器路径 | `0d` Gas (Calldata) | `1d` Gas (Calldata) | 实测 `1d` 增量 | `2d` Gas (Calldata) | 第 2 个 Minipool 边际增量 |
| --- | ---: | ---: | ---: | ---: | ---: |
| `inventory` (`OasisInventoryBurnExecutor`) | **`147,475`** (`68 B`) | **`198,956`** (`100 B`) | **`+51,481 gas`** | **`243,888`** (`132 B`) | **`+44,932 gas`**（2d 均值 `48,206`） |
| `atomic_ekubo` (`OasisAtomicRethBurnExecutor`) | **`192,766`** (`100 B`) | **`244,312`** (`132 B`) | **`+51,546 gas`** | — | — |
| `atomic_wsteth_two_hop` (`OasisAtomicRethBurnExecutor`) | **`264,310`** (`164 B`) | **`315,868`** (`196 B`) | **`+51,558 gas`** | — | — |

- **重大工程纠偏**：三大执行器在真实主网 `RocketMinipoolDelegate.distributeBalance(true)` 上一致录得首座 minipool **`+51.5k gas`**、次座边际 **`+44.9k gas`**（精确复现主网头部对手 `0x000000003f64...` 的真实斜率 `144.5k -> 193k (+48.5k) -> 236k (+43k)`），**证伪了业内常被引用的 `18.5k gas` 乐观估算（低估约 `2.8×`）**。后续 Wave 45 需将 `+51,481 / +44,932 gas` 实测双段模型回灌至 7.07 天流入回测与 `k=0..8` 调度器默认参数。

### B. Proof 2：6,000 块（~20 小时）真实主网 `RocketDepositPool.DepositReceived` 实时探针（块 `26,736,083..26,742,082`，`32` 次免费 RPC）

- 报告 `reth-deposit-pool-probe-wave44-6000blk-20261230.{json,md}`（`report_sha256 = 187d3f8af587f21ea5f6c7edda87de74a8f2d9b6d228d3635169a18b0afe9b69`，`rpc_cost_usd_micros = 0`）：
  - 动态解析 `RocketStorage -> RocketDepositPool = 0xce15294273cfb9d9b628f4d61636623decdf4fdc`；在 `26,742,082` 块末 `DepositPool Balance = 16.336320 ETH`、`ExcessBalance = 0`、`rETH TotalCollateral = 1 wei`。
  - 6,000 块内观测到 **`3` 笔 `DepositReceived` 事件合计 `110.510000 ETH`**（其中 `>= 1 ETH` 鲸鱼存款 `2` 笔，中位 `1.50 ETH`，最大单笔 **`109.000000 ETH`**），同期 `366` 笔 `TokensBurned` 赎回 `721.69 ETH`。
  - **100% 同块回跑实证**：**`3 / 3`（`100.00%`，含 `2/2` 鲸鱼存款）均在存款发生的同一区块 `H+0`（`lag_blocks = 0`）即被搜索者尾随抽干**，无一存活至 `H+1`——证明 `0d` 大额存款套利必须依靠 mempool/构建者同块回跑，而无法靠确认块轮询捕获。

### C. Proof 3：Wave 44 11 产物机会雷达与 FastAPI 6/6 验证（`0 RPC`）

- 雷达输出 `opportunity-radar-wave44-11artifacts-deposit-20261230`（`radar_report_sha256 = f970ced7699ba3f2c0a54dcf9342667b2bf590b4bb8d50e5818434fe96e1318e`，证据清单增至 `20` 项含 `reth_deposit_probe_sha256`）：
  - FastAPI 全部 **6/6** `/api/v1/radar/*` 路由实测 HTTP `200`，实测篡改 `reth_deposit_probe.capture_lag_summary.paired_same_block_h0` 在全部 **6/6** 路由 fail-closed 返回 HTTP `503`。

## 3. 本地全量与安全验收结果（`974bccc`）

| 验收项目 | 结果 |
| --- | --- |
| `make check`（含编译版 Rust 动态库 + Solidity + Ruff + Mypy + Pytest + 前端） | **通过**（Python **10,112** 测试 + **138** 子测试、Foundry **270** 合约测试、Rust **130** 测试、前端 **12** 本地模块，**0 跳过 / 0 失败**，仅保留 10 条既有 `os.fork()` 弃用提示） |
| Wave 44 5 核心 Python 文件 `mypy --strict --explicit-package-bases` | **0 错误** |
| `make contract-security-check`（Slither `--fail-pedantic`） | **0 告警**（115 合约 / 94 检测器） |
| `make security-check`（`pip-audit` + `bandit --ignore-nosec` + `check_secrets`） | **0 漏洞 / 0 问题**（**272,848 LOC**）/ 密钥门禁通过 |
| `make live-deployment-check profit-deployment-check` | **通过**（`execution_eligible: false`） |
| GitHub Actions CI ([`52716910122`](https://github.com/vimday/oasis-agent/actions/runs/52716910122)) | **首次推送 4/4 全绿**（连续 18 个 Wave 27–44 全绿） |

## 4. 下一步安全推进建议（Wave 45 · 真实双段 Minipool Gas 回灌与全网可分配 Minipool 只读扫描）

1. 待 PR #12 文档 CI 全绿后复核并合入 `main`。
2. **Wave 45 三线推进（严格保持 `execution_eligible: false`、`release_permitted: false` 及原直连 5 bps 门禁隔离）**：
   - **双段真实 Minipool Gas 模型回灌**：将本轮实测的首座 `+51,481 gas` + 次座边际 `+44,932 gas`（替换旧 `18,500` 假设）接入 `backtest_reth_inflow_events.py` 与 `reth_minipool_scheduler.py`，复算零偏差的 7.07 天 997 收据真实 Gas 胜率与最优批量 `k*` 分布；
   - **只读主网活跃 Minipool 余额与协议份额扫描器**：经 `RocketMinipoolManager`（`42,315` 座）与 Multicall3 有界只读扫描主网活跃质押 minipool 的实时 ETH 余额与 `getNodeDepositBalance()` 协议归属比例，直接喂给 `1.42 ms` Rust `k=0..8` 调度器实测主网实时 `(k*, q*)` 可达收益；
   - **主网 `0d` 存款事件与 `1d/2d` 真实增量联动雷达**：将实测双段 Gas 增量与 `k=0..8` 实时调度摘要接入只读控制台与结项报告。
