# Wave 14 核验记录：嵌套单 Burn 拆单 PBS 四场景演练、实时主网 Rust 14.6× 拆单双算与 4-RPC `tickBitmap` 全深度测绘（2026-12-25）

- **日期**：2026-12-25
- **关联代码提交**：`53e372d`、`f8d6021`、`a2979f0`
- **权限与安全边界**：全程离线 / 本地与 Aleph Docker Osaka Anvil 主网分叉 / 免费只读公共 RPC（USD 0，零付费额度消耗），无任何真实私钥读取、签名或主网广播；所有分叉演练仅使用运行期 `Account.create()` 临时测试密钥，原始已签名交易字节严格脱敏不落盘，非纯真实状态的 `5.0 rETH` 对照分叉显式标注 `real_state_only: false` 与 `synthetic_backrun_collateral_wei`，全部输出保持 `shadow_only: true`、`execution_eligible: false`、`release_permitted: false`。

---

## 一、变更清单

1. **嵌套单 Burn 拆单统一 4 场景 PBS Bundle 演练（`53e372d`）**
   - [pbs_bundle.py](../../src/oasis_agent/fastpath/pbs_bundle.py)、[run_pbs_bundle_fork_drill.py](../../scripts/run_pbs_bundle_fork_drill.py)、[test_pbs_bundle.py](../../tests/unit/test_pbs_bundle.py)
   - 将第 4 种执行器模式 `atomic_split_ekubo_univ4`（`OasisAtomicRethBurnExecutor.executeAtomicBurnEkuboUniV4Split`）纳入 `PbsExecutorMode` / `ALLOWED_EXECUTOR_MODES` / `ATOMIC_EXECUTOR_MODES` 与统一 4 场景快照演练：
     - 严格 fail-closed 校核 `tokens_burned_event_count == 1`（`split_burn_event_missing` / `split_multiple_burns_detected`）、`single_burn_verified == True`、`ekubo_swap_event_verified == True`、`univ4_swap_event_verified == True`、`0 wei` 起始库存与 `0 wei` 原子/`coinbase` 残差，并对非拆单模式拒绝任何拆单专属字段（`split_fields_unexpected`）；
     - 完整保留 `inventory` / `atomic_ekubo` / `atomic_univ4` 原有默认参数与接口兼容，新增 6 项单测与离线 Osaka Anvil 实合约端到端回归（`21/21` 通过）。
2. **实时主网 Shadow 接入编译版 Rust 多 tick 拆单内核与 `48,500` 增量腿 Gas 校准（`f8d6021`）**
   - [reth_shadow_monitor.py](../../src/oasis_agent/fastpath/reth_shadow_monitor.py)、[run_reth_burn_live_shadow.py](../../scripts/run_reth_burn_live_shadow.py)、[test_reth_shadow_monitor.py](../../tests/unit/test_reth_shadow_monitor.py)
   - 基于 Wave 13 Aleph Osaka Anvil 实测第二条 DEX 腿增量 Gas（`48,326` gas），将默认拆单增量腿 Gas 校准为 `DEFAULT_SHADOW_SPLIT_EXTRA_LEG_GAS = 48_500`（保留 `LEGACY_SHADOW_SPLIT_EXTRA_LEG_GAS = 55_000`），通过 `RethShadowConfig` 与 `--split-extra-leg-gas` 同步传入 Python 与 Rust 拆单器；
   - 新增 `--rust-split-mode {off,parity,primary}`（启用 `--use-rust-kernel` 与拆单路由时默认 `parity`，未启用时拒绝并退出码 2，启动前对原生库执行 fail-closed 预检）：
     - `parity` 模式在每个主网块上使用完全相同的实时池快照、实测相邻 `tick_deltas_by_venue`、`baseFee` 与 `48,500` 增量腿 Gas 同时运行 Python 与 Rust `bridge.optimize_cl_split`，逐字段逐类型核对每条方案与每条腿，零浮点纯整数记录 `rust_split_evaluated_count`、`rust_split_parity_mismatches`、微秒延迟与 `rust_split_speedup_bps`；
     - `primary` 模式直接以 Rust 输出驱动 `split_routing_ladder`，保持下游指标与风控不变量完全一致（`34/34` 单测通过）。
3. **纯整数 Ethereum L1 `tickBitmap` 精确初始化 tick 发现引擎与 4-RPC 主网全深度探针（`a2979f0`）**
   - [cl_tick_bitmap.py](../../src/oasis_agent/fastpath/cl_tick_bitmap.py)、[probe_reth_cl_tick_bitmaps.py](../../scripts/probe_reth_cl_tick_bitmaps.py)、[test_cl_tick_bitmap.py](../../tests/unit/test_cl_tick_bitmap.py)
   - 通过 `keccak` 与仓库固定 `@uniswap/v4-periphery` 源码双重核定规范选择器：UniV3 `tickBitmap(int16)` = **`0x5339c296`**、UniV4 `StateView.getTickBitmap(bytes32,int16)` = **`0x1c7ccb4c`**；
   - 精确实现 Solidity `TickBitmap` 有符号向下取整压缩与按方向多字位图扫描（`eth_reth` 向下 `<= compressed`、`reth_weth` 向上 `>= compressed + 1`），仅对位图命中的真实已初始化 tick 发起单次 `Multicall3` 深度读取并叠加 Ekubo 多槽 `ExposedStorage.sload()`，fail-closed 追踪累计流动性合法性与 `L_next == 0` 精确流动性悬崖（`74/74` 单测通过）。

