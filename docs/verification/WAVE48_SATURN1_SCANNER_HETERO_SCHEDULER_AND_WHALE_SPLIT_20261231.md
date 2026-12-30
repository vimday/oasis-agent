# Wave 48 · PR #15 主干合入、全网 4,177 节点 Saturn-1 退锁感知扫描器（`10.82 ETH` 退出锁定解锁雷达）、三类异构 Osaka Gas 批量调度器、24 ETH 鲸鱼退出拆分模型与 15 产物雷达

- 日期：2026-12-31
- 主干合入记录：PR [#15](https://github.com/vimday/oasis-agent/pull/15)（Wave 47，代码 CI [`52786297224`](https://github.com/vimday/oasis-agent/actions/runs/52786297224) 4/4 全绿、PR 检查 8/8 全绿）已合入 `origin/main`（合并提交 `47eab8c`）。
- 本轮分支：`wave48/saturn-scanner-hetero-scheduler-and-whale-split`（基于合并后的 `origin/main` `47eab8c`；未改动本地主工作区并行未提交变更）
- 核心代码提交：
  - `d35364b` — `feat(reth): add pure-integer 0d whale exit split backrun & capital-efficiency analyzer`
  - `fa70fcc` — `feat(reth,radar): add Saturn-1 Megapool & NodeDistributor scanner and wire 15th radar artifact`
  - `7fb27e6` — `feat(reth): add Wave 48 3-class heterogeneous batch scheduler and inflow backtest calibration`
  - `f0ce95c` — `fix(reth,radar): separate exit-locked Saturn-1 Megapools from callable candidates`
- GitHub Actions CI：[`52799691168`](https://github.com/vimday/oasis-agent/actions/runs/52799691168)（`f0ce95c`，**4/4 全绿**，连续 **22 个 Wave 27–48 全绿通关**：`Rust fastpath kernel` `1m13s`、`Solidity hook` `1m36s`、`Profit-engine deployment confinement` `2m38s`、`Python safety and accounting` `22m25s`）
- 权限与资金边界：**`execution_eligible: false`、`release_permitted: false`、`promotion_evaluated: false`、`counts_toward_direct_5bps_gate: false`**。本轮未部署合约、未签名广播主网交易、未产生付费 RPC 支出（`rpc_cost_usd_micros = 0`），原直连三池静态 **5 bps** 验收门禁严格未变。

## 1. 工程升级清单（三路零冲突交付 + 实网取证即时修补）

### A. 全网 Saturn-1 Megapool 与 `RocketNodeDistributor` 退锁感知 Multicall3 扫描器与第 15 类封签雷达产物（`fa70fcc`、`f0ce95c`）

- 新增 [scan_reth_saturn_inflows.py](../../scripts/scan_reth_saturn_inflows.py) 与 [test_scan_reth_saturn_inflows.py](../../tests/unit/test_scan_reth_saturn_inflows.py)（schema `oasis.reth-saturn-inflow-scan.v1`，**42/42** 通过、`mypy --strict` 0 错）：
  - 在固定确认块通过单次 `Multicall3` 动态经 `RocketStorage` 解析 `rocketNodeManager`、`rocketMegapoolFactory`、`rocketNodeDistributorFactory` 与 `rocketDepositPool`，经 `getNodeAddresses(offset, limit)` 分页枚举全部主网节点（`4,177` 节点仅需 1–2 次 RPC），批量识别全部已部署 Saturn-1 Megapool 与已初始化 `RocketNodeDistributor`。
  - 对每座 Megapool 在 Phase 4 单批 `Multicall3` 中查询 `getEthBalance`、`getPendingRewards()`、`calculatePendingRewards()`（4 字精确核对 `node + voter + pdao + reth == pending_rewards_wei`，其中 `word[3]` 与 Wave 47 Osaka 实测 `0.376250 ETH` `0 wei` 误差）、`getRefundValue()`、`getActiveValidatorCount()`、`getDebt()` 以及经本轮主网取证补全的 **`getExitingValidatorCount()`**；对有余额的 `RocketNodeDistributor` 查询 `getUserShare()` 与 `getNodeShare()` 并验证 `node_share + user_share == eth_balance_wei`。
  - **关键实网取证修补（`f0ce95c`）**：首次全网扫描发现 4 座持币 Megapool（`14.375 ETH` / `10.817 ETH` `rETH` 份额）后，逐一 `eth_call distribute()` 取证全部因 `getExitingValidatorCount() > 0`（`50 / 8 / 10 / 1`）回滚 `"Pending validator exit"`。立即将有奖 Megapool 严格互斥切分为 **`candidates`（`exiting_validator_count == 0`，即时可调用）** 与 **`exit_locked_megapools`（`exiting_validator_count > 0`，`Pending validator exit` 解锁观察名单）**，彻底杜绝假阳性并锁定 `notifyFinalBalance` 同块 `H+0` 解锁目标。
- [run_opportunity_radar.py](../../scripts/run_opportunity_radar.py)、[routers_radar.py](../../src/oasis_agent/server/routers_radar.py) 与 [radar.js](../../src/oasis_agent/server/static/radar.js)（**965/965** 雷达/API/前端测试通过，12 模块 0 `innerHTML`）：接入第 **15** 类可选封签产物 `--reth-saturn-scan-json`（`reth_saturn_scan` + `reth_saturn_scan_sha256`，清单扩展至 **24 项**），完整呈现即时可调用与退锁观察名单，任意篡改触发 6 条 `/api/v1/radar/*` 路由全量 fail-closed 返回 HTTP `503`。

### B. 三类异构 Osaka Gas 批量调度器与 7.07 天异构对比回测（`7fb27e6`、`f0ce95c`）

- [reth_minipool_scheduler.py](../../src/oasis_agent/fastpath/reth_minipool_scheduler.py) 与 [test_reth_minipool_scheduler.py](../../tests/unit/test_reth_minipool_scheduler.py)（**27/27** 含 6 项编译版 Rust E2E 通过、`mypy --strict` 0 错，100% 向后兼容）：
  - 固化三类资金源真实 Osaka Anvil `1d/2d` 实测曲线（`BatchGasProfile.wave48_canonical_profile()` 与多钻演融合构造 `BatchGasProfile.from_pbs_drill_reports(...)`）：`minipool_v3`（`42,731` 边际 + `6,876` 首冷 = `49,607`）、`megapool`（`99,254` 边际 + `54,888` 首冷 = `154,142`）、`node_distributor`（`118,817` 边际 + `51,588` 首冷 = `170,405`）。
  - 新增 `heterogeneous_batch_gas`（每类资金源仅计一次类首冷开销）、精确 Pareto 剪枝子集搜索 `schedule_heterogeneous_inflow_batch`（`oasis.reth-heterogeneous-inflow-schedule.v1`）及 fail-closed 扫描导入 `candidates_from_saturn_scan_report`（严格拒绝 `exiting_validator_count != 0`）。
- [backtest_reth_inflow_events.py](../../scripts/backtest_reth_inflow_events.py) 与 [test_backtest_reth_inflow_events.py](../../tests/unit/test_backtest_reth_inflow_events.py)（**75/75** 通过）：严格保持既有 `oasis.reth-inflow-event-backtest.v1` 零破坏，新增可选 `--megapool-drill-json`、`--node-distributor-drill-json` 与 `--compare-source-profiles-out`（`oasis.reth-heterogeneous-gas-comparison.v1`）。

### C. `24 ETH` `minipool_full_exit` 鲸鱼 `0d` 多池拆分与轻库存混合回跑分析器（`d35364b`）

- 新增 [reth_whale_exit_split.py](../../src/oasis_agent/fastpath/reth_whale_exit_split.py)、[analyze_reth_whale_exit_split.py](../../scripts/analyze_reth_whale_exit_split.py) 与 [test_reth_whale_exit_split.py](../../tests/unit/test_reth_whale_exit_split.py)（schema `oasis.reth-whale-exit-split-analysis.v1`，**23/23** 通过、`mypy --strict` 0 错）：
  - 纯整数、零浮点、零 RPC，复用 `cl_multitick_router.build_multivenue_split_ladder` 与多场馆集中流动性快照，逐笔对比 5 类 `0d` 策略（`single_venue_direct`、`multivenue_cl_split`、可选 `wsteth_two_hop_atomic`、`light_inventory_0d`、`hybrid_inventory_plus_split`）在多档 `(baseFee, inventory_cap)` 矩阵下的净利、最大可出价与资本效率曲线，支持由封签 Osaka 演练自动校准 `0d` 基线 Gas。

## 2. Aleph 六项真实以太坊主网实证与核心发现（全部 `USD 0`）

### A. Proof 1A & 1B：完整三类 Rocket Pool 资金源真实 Osaka Anvil `1d/2d` Gas 矩阵（零 `setApprovedMinipool` 写盘）

| 资金源类别 | 调用选择器 | 真实主网测试合约（分叉块） | `1d` 首座增量 | `2d` 次座边际 | 首座类冷开销 | 实证报告 SHA-256 |
| --- | --- | --- | ---: | ---: | ---: | --- |
| **`minipool_v3`** | `distributeBalance(true)` | `0x00015e9c…` + `0x94107651…`（`26,744,162`） | **`+49,607`** | **`+42,731`** | `6,876` | `c78b4346…` |
| **`megapool`**（Saturn-1） | `distribute()` | `0xf70f8aaa…` + `0x543dba54…`（`26,744,310`） | **`+154,142`** | **`+99,254`** | **`54,888`** | `015e71c6…` |
| **`node_distributor`** | `distribute()` | `0xecc920ff…` + `0xf68e2b1f…`（`26,744,280`） | **`+170,405`** | **`+118,817`** | **`51,588`** | `c126213f…` |

- 全三类均经四路规范 `EXTCODEHASH` 自动分发、全部三执行器（`inventory`、`atomic_ekubo`、`atomic_wsteth_two_hop`）`status = 1` 且 `zero_wei_residuals = true`；实证打包第 2 座 Megapool / NodeDistributor 分别立省 **`54,888 gas`（`-35.6%`）** 与 **`51,588 gas`（`-30.3%`）**。

### B. Proof 2：全网 4,177 节点退锁感知 Saturn-1 扫描（主网块 `26,744,517`，`afd1d4fb…`，`113` 次免费 RPC / `USD 0`）

- 枚举主网 **`4,177 / 4,177`（`100%`）** 节点，发现 **`393`** 座已部署 Saturn-1 Megapool（`4,468` 活跃验证者）与 **`4,073`** 座已初始化 `RocketNodeDistributor`：
  - **即时可调用静置奖励**：`megapools_distributable = 0`、`node_distributors_distributable = 0`（调度器导入 `0` 假阳性，实证全部未锁奖励在到达同块 `H+0` 即被抽干）；
  - **纯退款余额**：`megapools_refund_only = 204` 座合计 **`57.815133 ETH`**；
  - **`Pending validator exit` 锁定解锁观察名单（`megapools_exit_locked = 4`，合计 `14.374766 ETH` / `rETH` 份额 `10.817012 ETH`）**：
    - `0x39c3911cad928028a40e7ae65bbcab292f56e4a5`（`698` 活跃 / `50` 退出中）：**`6.934656 ETH`** `rETH` 份额（`breakeven = 449.9 Gwei`）
    - `0x3fe49eae720d868e878bc227e3b5edcdedbf46f4`（`167` 活跃 / `8` 退出中）：**`3.195113 ETH`** `rETH` 份额（`breakeven = 207.3 Gwei`）
    - `0x001026c70491f0bfd836b8ae2d05dba2fea553b3`（`44` 活跃 / `10` 退出中）：**`0.542132 ETH`** `rETH` 份额（`breakeven = 35.2 Gwei`）
    - `0x5061840caee4439eee98dd0eca18249f2f2f52a0`（`64` 活跃 / **`1` 退出中——仅差 1 笔 `notifyFinalBalance` 即刻解锁**）：**`0.145109 ETH`** `rETH` 份额（`breakeven = 9.4 Gwei`）

### C. Proof 3：零 RPC 7.07 天 997 收据三类异构 Gas 对比回测（`61b1d148…` / `126d9362…`）

| 校准配置（源自三份实链 Osaka 钻演） | `0d-2d` 胜率（`/705`） | `0d-2d` 中位 Gas 差 | `1d` 胜率（`/444`） | `2d` 胜率（`/143`） | `baseFee` 节省 |
| --- | ---: | ---: | ---: | ---: | ---: |
| `minipool_v3`（`147.1k / +49.6k / +42.7k`） | **`55.03%` (`388`)** | **`-38,145`** | `47.97%` (`213`) | `48.25%` (`69`) | `0.012268 ETH` |
| `megapool`（`147.9k / +154.1k / +99.3k`） | **`36.02%` (`254`)** | `+41,514` | `28.37%` (`126`) | `15.38%` (`22`) | `0.008830 ETH` |
| `node_distributor`（`147.9k / +170.4k / +118.8k`） | **`26.80%` (`189`)** | `+77,340` | `15.76%` (`70`) | `9.09%` (`13`) | `0.008609 ETH` |

### D. Proof 4：零 RPC 20 笔真实主网 `24 ETH` 鲸鱼退出拆分与资本效率相变实证（`5ba64382…`）

- 对 Wave 47 6,000 块中全部 **20 笔真实 `minipool_full_exit`（`480.0117 ETH` = `97.60%` 流入体量，`407.3346 rETH` 可烧容量）** 在真实多场馆 CL tick 位图深度（`probe.json`）与 5 档 `baseFee`（`0.05..2.0 Gwei`）× 4 档库存上限（`1.23 / 5 / 10 / 25 rETH`）下实证：
  - **`multivenue_cl_split` 在 `20 / 20`（`100%`）组合单元击败 `single_venue_direct`**，20 笔合计降低滑点 **`+0.090012` 至 `+0.093795 ETH`**；
  - **资本相变边界**：在 `1.23 / 5 / 10 rETH` 全部 `15/20` 单元中，**零库存占用的 `multivenue_cl_split`（`1.8238–1.8359 ETH` 净利）全面压制轻库存直烧（`1.23 rETH` 仅捕获 `6%` 容量，差距高达 `+1.6909 ETH`）**；仅当库存扩至 **`25 rETH`（占用 `29.46 ETH`）** 覆盖单笔全部 `20.36 rETH` 时，`light_inventory_0d` 才凭借 `147.1k` 极速路径反超（`2.0 Gwei` 下 20 笔合计领先 `+0.00661 ETH`）。

### E. Proof 5：Wave 48 15 产物 / 24 键雷达与 FastAPI 6/6 Fail-Closed 篡改核验（`0 RPC`）

- 雷达输出 `opportunity-radar-wave48-15artifacts-saturnscan-20261230`（`radar_report_sha256 = 7248d3bc3eba4a08d851ca292f273d6ffd4bb52f66bfae92ff359018d219aa0a`，清单扩展至 **`24` 项**含 `reth_saturn_scan_sha256 = afd1d4fb…`）：
  - FastAPI 全部 **6/6** `/api/v1/radar/*` 路由实测 HTTP `200`；篡改 `reth_saturn_scan.summary.megapools_exit_locked` 后全部 **6/6** 路由 fail-closed 返回 HTTP `503`。

## 3. 本地全量与安全验收结果（`f0ce95c`）

| 验收项目 | 结果 |
| --- | --- |
| `make check`（含编译版 Rust 动态库 + Solidity + Ruff + Mypy + Pytest + 前端） | **通过**（Python **10,469** 通过 / 21 项受限沙箱 Unix 套接字跳过 / **138** 子测试、Foundry **286** 合约测试、Rust **130** 测试、前端 **12** 本地模块，仅保留 10 条既有 `os.fork()` 弃用提示） |
| Wave 48 核心 Python 文件 `mypy --strict --explicit-package-bases` | **0 错误** |
| `make contract-security-check`（Slither `--fail-pedantic`） | **0 告警**（115 合约 / 94 检测器） |
| `make security-check`（`pip-audit` + `bandit --ignore-nosec` + `check_secrets`） | **0 漏洞 / 0 问题**（**293,316 LOC**）/ 密钥门禁通过 |
| `make live-deployment-check profit-deployment-check` | **通过**（`execution_eligible: false`） |
| GitHub Actions CI ([`52799691168`](https://github.com/vimday/oasis-agent/actions/runs/52799691168)) | **4/4 全绿**（连续 **22 个 Wave 27–48** 全绿） |

## 4. 下一步安全推进建议（Wave 49 · `Pending validator exit` `notifyFinalBalance` 同块解锁监控、`OasisAtomicRethBurnExecutor` 多池联合拆分与 Rust 异构子集内核）

1. 待 PR #16 文档 CI 全绿后复核并合入 `main`。
2. **Wave 49 三线推进（严格保持 `execution_eligible: false`、`release_permitted: false` 及原直连 5 bps 门禁隔离）**：
   - **路线 1 — Saturn-1 `Pending validator exit` 解锁事件探针与同块回跑监测（`USD 0`）**：针对本轮实测锁仓 `10.82 ETH`（尤其是仅剩 `1` 位退出验证者的 `0x5061840c…` 与锁仓 `6.93 ETH` 的 `0x39c3911c…`），监听 `RocketMegapoolManager` 最终余额结算事件（`notifyFinalBalance` / `exitingValidatorCount -> 0`），量化解锁块 `H+0` 竞争窗口、头名赢家 Gas 与可捕获边际；
   - **路线 2 — 合约侧原子多池拆分入口与 `24 ETH` 鲸鱼 Osaka 实链演练**：针对 Proof 4 实证在 `<= 10 rETH` 资金下全面胜出的 `multivenue_cl_split`（`+0.090–+0.094 ETH` 滑点节省），验证多池联合拆分（Ekubo + UniV3/V4 + `wstETH` 两跳）在 Osaka Anvil 真实 `24 ETH` 鲸鱼退出场景下的端到端结算与实测 Gas；
   - **路线 3 — 异构三类 `k=0..8` 调度器与 `reth-whale-exit-split` 接入只读雷达与 Rust 加速**：将三类异构子集搜索（`minipool_v3` / `megapool` / `node_distributor`）与 `24 ETH` 鲸鱼拆分报告纳入只读机会雷达并实测端到端延迟。
