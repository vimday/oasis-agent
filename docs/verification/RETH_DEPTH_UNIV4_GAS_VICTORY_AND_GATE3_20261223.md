# Wave 11 核验记录：深度感知 CL 报价、UniV4 主网分叉 Gas 首胜与 Phase 1 Gate 3 达标（2026-12-23）

- **日期**：2026-12-23
- **关联代码提交**：`9d4f412`、`ffdc430`、`d9ebbc2`
- **权限与安全边界**：全程离线 / 本地与 Aleph Docker Anvil 主网分叉 / 免费只读公共 RPC（USD 0，零付费额度消耗），无任何真实私钥读取、签名或主网广播；所有分叉回放仅使用运行期 `Account.create()` 临时测试密钥，且全部输出保持 `execution_eligible: false`、`release_permitted: false`。

---

## 一、变更清单

1. **定向高 `baseFee` 贿赂 trace 采集扩展与纯离线加密合并器（`9d4f412`）**
   - [collect_reth_burn_bribe_traces.py](../../scripts/collect_reth_burn_bribe_traces.py)、[test_collect_reth_burn_bribe_traces.py](../../tests/unit/test_collect_reth_burn_bribe_traces.py)
   - [merge_reth_burn_bribe_traces.py](../../scripts/merge_reth_burn_bribe_traces.py)、[test_merge_reth_burn_bribe_traces.py](../../tests/unit/test_merge_reth_burn_bribe_traces.py)
   - 保持 `bribe_traces.json` 严格 20 键契约不变（所有下游模型与仪表盘无缝兼容，筛选参数写入 sidecar `selection_filters.json`）；支持 `--min-base-fee-wei`、`--max-base-fee-wei`、可重复 `--exclude-traces`（强制校验 `trace_sha256`）、`--prioritize-highest-base-fee-bands` 与 `--include-panel-burns`（原 SQLite 账本预扣留的受限 `eth_getTransactionReceipt` 补齐）；新增零网络加密合并器，逐一校验全部原始 `rpc/` 请求与响应字节 SHA-256 及规范去重一致性。
2. **纯整数集中流动性（CL）深度与价格冲击报价引擎（`ffdc430`）**
   - [cl_depth_quote.py](../../src/oasis_agent/fastpath/cl_depth_quote.py)、[test_cl_depth_quote.py](../../tests/unit/test_cl_depth_quote.py)
   - [reth_shadow_monitor.py](../../src/oasis_agent/fastpath/reth_shadow_monitor.py)、[test_reth_shadow_monitor.py](../../tests/unit/test_reth_shadow_monitor.py)、[run_reth_burn_live_shadow.py](../../scripts/run_reth_burn_live_shadow.py)
   - 实现与 Uniswap v3/v4 位精确对齐的 `uniswap_tick_to_sqrt_price_x96` 与高精度纯整数 `ekubo_tick_to_fixed_sqrt_ratio_x128`（相对误差 `< 3e-20`，与主网块 `26,694,373` / `0x582d7584` 0 bps 偏差）；同时覆盖 `eth_reth`（Ekubo Q128、UniV4 Q96）与 `reth_weth`（UniV3 Q96）单 tick 容量 `max_in_tick_reth_wei`、精确有限规模成本与滑点 `price_impact_bps`；超单 tick 边界 fail-closed，接入 `0.01 / 0.1 / 1.0 / 5.0 rETH` 四档梯队与 `--size-aware-pricing`（默认开启）。
3. **原子执行合约热路径审计优化与真实 Uniswap v4 主网分叉对标（`d9ebbc2`）**
   - [OasisAtomicRethBurnExecutor.sol](../../contracts/src/OasisAtomicRethBurnExecutor.sol)、[OasisAtomicRethBurnExecutor.t.sol](../../contracts/test/OasisAtomicRethBurnExecutor.t.sol)
   - [run_atomic_reth_burn_fork_replay.py](../../scripts/run_atomic_reth_burn_fork_replay.py)、[test_run_atomic_reth_burn_fork_replay.py](../../tests/unit/test_run_atomic_reth_burn_fork_replay.py)
   - 审计锁定 `@uniswap/v4-core@1.0.2` `PoolManager.sol:292-370`：确认 `_settle()` 在检查 `msg.value` 前会读取 `CurrencyReserves.getSyncedCurrency()`，故保留 `sync(address(0))` 防御恶意 minipool `SyncGriefing` DoS 并新增专项 Foundry 回归；在不削弱任何 Two-Zone 托管、EIP-1153 `nonReentrant` 与一次性回调门禁的前提下，通过消除冗余瞬态槽与零值清零为双路径省下 **`~1,450–1,543` gas**（Slither `--fail-pedantic` 仍保持 **0 告警含 INFO**）；为回放脚本新增 `--venue univ4`、规范 `PoolManager.Swap` 事件核验与显式标注的回环 `--fund-reth-collateral-wei`（区分 `real_state_only: true/false`）。

