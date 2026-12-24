# Wave 15 核验记录：三场所嵌套单 Burn 零库存执行器（`20 rETH` Osaka 实证）、实时主网位图缓存 Shadow 与 `1,144` 笔历史 Burn Rust 回测（2026-12-25）

- **日期**：2026-12-25
- **关联代码提交**：`eb89b48`、`bab9045`、`d0b5f6f`
- **权限与安全边界**：全程离线 / 本地与 Aleph Docker Osaka Anvil 主网分叉 / 免费只读公共 RPC（USD 0，零付费额度消耗），无任何真实私钥读取、签名或主网广播；所有分叉演练仅使用运行期 `Account.create()` 临时测试密钥，非纯真实状态的 `20.0 rETH` 分叉显式标注 `real_state_only: false` 与 `synthetic_backrun_collateral_wei`，回测显式标注 `frozen_orderbook_counterfactual: true`，全部输出保持 `shadow_only: true`、`execution_eligible: false`、`release_permitted: false`。

---

## 一、变更清单

1. **三场所嵌套单 Burn 零库存执行器与 Osaka 主网分叉回放（`d0b5f6f`）**
   - [OasisAtomicRethBurnExecutor.sol](../../contracts/src/OasisAtomicRethBurnExecutor.sol)、[OasisAtomicRethBurnExecutor.t.sol](../../contracts/test/OasisAtomicRethBurnExecutor.t.sol)
   - [run_atomic_reth_burn_fork_replay.py](../../scripts/run_atomic_reth_burn_fork_replay.py)、[test_run_atomic_reth_burn_fork_replay.py](../../tests/unit/test_run_atomic_reth_burn_fork_replay.py)
   - 保持 7 参构造函数完全不变，新增 Owner 专属白名单 `approvedUniV3Pools` / `setApprovedUniV3Pool(pool, wethToken)`（链上强校验 `token0 == RETH_TOKEN && token1 == wethToken` 并支持吊销）、`TriSplitParams` 与 `executeAtomicBurnTriSplit`：
     - 单笔交易内执行 `Ekubo.lock() -> UniV4.unlock() -> UniV3.swap() -> 唯一 1 次 rETH.burn(ekubo + uniV4 + uniV3) -> WETH9 包装清偿 UniV3 -> sync(0)+settle 清偿 UniV4 -> pay 清偿 Ekubo`；
     - EIP-1153 三阶段一次性回调状态机（`_CB_TRI_EKUBO = 5 -> _CB_TRI_UNIV4 = 6 -> _CB_TRI_UNIV3 = 7 -> _CB_NONE = 0`），热路径零持久 `SSTORE`，Slither `--fail-pedantic` **0 告警含 INFO**（33 合约 / 94 检测器），Foundry **`26/26`**（含 256 轮 fuzz、恶意回调与重入防护、`30 rETH` 超大单测试）。
   - `run_atomic_reth_burn_fork_replay.py` 新增 `--venue tri_split_ekubo_univ4_univ3`，严格验证 Ekubo `log0`、UniV4 `Swap`、UniV3 `Swap`（`0xc42079f9…`）、唯一 1 次 `TokensBurned` 与 `0 wei` 残差。
2. **实时主网 Shadow 接入 `tickBitmap` 周期/越界刷新与非刷新块零增量 RPC 缓存（`bab9045`）**
   - [reth_shadow_monitor.py](../../src/oasis_agent/fastpath/reth_shadow_monitor.py)、[run_reth_burn_live_shadow.py](../../scripts/run_reth_burn_live_shadow.py)、[test_reth_shadow_monitor.py](../../tests/unit/test_reth_shadow_monitor.py)
   - 新增 `--bitmap-refresh-blocks`（默认 `0` 严格向后兼容；`> 0` 时在首块、每 `N` 块或任意池越出缓存初始化 tick 边界时于 `RpcBudget` 内刷新位图，非刷新块直接将精确初始化 tick 搭便车合入既有单次 `Multicall3`——**0 额外 RPC**），同时把 24 档精确深度直通 Rust `parity` / `primary` 拆单路径（`38/38` 单测通过）。