---

## 二、Aleph 实机与主网/分叉实测结果

### 1. Aleph Docker Osaka Anvil `atomic_split_ekubo_univ4` 四场景 PBS Bundle 分叉演练（区块 `26,688,871`）

- 报告：`reports/research/pbs-bundle-drill-atomic-split-wave14-20261225/drill.json`（`report_sha256 = 6c573985…`、`hardfork = osaka`、`real_state_only: false`、显式标注 `synthetic_backrun_collateral_wei = 6,000,000,000,000,000,000`）：
  - **全部 12 项核心不变量通过（`all_invariants_passed: true`）**：`admitted_scenario_passed`、`single_burn_verified`、`dual_venue_swap_events_verified`、`zero_inventory_atomic_start`、`zero_wei_atomic_residual`、`zero_wei_coinbase_residual`、`raw_signed_tx_redacted`、`negative_control_a_blocked`、`negative_control_b_rejected`、`zero_wei_revert_coinbase_paid`、`negative_control_c_blocked`。
  - **场景 1（Admitted PBS Bundle）**：`max_priority_fee_per_gas = 0`、`max_fee_per_gas = 381,435,204`（`1.125×` baseFee）、`gas_used = 261,894`、Ekubo 换得 `816,694,940,285,799,828` rETH + UniV4 换得 `4,183,600,000,000,000,000` rETH -> 合并执行唯一 1 次 `rETH.burn(5,000,294,940,285,799,828)` -> 毛利 `71,185,156,512,839,557 wei`、直付 `coinbase` 贿赂 `10,000,000,000,000,000 wei`（`0.01 ETH`，`coinbase_residual_wei = 0`）、合约净留存 `61,185,156,512,839,557 wei`（扣 `88,796,081,257,410 wei` Gas 后净利 `61,096,360,431,582,147 wei`），脱敏 `eth_callBundle` / `mev_simBundle` 载荷零原始签名泄露。
  - **三项负控**：Neg A（10× 错价爆仓 `fee_cap_exceeds_multiplier` 预拦截，0 交易上链）、Neg B（不可达 `minNetEthAfterBribe` `status = 0`、`coinbase_diff_wei = 0`、`tx_reverted` 拒收）、Neg C（超额贿赂 `bribe_exceeds_cap` 预拦截，0 交易上链）。

### 2. Aleph 4-RPC 实时主网 `tickBitmap` 5 场所全深度测绘与 Mega-Burn 挽救（区块 `26,701,700`）

- 报告：`reports/research/reth-cl-tick-bitmap-probe-wave14-20261225/probe.json`（`report_sha256 = 9f2556ae…`、`base_fee_wei = 180,903,106`、**仅耗 `4 / 10` 免费 RPC 请求**、`rpc_cost_usd = "0"`、`fault: null`；Rust 7 档实测 **`parity_ok: true`、`max_abs_diff_wei = "0"`、`52.58 ms` vs `815.64 ms` -> `155,131 bps` / `15.51×` 真实加速**）：

| 场所 | 位图扫描跨度（tick spacings） | 窗口内已初始化 tick / 已验证 | 单 tick 容量（rETH） | 位图多 tick 实测容量（rETH） | 精确流动性悬崖（`L_next = 0`） |
| --- | ---: | :---: | ---: | ---: | :---: |
| **`univ3_100`** (`ts=1`) | `476` | `15 / 8` | `0.00914` | **`224.974`（`24,604×`！）** | 无（窗口内持续有深度） |
| **`ekubo_eth_reth_964a1828`** (`ts=1000`) | 8 相邻槽 `sload` | `4 / 8 槽` | `1.14384` | **`9.559`（`8.36×`）** | 无（`-165,000` 后仍余 `9.52e20`） |
| **`univ3_500`** (`ts=10`) | `355` | `4 / 4` | `0.00851` | **`1.580`（`185.7×`）** | 无 |
| **`univ4_eth_reth_c1acf514`** (`ts=205`) | **`506`**（>10 万 bps） | **`1 / 1`** | `11.29205` | **`11.292`** | **实证唯一悬崖 `-1435`** |
| **`univ4_eth_reth_e8cd99d0`** (`ts=10`) | `356` | `3 / 3` | `0.00419` | **`1.073`（`256×`）** | **实证悬崖 `-3570`** |

