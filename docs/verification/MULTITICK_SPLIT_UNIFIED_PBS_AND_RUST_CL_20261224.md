# Wave 12 核验记录：多 tick 跨场所拆单路由、双执行器统一 PBS 演练与 Rust CL 深度内核（2026-12-24）

- **日期**：2026-12-24
- **关联代码提交**：`bb8ef80`、`cbb3592`、`6a5ec0c`
- **权限与安全边界**：全程离线 / 本地与 Aleph Docker Anvil 主网分叉 / 免费只读公共 RPC（USD 0，零付费额度消耗），无任何真实私钥读取、签名或主网广播；所有分叉演练仅使用运行期 `Account.create()` 临时测试密钥，原始已签名交易字节严格脱敏不落盘，且全部输出保持 `shadow_only: true`、`execution_eligible: false`、`release_permitted: false`。

---

## 一、变更清单

1. **编译版 Rust Checked-Integer CL 深度与 Ekubo 内核（`bb8ef80`）**
   - [cl_depth.rs](../../crates/oasis-core/src/cl_depth.rs)、[lib.rs](../../crates/oasis-core/src/lib.rs)、[ffi.rs](../../crates/oasis-core/src/ffi.rs)
   - [bridge.py](../../src/oasis_agent/fastpath/bridge.py)、[test_rust_cl_depth_parity.py](../../tests/unit/test_rust_cl_depth_parity.py)
   - 在 `crates/oasis-core` 内以全检 `U256`/`U512` 整数（零 `f32`/`f64`、零新增依赖）完整实现 Ekubo `PoolState` 解码与定价、Uniswap/Ekubo TickMath、单 tick 深度报价与 5 场所梯队选优，暴露 `catch_unwind` 保护的 C-ABI `oasis_evaluate_cl_depth_json`（`#[serde(deny_unknown_fields)]`）并接入 `FastpathBridge.evaluate_cl_depth(...)`；在真实主网块 `26,694,373`（含精确边界 `13056920320108662` / `+1`）、`26,694,908` 与 `0x582d7584` 上与 Python 达成 **0-wei / 0-bps 逐位一致**。
2. **双执行器统一 PBS Bundle 模拟演练闭环（`cbb3592`）**
   - [pbs_bundle.py](../../src/oasis_agent/fastpath/pbs_bundle.py)、[run_pbs_bundle_fork_drill.py](../../scripts/run_pbs_bundle_fork_drill.py)、[test_pbs_bundle.py](../../tests/unit/test_pbs_bundle.py)
   - 统一接入 `--executor {inventory,atomic_ekubo,atomic_univ4}` 与 `--hardfork {osaka,prague,cancun}`（原子模式默认 `osaka`），覆盖 4 个快照隔离场景：（1）准入 PBS Bundle（0 priority fee、`1.125×` baseFee、`eth_callBundle` 与 `mev_simBundle` 规范载荷 SHA-256 脱敏摘要、`0 wei` `coinbase` 与原子残差）、（2）负控 A 10× 错价爆仓预拦截、（3）负控 B 零回滚门禁（`status == 0`、`0 wei` `coinbase`、`tx_reverted`）、（4）负控 C 超额贿赂上限预拦截（`max_bribe_wei + 1`、`bribe_exceeds_cap`）。
3. **纯整数多 tick 集中流动性步进器与含 Gas 跨场所拆单路由器（`6a5ec0c`）**
   - [cl_multitick_router.py](../../src/oasis_agent/fastpath/cl_multitick_router.py)、[test_cl_multitick_router.py](../../tests/unit/test_cl_multitick_router.py)
   - [reth_shadow_monitor.py](../../src/oasis_agent/fastpath/reth_shadow_monitor.py)、[run_reth_burn_live_shadow.py](../../scripts/run_reth_burn_live_shadow.py)、[test_reth_shadow_monitor.py](../../tests/unit/test_reth_shadow_monitor.py)
   - 实现 `quote_cl_multitick_exact_out`（支持 `eth_reth` 向下 `L - liquidity_net` 与 `reth_weth` 向上 `L + liquidity_net`，0 跨 tick 时与单 tick 报价 0-wei 一致，非法负数流动性/乱序/越界 fail-closed）以及 `optimize_multivenue_split_exact_out` / `build_multivenue_split_ladder`（`0.1 / 1 / 2 / 5 / 20 rETH`），显式计入每增加一条腿的增量 Gas `(len(legs) - 1) * 55,000 * base_fee_wei`，严格满足「仅当扣完多腿 Gas 后总成本严格低于最优单池，或单池无法承接时」才拆单的经济不变量，并默认接入实时主网 Shadow（`--enable-split-routing`）。