3. **纯整数零 RPC 全量历史 Burn 实证反事实回测器（`eb89b48`）**
   - [reth_split_backtest.py](../../src/oasis_agent/fastpath/reth_split_backtest.py)、[run_reth_burn_split_backtest.py](../../scripts/run_reth_burn_split_backtest.py)、[test_reth_split_backtest.py](../../tests/unit/test_reth_split_backtest.py)
   - 严格 JSON 解析（拒绝浮点、`NaN`/`Infinity`、重复键），离线复演合并面板全部主网 burn 对照单 tick、位图多 tick 与轻库存机制，按 6 档规模与 6 档 `baseFee` 分层统计，接入编译版 Rust `optimize_cl_split` 主算与分层 0-wei 双算校验（`16/16` 单测通过）。

---

## 二、Aleph 实机与以太坊主网/分叉实测结果

### 1. Aleph Docker Osaka Anvil `20.0 rETH` 三场所嵌套单 Burn 真实主网分叉实证（区块 `26,701,700`）

- 首次尝试经免费 `eth.drpc.org` 拉取分叉账户状态遇 HTTP 408 免费超时按规停止；切换免费公开归档节点 `https://ethereum-rpc.publicnode.com` 单次直通（`reports/research/atomic-trisplit-20reth-wave15-20261225/tri_split_20reth.json`，`report_sha256 = 284debb4…`、`hardfork = osaka`、`real_state_only: false`、`synthetic_backrun_collateral_wei = 24,000,000,000,000,000,000`、`zero_inventory_start: true`）：
  - **跨协议实盘数学精度核验（对照 Wave 14 `probe.json` 纯整数离线预测）**：
    - **UniV3 `0x553e` (`univ3_100`, 跨 2 真实 tick)**：预测 `14,464,216,787,606,925,099 wei` vs **真实 EVM `univ3_weth_owed_wei = 14,464,216,787,606,925,099 wei`（精确 `0 wei` 误差！）**；
    - **Ekubo Core (`0x964a1828`, 跨 2 真实 tick)**：预测 `2,596,041,760,873,495,136 rETH` vs **真实 EVM `ekubo_reth_swapped_wei = 2,596,041,760,873,495,138 rETH`（`2.596e18` 中仅差 `2 wei`！）**；
    - **UniV4 (`0xc1acf514`)**：`5,084,749,900,694,520,684 rETH` 精确换入 `5,967,336,322,398,841,549 wei`（`univ4_swap_fee = 21,480` 动态费）。
  - **整笔零本金三场所单 Burn 结果**：
    - `reth_burned_wei = 20,000,000,000,000,000,002`（**`tokens_burned_event_count = 1`**、`single_burn_verified: true`、`tri_venue_swap_events_verified: true`）；
    - **`gas_used = 406,678`**（交易 Gas 费仅 `49,325,714,752,758 wei` = `0.0000493 ETH`）；
    - **`eth_redeemed_wei = 23,568,421,859,200,992,427`**、**`eth_owed_wei = 23,476,853,345,008,147,883`**；
    - **毛利 `91,568,514,192,844,544 wei`（`+0.09157 ETH`）**、直付 `coinbase` 贿赂 `10,000,000,000,000,000 wei`（`0.01 ETH`）、合约净留存 **`81,568,514,192,844,544 wei`（`+0.08157 ETH`）**，全残差 **`0 wei`**。

### 2. Aleph 零 RPC `1,144` 笔真实历史 Burn 全量反事实回测（Rust 0-wei 核验）