- **7 档规模（`0.1–50 rETH`，含 `48,500` 增量腿 Gas）对比结论**：
  - `0.1 rETH` 自动保单腿（`65 bps`）；`1 / 2 / 5 rETH` 3 腿拆单净省最高 `+1,546,809,789,546,541 wei`；
  - **`10.0 rETH`**：位图多 tick 将价差从单 tick `41 bps` 抬升至 **`46 bps`（位图直接净省 `+5 bps` / `+0.005935 ETH`，相对单池净省 `+0.01138 ETH`）**；
  - **`20.0 rETH` 与 `50.0 rETH`**：单 tick 与盲扫 `±3` 均不可成交，位图发现 `univ3_100` 隐藏深度后 **100% 挽救成交**（`20 rETH` 3 腿 `12.319 univ3_100 + 5.085 univ4_c1acf514 + 2.596 ekubo` `41 bps` 净省 **`+0.01192 ETH`**；`50 rETH` 3 腿 `41.896 univ3_100 + 5.318 univ4_c1acf514 + 2.786 ekubo` `37 bps` 净省 **`+0.01321 ETH`**）。

### 3. Aleph 实时主网 6 块 Shadow Rust 拆单双算实测（区块 `26,701,701–26,701,706`）

- 报告：`reports/research/reth-burn-live-shadow-wave14-rust-split-20261225/shadow_report.json`（`report_sha256 = 16013695…`、`21 / 40` 免费请求、`fault: null`、实盘捕获 `1` 笔真实主网 burn、`multitick_ticks_loaded = 78` 覆盖全部 5 场所）。
- **`rust_split_mode = "parity"` + `split_extra_leg_gas = 48,500`**：
  - **`rust_split_evaluated_count = 30`（6 块 × 5 规模档）**、**`rust_split_parity_mismatches = 0`**、**`rust_parity_mismatches = 0`**；
  - **实盘延迟对比**：Rust 均 **`19,352 µs`（`19.35 ms`，最大 `21.70 ms`）** vs Python 均 **`281,823 µs`（`281.82 ms`）** -> **`rust_split_speedup_bps = 145,628`（实盘 `14.56×` 真实加速！）**；
  - **`depth_venue_override_count = 6/6`**、**`split_beats_single_blocks = 6/6`**（单块最高拆单净省 **`+1,548,323,094,694,540 wei`**）。

### 4. Aleph 7 天只读前向守护 `PID 17609` 连续运行超 24 小时（Run 0019 零故障）

- 守护进程已连续无故障运行 **`1 天 00 小时 09 分`**；零 RPC 刷新 `reports/research/reth-burn-campaign-dashboard-wave14-20261225/dashboard.json`（`dashboard_sha256 = 945ca792…`、`merged_panel_sha256 = 97b33d85…`）：
  - **连续覆盖**：`20` 个切片（基础 2 日 + Runs 0001–0019），**`25,744` 个零断点连续主网区块（`26,675,912–26,701,655`）**，`gaps: []`，**`1,144` 次 burn（Phase 1 1,500 目标已完成 `76.26%`）**、**`244` 笔完整收据**，累计消耗免费配额 `313 / 3,500`（`8.94%`），Phase 1 门禁 **`2 / 4` 通过**。

---

## 三、全量门禁与线上 CI 验证

| 门禁 | 环境 | 结果 | 摘要 |
| --- | --- | :---: | --- |
| `make rust-check` | 本机 macOS | **EXIT 0** | **`60/60`** Rust 单元测试全过、`cargo fmt` / `clippy -D warnings` 0 警告 |
| `make check` | 本机 macOS | **EXIT 0** | `pytest` **`7,668 passed, 138 subtests passed`**、Foundry **`167 + 22 passed`**（含 `OasisAtomicRethBurnExecutorTest` `20/20`）、`ruff` / `mypy` / `forge lint` 0 告警 |
| `make security-check` | 本机 macOS | **EXIT 0** | `pip-audit`、`bandit -ll`（`194,703` LOC，0 Med/High）、`scripts.check_secrets` 全过 |
| `make contract-security-check` | 本机 macOS | **EXIT 0** | Slither `--fail-low`（111 合约 / 94 检测器）0 Low+ |
| `make profit-deployment-check` | 本机 macOS | **EXIT 0** | `passed: true` |
| Wave 14 实合约 / 原生 `liboasis_core.so` 回归 | 本机 & Aleph Linux | **EXIT 0** | 全部 4 套件（`pbs_bundle` / `reth_shadow_monitor` / `cl_tick_bitmap` / `rust_cl_multitick_parity`）`130 passed, 4 skipped`（仅无裸机 `anvil` 跳过，Docker Osaka 演练另已全过） |
| `git diff --check` | 本机 macOS | **EXIT 0** | 0 空白/格式问题，原有未提交文件未触碰 |
| GitHub Actions CI (`51593532357`, Wave 13 `84c785e`) | GitHub Actions | **4/4 GREEN** | 全 4 个工作流 job 绿色通过 |
| GitHub Actions CI (`51633703635`, Wave 14 `a2979f0`) | GitHub Actions | **3/4 GREEN + 1 进行中** | `Rust fastpath kernel`、`Solidity hook`、`Profit-engine deployment confinement` 已全部 `success`；`Python safety and accounting` 收尾中 |
