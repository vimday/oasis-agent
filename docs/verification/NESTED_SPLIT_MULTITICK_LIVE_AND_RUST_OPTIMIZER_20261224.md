# Wave 13 核验记录：零增量 RPC 实时多 tick 读取、嵌套单次 Burn 拆单执行器与 Rust 10.8× 多 tick 拆单内核（2026-12-24）

- **日期**：2026-12-24
- **关联代码提交**：`49c7ee3`、`649dee9`、`555287a`
- **权限与安全边界**：全程离线 / 本地与 Aleph Docker Osaka Anvil 主网分叉 / 免费只读公共 RPC（USD 0，零付费额度消耗），无任何真实私钥读取、签名或主网广播；所有分叉演练仅使用运行期 `Account.create()` 临时测试密钥，非纯真实状态的 `5.0 rETH` 对照分叉显式标注 `real_state_only: false` 与 `synthetic_backrun_collateral_wei`，全部输出保持 `shadow_only: true`、`execution_eligible: false`、`release_permitted: false`。

---

## 一、变更清单

1. **零增量 RPC 跨协议实时多 tick 流动性探测（`49c7ee3`）**
   - [cl_tick_probe.py](../../src/oasis_agent/fastpath/cl_tick_probe.py)、[reth_shadow_monitor.py](../../src/oasis_agent/fastpath/reth_shadow_monitor.py)、[run_reth_burn_live_shadow.py](../../scripts/run_reth_burn_live_shadow.py)
   - [test_cl_tick_probe.py](../../tests/unit/test_cl_tick_probe.py)、[test_reth_shadow_monitor.py](../../tests/unit/test_reth_shadow_monitor.py)
   - 将相邻初始化 tick 读取直接合入既有每块单次 `Multicall3.aggregate3`（**0 额外 RPC 请求**），同时覆盖三种底层编码：
     - **Uniswap v3**：`ticks(int24)`（`0xf30dba93`）解码 8 字结构中的有符号 `liquidityNet`；
     - **Uniswap v4**：`StateView.getTickLiquidity(bytes32,int24)`（`0xcaedab54`）按 `poolId` 与相邻 `tickSpacing` 边界解码 `(liquidityGross, liquidityNet)`；
     - **Ekubo Core**：依据 `CoreStorageLayout.poolTicksSlot` 与 `tickInfo.sol`（低 128 位有符号 `liquidityDelta`、高 128 位 `uint128` gross），通过单次多槽 `ExposedStorage.sload()`（`0x380eb4e0`）批量读取相邻 tick；
   - 默认经 `--read-adjacent-ticks --adjacent-tick-steps 3` 接入实时主网 Shadow，并把实测 `next_ticks` 直接喂入多 tick 拆单路由器。
2. **嵌套闪电记账单次 `rETH.burn()` 双场所拆单执行器（`649dee9`）**
   - [OasisAtomicRethBurnExecutor.sol](../../contracts/src/OasisAtomicRethBurnExecutor.sol)、[OasisAtomicRethBurnExecutor.t.sol](../../contracts/test/OasisAtomicRethBurnExecutor.t.sol)
   - [run_atomic_reth_burn_fork_replay.py](../../scripts/run_atomic_reth_burn_fork_replay.py)、[test_run_atomic_reth_burn_fork_replay.py](../../tests/unit/test_run_atomic_reth_burn_fork_replay.py)
   - 新增 `EkuboUniV4SplitParams` 与 `executeAtomicBurnEkuboUniV4Split`：在单笔交易中执行 `Ekubo.lock() -> UniV4.unlock() -> 合并执行唯一一次 rETH.burn(ekuboReth + uniV4Reth) -> 同步清偿 UniV4 与 Ekubo`，全程采用 EIP-1153 两阶段一次性回调状态机（`_CB_SPLIT_EKUBO = 3 -> _CB_SPLIT_UNIV4 = 4 -> _CB_NONE = 0`）、零持久 `SSTORE`、严格守卫双场所滑点与总 `minNetEthWei`；同步小幅压缩既有单场所热路径（UniV4 `215,320` gas `−185`、Ekubo `326,836` gas `−255`）。
   - `run_atomic_reth_burn_fork_replay.py` 新增 `--venue split_ekubo_univ4`，强校验 `tokens_burned_event_count == 1`、`single_burn_verified == true`、双场所 `Swap` 事件与零残差不变量。
3. **编译版 Rust Checked-Integer 多 tick 步进与 1/2/3 腿拆单优化内核（`555287a`）**
   - [cl_multitick.rs](../../crates/oasis-core/src/cl_multitick.rs)、[lib.rs](../../crates/oasis-core/src/lib.rs)、[ffi.rs](../../crates/oasis-core/src/ffi.rs)
   - [bridge.py](../../src/oasis_agent/fastpath/bridge.py)、[test_rust_cl_multitick_parity.py](../../tests/unit/test_rust_cl_multitick_parity.py)
   - 在 `crates/oasis-core` 内以全检 `U256`/`U512`（含 Knuth Algorithm D `U512` 精确整数除法，零浮点、零新增依赖）完整落地多 tick CL 步进器与含多腿增量 Gas 的 1/2/3 腿黄金分割拆单优化器，暴露 `catch_unwind` 保护的 C-ABI `oasis_optimize_cl_split_json` 并接入 `FastpathBridge.optimize_cl_split(...)`，与 Python [cl_multitick_router.py](../../src/oasis_agent/fastpath/cl_multitick_router.py) 实现 **0-wei / 0-bps 逐位一致**。