- 报告：`reports/research/reth-burn-split-backtest-wave15-20261225/backtest.json`（`report_sha256 = bd2723e5…`、`frozen_orderbook_counterfactual: true`、`rpc_cost_usd = "0"`），基于 20 切片 `25,744` 零断点连续块面板（`1,144` 笔 burn / `2,069.16 rETH`）+ 区块 `26,701,700` 位图深度 + 68 笔 6 档实测贿赂曲线：
  - **Rust 实机性能与一致性**：`2,284` 路评估总耗时 `8.45s`（Rust 均 `3,699 µs` vs Python 均 `50,086 µs` -> **`13.54×` 加速**），分层核验 `42` 路 **`rust_parity_mismatches = 0`**；
  - **单 tick vs 位图多 tick 结构冲击**：
    - 可成交数由 `1,061 / 1,144` 升至 **`1,144 / 1,144`（100%）**；
    - **位图挽救 `83` 笔历史主网超大单**（含 `20 rETH+` 档 **`80 / 80`（100%）全部挽救且全部选入 3 腿 `tri_split`**），挽救总量 **`2,007.45 rETH`（占全部历史 burn 成交量的 `97.02%`！）**，最大单笔挽救 **`81.4648 rETH`**；
    - 共 **`226` 笔**拆单优于最优单池（`73` 笔 2 腿 + **`153` 笔 3 腿**），扣 `48,500` 增量腿 Gas 后相对单池累计节省 **`+1,022,467,773,224,273,747 wei`（`+1.0225 ETH`）**（其中 `20 rETH+` 档独占 `+0.9696 ETH`），并在单 tick 可行区间额外由位图直接省下 `+0.009855 ETH`。

### 3. Aleph 实时主网 6 块位图缓存 Shadow + Rust 双算实测（区块 `26,701,911–26,701,916`）

- 报告：`reports/research/reth-burn-live-shadow-wave15-bitmap-rust-20261225/shadow_report.json`（`report_sha256 = 68e942cb…`、`26 / 40` 免费请求、`fault: null`、`--bitmap-refresh-blocks 3`）：
  - **刷新与零增量 RPC 缓存命中**：`bitmap_refresh_count = 2`（块 `26,701,911` `initial` + 块 `26,701,914` `periodic` 各 `+2` RPC），**`bitmap_cached_hit_blocks = 4 / 6`**（4 个非刷新块 **`bitmap_extra_rpc_calls = 0`** 完整搭便车读出全部 `24` 个精确多 tick 节点），持续锁定悬崖 `c1acf514: -1435`、`e8cd99d0: -3570`；
  - **实时大单解锁与 Rust 加速**：`20.0 rETH` 在 **6/6 实时主网块**全部可行并由 3 腿拆单净省最高 **`+10,719,938,069,559,367 wei`（`+0.01072 ETH`）**；**`30 / 30` 实盘 0-wei 一致**，Rust 均 **`31.03 ms`** vs Python 均 **`471.79 ms`**（**`15.20×` 实盘加速**）。

---

## 三、全量门禁与线上 CI 验证

| 门禁 | 环境 | 结果 | 摘要 |
| --- | --- | :---: | --- |
| `make rust-check` | 本机 macOS | **EXIT 0** | **`60/60`** Rust 单元测试全过、`cargo fmt` / `clippy -D warnings` 0 警告 |
| `pytest` + `ruff` + `mypy` + `check_dashboard` | 本机 macOS | **EXIT 0** | 全套 **`7,681 passed, 138 subtests passed`**（初跑因上轮 `slither` 清理测试 Mock 产物缺 `MockAtomicERC20.json`，重建 `forge build` 后实合约复验全通） |
| `forge test` + `forge lint` | 本机 macOS | **EXIT 0** | **`195 / 195`** Foundry 测试全过（含 `OasisAtomicRethBurnExecutorTest` **`26/26`**）、0 lint 告警 |
| `slither --fail-pedantic`（`OasisAtomicRethBurnExecutor.sol`） | 本机 macOS | **EXIT 0** | **0 告警含 INFO**（33 合约 / 94 检测器）；全仓 114 合约 `--fail-low` 0 告警 |
| `make security-check` + `make profit-deployment-check` + `git diff --check` | 本机 macOS | **EXIT 0** | Bandit / Secrets / pip-audit / compose policy 全部通过 |
| Aleph Wave 15 `pytest`（原生 `liboasis_core.so`） | Aleph Linux | **EXIT 0** | `83 passed, 8 skipped`（仅无裸机 `anvil` 跳过，Docker Osaka 演练另已全过） |
| GitHub Actions CI (`51634364797`, Wave 14 `83f8ede`) | GitHub Actions | **4/4 GREEN** | 全 4 个工作流 job 绿色通过 |
| GitHub Actions CI (`51640348741`, Wave 15 `d0b5f6f`) | GitHub Actions | **运行中** | 已触发在线全量 CI 核验 |