---

## 二、Aleph 实机与主网/分叉实测结果

### 1. Rust CL 深度内核编译、0-wei 校验与 C-ABI 延迟基准（Aleph Linux x86_64 Intel i7-13700）

- `make rust-check`：**`54/54` Rust 单元测试通过**（`9.68s`，`cargo fmt` / `clippy -D warnings` 0 警告），原生 release `liboasis_core.so` 编译通过（`15.70s`）。
- Wave 12 Aleph 回归：`55 passed, 3 skipped`（仅本地 `anvil` E2E 在无裸机 `anvil` 的 Aleph 上跳过，`test_rust_cl_depth_parity.py` 与 `test_rust_reth_burn_parity.py` 均 100% 实测通过）。
- `500` 轮 × `5` 真实主网场所 × `4` 规模档（`10,000` 次报价）：**`parity_mismatches = 0`**，Rust C-ABI JSON 往返 **`p50 = 163.91 µs` / `p95 = 201.76 µs` / `p99 = 255.09 µs`**（对照纯 Python `150.15 µs`；诚实结论：20 次微小报价跨 Python JSON-C-ABI 存在序列化固定开销，该 Rust 内核的核心价值在于原生常驻 Rust 热循环直接零序列化调用及跨语言逐 wei 审计）。

### 2. 过夜 13 轮零断点主网看板刷新（零 RPC）

- 守护进程 `PID 17609` 过夜连续零故障完成 **Runs 0008–0013**，离线刷新 `reports/research/reth-burn-campaign-dashboard-wave12-20261224/dashboard.json`（`dashboard_sha256 = 91adf41a…`、`merged_panel_sha256 = 1329ba4e…`）：
  - **连续覆盖**：`14` 个切片（基础 2 日 + Runs 0001–0013），**`22,165` 个零断点连续主网区块（`26,675,912–26,698,076`）**，`gaps: []`，**`799` 次 burn（`53.26%`）**、**`191` 笔完整收据**，累计消耗免费活动配额 `212 / 3,500`（`6.06%`）。
  - **Phase 1 门禁**：**`2 / 4` 通过**（`zero_gaps` PASS、`high_base_fee_traces_30` `36/30` & `23/10` PASS）。

### 3. Aleph Docker Osaka Anvil 双执行器统一 PBS Bundle 4 场景主网分叉演练

| 执行器模式 | 区块与真实状态 | `report_sha256` | 准入 Gas | 毛利 / 贿赂 / 净留存（wei） | `coinbase` 残差 | 4 场景总不变量 |
| --- | --- | --- | ---: | --- | ---: | :---: |
| **`atomic_ekubo`**（3 minipool，`0 wei` 起始） | `26,676,074`（**`real_state_only: true`**） | `f3208e04…` | **`334,179`** | `315,499,150,154,684` / `100,000,000,000,000` / **`215,499,150,154,684`** | **`0 wei`** | **`true`（4/4）** |
| **`atomic_univ4`**（0 minipool，`0 wei` 起始） | `26,688,871`（`real_state_only: false`，显式标注 `synthetic_backrun_collateral_wei = 882,619,898,815,903,522`） | `f6a954d5…` | **`215,505`**（较 `0x87fdeb79` 快 `-29,739` gas） | `11,419,898,815,903,522` / `10,971,309,276,998,870` / **`448,589,538,904,652`** | **`0 wei`** | **`true`（4/4）** |

### 4. Aleph 实时主网 Shadow 含 Gas 多场所拆单实测（区块 `26,698,188–26,698,193`）