---

## 二、Aleph 实机与主网/分叉实测结果

### 1. Rust 多 tick 拆单优化器实机编译、0-wei 校验与 `10.83×` 加速（Aleph Intel i7-13700）

- `make rust-check`：**`60/60` Rust 测试全过**（`9.81s`，`cargo fmt` / `clippy -D warnings` 0 警告）；原生 release `liboasis_core.so` 编译通过（`18.35s`）；Aleph Wave 13 `pytest` **`46 passed, 3 skipped`**（含 `test_rust_cl_multitick_parity.py` 实机全过）。
- 实测主网区块 `26,698,188`（5 真实场所 × 5 规模档 `0.1 / 1 / 2 / 5 / 20 rETH`，100 轮 Rust vs 25 轮 Python）：
  - **`parity_mismatches = 0`**（所有规模、单腿/多腿拆单配比、成本与价差逐 wei 一致）；
  - **Rust release C-ABI**：**`p50 = 10,882.5 µs`（`10.88 ms`）** / `p95 = 11.18 ms` / `p99 = 12.16 ms`；
  - **Python 纯整数基线**：**`p50 = 117,894.81 µs`（`117.89 ms`）**；
  - **实测净加速**：**`10.83×`**。

### 2. Aleph Docker Osaka Anvil `5.0 rETH` 单场所 vs 嵌套单 Burn 拆单头对头分叉证明（区块 `26,688,871`）

- 相同分叉锚点（`chain_id = 1`、`hardfork = osaka`、`fork_block = 26,688,871`、`block_base_fee_wei = 339,053,515`、`bribe_wei = 0`、`zero_inventory_start: true`；为对比 `5.0 rETH` 完整大单执行，显式标注 `real_state_only: false`、`synthetic_backrun_collateral_wei = 6,000,000,000,000,000,000`）：

| 执行路径 | `report_sha256` | `rETH.burn` 次数 | `gas_used` | 交易 Gas 费（wei） | 毛利（wei） | 扣真实 EVM Gas 后净利（wei） | 残差 |
| --- | --- | :---: | ---: | ---: | ---: | ---: | :---: |
| 单场所 UniV4 (`executeAtomicBurnUniV4`, `5.0000 rETH`) | `6bdbe6ff…` | `1` | `206,480` | `70,007,769,777,200` | `68,980,713,582,207,227` | `68,910,705,812,430,027` | `0 wei` |
| **嵌套拆单 Ekubo+UniV4 (`executeAtomicBurnEkuboUniV4Split`, `0.8167 + 4.1836 = 5.0003 rETH`)** | `ebe11a4c…` | **`1`** | **`254,806`**（`+48,326`） | `86,392,869,943,090`（`+16,385,100,165,890`） | **`71,185,156,512,839,557`** | **`71,098,763,642,896,467`** | **`0 wei`** |
| **嵌套拆单净增量** | — | **共享单次 Burn** | **`+48,326` gas** | `+0.000016 ETH` | **`+2,204,442,930,632,330`** | **`+2,188,057,830,466,440`（`+0.002188 ETH` / `+3.18%`）** | **`0 wei`** |

- 关键结论：嵌套闪电记账把第二条 DEX 腿的真实链上增量 Gas 压至 **`48,326` gas**（甚至低于先前模型保守假设的 `55,000` gas），在 `5.0 rETH` 规模下扣完真实 EVM Gas 后净增收 **`+0.002188 ETH`（`+3.18%`）**，且双场所 `Swap`、单次 `TokensBurned` 与 `0 wei` 残差全部通过。

### 3. Aleph 实时主网 Shadow 零增量 RPC 多 tick 实测与“精确流动性悬崖”发现（区块 `26,700,472–26,700,477`）