---

## 二、Aleph 实机与主网/分叉实测结果

### 1. Phase 1 Gate 3 正式通关（`2 / 4`）与 6 档完整实测贿赂曲线

- **补采与原账本续跑**：在合并至 Run 0007 的 8 切片零断点面板（`18,535` 连续块 `26,675,912–26,694,446`，`780` burn / `172` 收据，`merged_panel_sha256 = 6eea81a9…`）上，定向补采 `baseFee >= 0.2 Gwei`（优先 `0.8+` / `0.4–0.8 Gwei`）：
  - 首轮抓取 `6` 笔后在 `0xc95f3709…` 触发单次 `HTTP 408` 停机（`21` 次账本记录保留），随后按完全相同策略通过 `--resume` 在原 `original.sqlite3` 账本无缝续完 **`28 / 28` 笔**（累计 `77 / 100` 免费请求，USD 0，`fault: null`，`trace_sha256 = 4af41a3f…`）。
- **加密合并（零 RPC）**：`merge_reth_burn_bribe_traces.py` 校验全部原始 `rpc/` SHA-256 后将 Wave 8（40 笔）与 Wave 11（28 笔）合并为 **`68` 笔完整实测主网 trace**（`0` 冲突，`trace_sha256 = 2d0ce0f14e63211c2f98f4273d74a97eaecea744db9e80f95d1d0684800e4bdc`，见 `reports/research/reth-burn-bribe-traces-merged-wave11-20261223/merge_manifest.json`），**6 个 `baseFee` 分档全部填满（零盲区）**：

| `baseFee` 分档 | 总 trace 数 | `inventory_like` (`0x3f64`) `n` | `0x3f64` 实测出块支付 p50（占赎回 ETH） | 经济含义 |
| --- | ---: | ---: | ---: | --- |
| `0–0.05 Gwei` | 5 | 2 | **`119 bps`** | 原子竞品全员有竞争力，接近全价差竞拍 |
| `0.05–0.1 Gwei` | 17 | 9 | **`109 bps`** | 原子固定 gas 成本开始挤压小单 |
| `0.1–0.2 Gwei` | 10 | 5 | **`93 bps`** | 轻库存利润空间显现 |
| `0.2–0.4 Gwei` | 8 | 5 | **`55 bps`** | 约半数价差沉淀为净收益 |
| **`0.4–0.8 Gwei`** | **26** | **17** | **`31 bps`** | **Wave 11 新解封：原子竞品大面积出清，>75% 价差留存** |
| **`0.8 Gwei+`** | **2** | **1** | **`5 bps`** | **Wave 11 新解封：极低竞争压力，仅付约 5 bps** |

- **看板刷新与 Phase 1 门禁（`reports/research/reth-burn-campaign-dashboard-wave11-20261223/dashboard.json`，`dashboard_sha256 = dda43e96…`）**：
  - **`gates_passed = 2 / 4`**（`PHASE1_IN_PROGRESS`）：
    - `zero_gaps`：**PASS**（`18,535` 块，0 缺口）
    - **`high_base_fee_traces_30`**：**PASS**（`36 / 30` 总高费率 trace，`23 / 10` `inventory_like`）
    - `target_burns_1500`：`780 / 1,500`（`52.00%`，Aleph 守护 `PID 17609` 持续采集中）
    - `campaign_runs_completed`：`7 / 84`（`141 / 3,500` 请求，`4.02%` 预算）
  - 代入实测 6 档贿赂曲线后，`empirical_ekubo_136bps` 网格 `best_inventory_ev_wei` 从 `119,212,828,554,147 wei` 跃升至 **`173,535,666,862,756 wei`（`+45.6%`）**，准入格由 `14/24` 增至 **`16/24`**。

### 2. Aleph Docker Osaka Anvil 主网分叉：Two-Zone 合约首次正面击败真实主网赢家

| 分叉对标场景 | 区块与真实状态 | 报告哈希 (`report_sha256`) | 我方 Gas | 真实主网赢家 Gas | Gas 差值 | 结算与不变量 |
| --- | --- | --- | ---: | ---: | ---: | --- |
| **UniV4 `executeAtomicBurnUniV4`**（`poolId=0xc1acf514…`，`-0.8712 ETH` exactIn，0 minipool，`0 wei` 起始库存） | `26,688,871`（`real_state_only: false`，显式标注 `synthetic_backrun_collateral_wei = 882,619,898,815,903,522` 模拟同块 backrun 存款） | `259972ee…` | **`215,505`** | `245,244`（`0x87fdeb79…`） | **`-29,739`（−12.1%，首胜！）** | 逐 wei 复现 `749,069,653,071,770,071` rETH 销毁 → `882,619,898,815,903,522` ETH 赎回 → 付 `10,971,309,276,998,870` wei `coinbase` 贿赂 → 净利 **`+448,589,538,904,652 wei`**，全残差 **`0 wei`** |
| **Ekubo `executeAtomicBurnEkubo`**（`poolId=0x964a1828…`，3 minipool，`bribe=0`，`0 wei` 起始库存） | `26,676,074`（**`real_state_only: true`**，零合成状态） | `8d2bf3e0…` | **`327,091`** | `309,660`（无守卫 `0x582d7584…`） | `+17,431`（较 Wave 10 再省 `-1,543`） | 毛/净利 **`+315,499,150,154,684 wei`**，全残差 **`0 wei`** |