- 报告：`reports/research/reth-burn-live-shadow-wave12-split-20261224/shadow_report.json`（`report_sha256 = 38ae6228…`，`20 / 40` 免费请求，`fault: null`，USD 0，`baseFee ≈ 0.0776 Gwei`）。
- **`split_beats_single_blocks = 6 / 6`（100%）** 且 **`split_rescued_unfillable_count = 6 / 6`（100%）**；以实测首块 `26,698,188` 为例（含每增量腿 `55,000` gas 成本）：
  - `0.10 rETH` / `1.00 rETH`：自动保持单腿 `univ4_eth_reth_c1acf514`（`110 / 108 bps`，拒绝无谓拆单浪费 Gas）
  - **`2.00 rETH`**：2 腿拆单（`1.8639` `univ4_c1acf514` + `0.1361` `ekubo_964a1828`，`105 bps`），扣 Gas 后净省 **`+9,123,289,213,506 wei`**
  - **`5.00 rETH`**：3 腿拆单（`4.1673` `univ4_c1acf514` + `0.8174` `ekubo_964a1828` + `0.0153` `univ3_500`，`98 bps`），扣 2 增量腿 Gas 后净省 **`+1,373,810,844,820,164 wei`（`+0.001374 ETH`）**
  - **`20.00 rETH`**：单池全线越出单 tick（`best_single = None`），3 腿拆单（`17.6828` `univ4_c1acf514` + `1.4997` `univ3_100` + `0.8174` `ekubo_964a1828`）在活跃 tick 内 **100% 挽救成交（`62 bps` 价差）**。

---

## 三、全量门禁与线上 CI 验证

| 门禁 | 环境 | 结果 | 摘要 |
| --- | --- | :---: | --- |
| `make rust-check` | 本机 + Aleph | 通过 | `cargo fmt`、`clippy -D warnings`、Rust **`54/54`** |
| `make check` | 本机 | 通过 | `compileall`、`ruff`、`mypy src`、`pytest` **`7,564 passed, 138 subtests passed`**、`check_dashboard`（`10` 模块）、Foundry `161 + 22 passed`、`forge lint` `0` 警告 |
| `make security-check` | 本机 | 通过 | `pip-audit`、`bandit -ll`（`190,946` LOC，0 中高危）、`scripts.check_secrets` |
| `make contract-security-check` | 本机 | 通过 | Slither `111` 合约 / `94` 检测器 `0` Low+ |
| `make profit-deployment-check` + ABI E2E | 本机 | 通过 | `verify_profit_compose` `passed: true`；`OASIS_REQUIRE_FOUNDRY_ARTIFACTS=1` `37/37` 通过 |
| GitHub Actions CI (`51409028127` / Wave 11 `c62376a`) | `ubuntu-latest` | **全绿 (4/4)** | 全部 4 个 job `success` |
| GitHub Actions CI (`51518622501` / Wave 12 `6a5ec0c`) | `ubuntu-latest` | 3/4 已绿 + Python 执行中 | `Solidity hook`、`Rust fastpath kernel`、`Profit-engine deployment confinement` 已 `success` |

---

## 四、未决阻塞与下一步安全动作

- **Phase 1 剩余两项时间积累门禁**：`target_burns_1500`（`799 / 1,500`，`53.26%`）与 `campaign_runs_completed`（`13 / 84`），Aleph 守护 `PID 17609` 持续零故障采集中。
- **下一步高 ROI 工程推进**：（1）在合约侧新增支持 **Ekubo + UniV4 同笔原子多腿拆单（nested flash-accounting `Ekubo.lock() -> UniV4.unlock() -> burn -> settle both`）** 的 `OasisSplitAtomicRethBurnExecutor` 原型并在主网分叉实测 `5 rETH` / `20 rETH` 真实多腿 Gas 成本，将离线拆单路由器的 `+0.001374 ETH` 理论净节省落到实链分叉字节码验证；（2）将多 tick 位图实读（UniV3 `tickBitmap` / UniV4 `StateView.getTickInfo` / Ekubo `sload` 相邻 tick）接入只读采集与常驻 Rust 热循环。仍保持 `execution_eligible: false`、`release_permitted: false`。