- 报告：`reports/research/reth-burn-live-shadow-wave13-multitick-20261224/shadow_report.json`（`report_sha256 = 5c737dab…`，**`21 / 40` 免费请求——相对 Wave 12 零额外 RPC 开销**，`fault: null`，USD 0，`rust_kernel_evaluated_count = 6`，`rust_parity_mismatches = 0`，`rust_mean_latency_us = 231`）。
- **`multitick_depth_loaded_venues` 全部 5 场所覆盖**（`ekubo_eth_reth_964a1828`、`univ3_100`、`univ3_500`、`univ4_eth_reth_c1acf514`、`univ4_eth_reth_e8cd99d0`），6 块共实时解码 **`79` 个真实链上相邻 tick**（区块 `26,700,473–26,700,476` 每块 `15` 个、`26,700,477` `13` 个、`26,700,472` `6` 个）。
- **核心链上实证发现**：
  - **Uniswap v4 深池 `c1acf514` 存在精确到单 wei 的 100% 流动性悬崖**：区块 `26,700,472` 活跃 tick `-1354` 的 `L = 3,644,117,579,514,972,831,030`，而实时 `StateView.getTickLiquidity(poolId, -1435)` 读出的 **`liquidity_net = +3,644,117,579,514,972,831,030`**——向下穿越 `-1435` 后活跃流动性瞬间归零（`L - liquidity_net == 0`）。
  - **Ekubo Core 多槽 `sload` 实证连续深度**：实时解出 `-157,000`（`+18,198,804,639,339,304,732`）与 `-158,000`（`+142,944,412,924,386,940,015`），证实 Ekubo 穿越两档后仍有约 `3.00 × 10^21` 活跃深度。
  - **路由与风控效果**：`depth_venue_override_count = 6/6`、`split_beats_single_blocks = 6/6`（真实相邻 tick 甚至在 **`1.0 rETH`** `+11,597,224,645,432 wei` 与 **`2.0 rETH`** `+39,596,307,022,409 wei` 即触发跨 tick 3 腿拆单，**`5.0 rETH`** 扣 2 增量腿 Gas 后净省高达 **`+1,495,157,564,516,654 wei`** / `+0.001495 ETH`）；同时在 **`20.0 rETH`** 上因读到 `c1acf514` `-1435` 真实悬崖而诚实拒单（`insufficient_multivenue_capacity`，`split_rescued_unfillable_count = 0/6`），消除了未读相邻 tick 时对跨 tick 深度的乐观幻觉。

### 4. Aleph 7 天前向采集 17 轮零 RPC 刷新（Run 0016–0017 暴增 `307` burn）

- 守护进程 `PID 17609` 连续无故障运行超 `20` 小时，Run 0016 捕获 **`227` burn**、Run 0017 捕获 **`80` burn**；零 RPC 离线刷新 `reports/research/reth-burn-campaign-dashboard-wave13-r17-20261224/dashboard.json`（`dashboard_sha256 = 78ffb563…`、`merged_panel_sha256 = 0e4a9a55…`）：
  - **连续覆盖**：`18` 个切片（基础 2 日 + Runs 0001–0017），**`24,550` 个零断点连续主网区块（`26,675,912–26,700,461`）**，`gaps: []`，**`1,108` 次 burn（Phase 1 1,500 目标已完成 `73.86%`！）**、**`223` 笔完整收据**、`65` 个独立地址，累计消耗免费活动配额 `276 / 3,500`（`7.88%`）。
  - **Phase 1 门禁**：**`2 / 4` 通过**（`zero_gaps` PASS、`high_base_fee_traces_30` `36/30` & `23/10` PASS；`target_burns_1500` 剩 `392` 笔，`campaign_runs_completed` `17/84`）。

---

## 三、全量门禁与线上 CI 验证

| 门禁 | 环境 | 结果 | 摘要 |
| --- | --- | :---: | --- |
| `make rust-check` | 本机 macOS & Aleph Linux | **EXIT 0** | **`60/60`** Rust 单元测试全过、`cargo fmt --check` / `clippy -D warnings` 0 警告 |
| `make check` | 本机 macOS | **EXIT 0** | `pytest` **`7,580 passed, 138 subtests passed`**、`check_dashboard`（10 模块）、Foundry **`167 + 22 passed`**（含 `OasisAtomicRethBurnExecutorTest` `20/20`）、`forge lint` 0 警告 |
| `make security-check` | 本机 macOS | **EXIT 0** | `pip-audit`、`bandit -ll`（`192,073` LOC，0 Med/High）、`scripts.check_secrets` 全过 |
| `make contract-security-check` + `slither --fail-pedantic` | 本机 macOS | **EXIT 0** | `OasisAtomicRethBurnExecutor.sol` **0 告警含 INFO**（30 合约 / 94 检测器）；全仓 111 合约 0 Low+ |
| `make profit-deployment-check` + `OASIS_REQUIRE_FOUNDRY_ARTIFACTS=1` E2E | 本机 macOS | **EXIT 0** | `passed: true`；ABI / Anvil 实合约回归 **`37/37`** |
| `git diff --check` | 本机 macOS | **EXIT 0** | 0 空白/格式问题，既有未提交文件保持未触碰 |
| GitHub Actions CI (`51519632799`, Wave 12) | GitHub Actions | **4/4 GREEN** | 全 4 个工作流 job 绿色通过 |
| GitHub Actions CI (`51592515729`, Wave 13 `555287a`) | GitHub Actions | **3/4 GREEN + 1 进行中** | `Solidity hook`、`Rust fastpath kernel`、`Profit-engine deployment confinement` 已全部 `success`；`Python safety and accounting` 正在收尾 |