### 3. Aleph 深度感知实时主网 Shadow（区块 `26,694,908–26,694,913`）

- **报告**：`reports/research/reth-burn-live-shadow-wave11-depth-20261223/shadow_report.json`（`report_sha256 = 5a9d9e2f…`，`22 / 40` 免费请求，`fault: null`，USD 0，`--probe-size-reth-wei 100000000000000000`）。
- **深度覆盖率**：**`depth_venue_override_count = 6 / 6`（100% 实时区块）**——每一块边际最优均为薄池 `univ4_eth_reth_e8cd99d0`（`114 bps`，单 tick 容量仅 `0.0131 rETH`），深度感知报价器自动切换至深池 **`univ4_eth_reth_c1acf514`**（单 tick 容量 **`19.5423 rETH`**）。
- **区块 `26,694,908` 实时 4 档规模梯队**：
  - `0.01 rETH` → `univ4_eth_reth_c1acf514`（`113 bps`，滑点 `1 bps`）
  - `0.10 rETH` → `univ4_eth_reth_c1acf514`（`113 bps`，滑点 `1 bps`；`e8cd99d0` `0.0131 rETH` 与 `univ3_500` `0.0153 rETH` 均越出单 tick）
  - `1.00 rETH` → `univ4_eth_reth_c1acf514`（`110 bps`，滑点 `3 bps`；`ekubo_eth_reth_964a1828` 容量 `0.9219 rETH` 越出单 tick，`univ3_100` 容量 `1.4997 rETH` 可执行）
  - `5.00 rETH` → `univ4_eth_reth_c1acf514`（`98 bps`，滑点 `15 bps`，唯一单 tick 覆盖 5 rETH 场所）

---

## 三、全量门禁与线上 CI 验证

| 门禁 | 环境 | 结果 | 摘要 |
| --- | --- | :---: | --- |
| `make rust-check` | 本机 | 通过 | `cargo fmt`、`clippy -D warnings`、Rust `48/48` |
| `make check` | 本机 | 通过 | `compileall`、`ruff`、`mypy src`、`pytest` **`7,546 passed, 138 subtests passed`**、`check_dashboard`（`10` 模块）、Foundry `161 + 22 passed`（含 `OasisAtomicRethBurnExecutorTest` `14/14`）、`forge lint` `0` 警告 |
| `make security-check` | 本机 | 通过 | `pip-audit`、`bandit -ll`（`187,831` LOC，0 中高危）、`scripts.check_secrets` |
| `make contract-security-check` + `--fail-pedantic` | 本机 | 通过 | Slither 全库 `111` 合约 `0` Low+；`OasisAtomicRethBurnExecutor.sol` **`0` 告警（含 INFO）** |
| `make profit-deployment-check` + ABI E2E | 本机 | 通过 | `verify_profit_compose` `passed: true`；`OASIS_REQUIRE_FOUNDRY_ARTIFACTS=1` `37/37` 通过 |
| Aleph Wave 11 回归 | Aleph Linux x86_64 | 通过 | `79 passed, 2 skipped` |
| GitHub Actions CI (`51406877577` / `d9ebbc2`) | `ubuntu-latest` | 校验中/见提交记录 | `Rust fastpath kernel`、`Solidity hook`、`Profit-engine deployment confinement` 已 `success` |

---

## 四、未决阻塞与下一步安全动作

- **Phase 1 剩余 2 项时间积累型门禁**：`target_burns_1500`（`780 / 1,500`，`52.0%`）与 `campaign_runs_completed`（`7 / 84`），由 Aleph 守护 `PID 17609` 在原 `campaign.sqlite3` 账本低频持续推进。
- **下一步工程高 ROI 方向**：（1）将 `cl_depth_quote.py` 单 tick 报价扩展到**跨 tick 位图多 tick 模拟**（与 Rust `graph_arb.rs` 已有 bitmap 引擎对齐），使 `1–20 rETH` 大单在 Ekubo / UniV3 / UniV4 间实现多池拆单与跨 tick 精确比价；（2）把 `OasisAtomicRethBurnExecutor` 也接入 `pbs_bundle.py` / `run_pbs_bundle_fork_drill.py` 形成轻库存 + 零库存双执行器统一 PBS Bundle 演练闭环。仍保持 `execution_eligible: false`、`release_permitted: false`。
