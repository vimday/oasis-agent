# Wave 16 核验记录：UniV4 `ProtocolFeeLibrary` `0 wei` 主网字节码对齐、第 5 执行器 `atomic_tri_split` PBS 四场景演练与 Rust 位图/批量梯队内核（2026-12-25）

- **日期**：2026-12-25
- **关联代码提交**：`774c3f3`、`99e96a9`、`8064fc1`
- **权限与安全边界**：全程离线 / 本地与 Aleph Docker Osaka Anvil 主网分叉 / 免费只读公共 RPC（USD 0，零付费额度消耗），无任何真实私钥读取、签名或主网广播；所有分叉演练仅使用运行期 `Account.create()` 临时测试密钥，原始已签名交易字节严格脱敏不落盘，非纯真实状态的 `20.0 rETH` 分叉显式标注 `real_state_only: false` 与 `synthetic_backrun_collateral_wei`，全部输出保持 `shadow_only: true`、`execution_eligible: false`、`release_permitted: false`。

---

## 一、核心链上实证发现与变更清单

1. **Uniswap v4 主网 `protocolFee` 10 bps 误差溯源与 Python/Rust 双端 `0 wei` 对齐（`99e96a9` + `8064fc1`）**
   - 依据 Wave 15 真实主网区块 `26,701,700` 对账，发现 Uniswap v4 治理已在主网 `ETH/rETH` 池开启协议费：`univ4_eth_reth_c1acf514` `slot0.protocolFee = 4,097,000 = (1,000 << 12) | 1,000`（`zeroForOne = 1,000` pips = `10 bps`）、`univ4_eth_reth_e8cd99d0` `protocolFee = 512,125 = (125 << 12) | 125`（`1.25 bps`）。
   - 按固定源码 `@uniswap/v4-core/src/libraries/ProtocolFeeLibrary.sol` 规范实现纯整数 `calculate_univ4_swap_fee`：`proto_dir + lp_fee - (proto_dir * lp_fee) // 1_000_000`（严格校验 `proto_dir <= 1_000`），将 `c1acf514` `20,500 -> 21,480` pips、`e8cd99d0` `500 -> 625` pips 同步落地于 Python（[cl_depth_quote.py](../../src/oasis_agent/fastpath/cl_depth_quote.py)、[cl_multitick_router.py](../../src/oasis_agent/fastpath/cl_multitick_router.py)、[reth_shadow_monitor.py](../../src/oasis_agent/fastpath/reth_shadow_monitor.py)、[run_reth_burn_live_shadow.py](../../scripts/run_reth_burn_live_shadow.py)、[probe_reth_cl_tick_bitmaps.py](../../scripts/probe_reth_cl_tick_bitmaps.py)）与 Rust（[cl_depth.rs](../../crates/oasis-core/src/cl_depth.rs)、[cl_multitick.rs](../../crates/oasis-core/src/cl_multitick.rs)），且 `protocol_fee` 省略或为 `0` 时 100% 向后兼容。
   - 区块 `26,701,700` `c1acf514` 实测：`5,084,749,900,694,520,684` rETH 精确换入预测 **`5,967,336,322,398,841,549 wei`** vs 真实主网 EVM `PoolManager` **`5,967,336,322,398,841,549 wei`（`0 wei` 误差！）**——至此 **UniV3（`0 wei`）、UniV4（`0 wei`）、Ekubo（`2 wei`）三协议全量主网 EVM 字节码对齐**，且零额外 RPC 请求。
2. **统一 PBS Bundle 四场景演练新增第 5 执行器模式 `atomic_tri_split`（`774c3f3`）**
   - [pbs_bundle.py](../../src/oasis_agent/fastpath/pbs_bundle.py)、[run_pbs_bundle_fork_drill.py](../../scripts/run_pbs_bundle_fork_drill.py)、[test_pbs_bundle.py](../../tests/unit/test_pbs_bundle.py)
   - 新增 `TRI_SPLIT_EXECUTOR_MODE = "atomic_tri_split"`，fail-closed 强校验 `tokens_burned_event_count == 1`、`single_burn_verified`、`ekubo/univ4/univ3` 三池 `Swap` 事件、`tri_venue_swap_events_verified`、`0 wei` 起始库存与 `0 wei` 原子/`coinbase` 残差，并对非三腿模式拒绝三腿专属字段（`27/27` 单测含离线 Osaka Anvil E2E 全通）。
3. **编译版 Rust 硬件位扫描 `cl_bitmap.rs` 与单次 FFI 批量梯队内核（`8064fc1`）**
   - [cl_bitmap.rs](../../crates/oasis-core/src/cl_bitmap.rs)、[cl_multitick.rs](../../crates/oasis-core/src/cl_multitick.rs)、[lib.rs](../../crates/oasis-core/src/lib.rs)、[ffi.rs](../../crates/oasis-core/src/ffi.rs)、[bridge.py](../../src/oasis_agent/fastpath/bridge.py)、[test_rust_cl_bitmap_and_ladder_parity.py](../../tests/unit/test_rust_cl_bitmap_and_ladder_parity.py)
   - 新增全检 `U256` 硬件 `leading_zeros`/`trailing_zeros` 多字位图扫描器 `oasis_scan_tick_bitmaps_json`（含精确有符号向下取整与流动性悬崖检测）及单次 FFI 批量求解多档拆单梯队 `oasis_optimize_cl_split_ladder_json`（一次解析池与 tick 并在多档间共享每池步进缓存），Rust 测试扩至 **`66/66`**。

---

## 二、Aleph 实机与以太坊主网/分叉实测结果

### 1. Aleph Intel i7-13700 Rust `66/66` + `protocol_fee` 0-wei 核验与批量梯队基准

- Aleph `make rust-check` **`66/66`**（`9.63s`），`cargo build --release --locked`（`19.69s`），Aleph Wave 16 `pytest`（针对原生 `liboasis_core.so`）**`167 passed, 5 skipped`**。
- 区块 `26,701,700` 24-tick 全量 7 档（含真实 `protocol_fee = 4,097,000` / `512,125`）：**`parity_mismatches = 0`**（0-wei / 0-bps 逐位一致）；修正 10 bps 协议费后，`0.1 rETH` 真实价差由虚高 `65 bps` 回归 `57 bps`，全档（`0.1–50 rETH`）均精确反映三池真实相对成本。
- 实测延迟（40 轮 Rust vs 10 轮 Python）：
  - **5 档批量单次 FFI**：`p50 = 38.04 ms` vs Python `573.34 ms` -> **`15.07×` 加速**（对照 5 次独立 FFI `35.47 ms`，诚实结论：跨 C-ABI 序列化已非瓶颈，瓶颈在于 `U512` 三分搜索核心本身）；
  - **7 档批量单次 FFI**：`p50 = 56.31 ms` vs Python `835.76 ms` -> **`14.84×` 加速**。

### 2. Aleph Docker Osaka Anvil `atomic_tri_split`（`20.0 rETH`）四场景 PBS Bundle 演练（区块 `26,701,700`）

- 报告：`reports/research/pbs-bundle-drill-atomic-tri-split-wave16-20261225/drill.json`（`report_sha256 = de9924d2…`、`https://ethereum-rpc.publicnode.com`、`hardfork = osaka`、`real_state_only: false`、`synthetic_backrun_collateral_wei = 24,000,000,000,000,000,000`）：
  - **全部 12/12 核心不变量通过（`all_invariants_passed: true`）**：准入场景 `gas_used = 406,678`（`tx_gas_fee = 49,325,714,752,758 wei`）、`reth_burned_wei = 20,000,000,000,000,000,002`、唯一 1 次 `TokensBurned`、Ekubo+UniV4+UniV3 三池 `Swap`、`univ4_swap_fee = 21,480`、毛利 `91,568,514,192,844,544 wei`、直付 `coinbase` 贿赂 `0.01 ETH`（`coinbase_residual_wei = 0`）、合约净留存 `81,568,514,192,844,544 wei`、脱敏 `eth_callBundle` / `mev_simBundle` 载荷零原始签名泄露；Neg A（10× 错价爆仓）、Neg B（零回滚 `status = 0` / `0 wei` coinbase）、Neg C（超额贿赂 `50,000,000,000,000,001`）全部按规拦截。

### 3. Aleph 4-RPC 实时主网 `tickBitmap` 探针（含 `0 wei` `ProtocolFee` 修复，区块 `26,702,121`）

- 报告：`reports/research/reth-cl-tick-bitmap-probe-wave16-protofee-20261225/probe.json`（`report_sha256 = 0d38b997…`、`4 / 10` 免费请求、`fault: null`、Rust 7 档 **`parity_ok: true`、`max_abs_diff_wei = "0"`、`60.30 ms` vs `844.27 ms` -> `14.00×` 加速**）：
  - 实时确认 `univ4_eth_reth_c1acf514` `lp_fee_pips = 20,500` / `protocol_fee = 4,097,000` -> **`swap_fee_pips = 21,480`**，`e8cd99d0` `500` / `512,125` -> **`swap_fee_pips = 625`**；
  - `univ3_100` 单 tick 容量 `0.000999 rETH` -> 位图多 tick **`224.966 rETH`（`225,222×`！）**，`c1acf514` 悬崖 `-1435`、`e8cd99d0` 悬崖 `-3570`；
  - **`10.0 rETH`** 单 tick 仅 `26 bps` -> 位图多 tick 升至 **`40 bps`（位图直接净省 `+14 bps` / `+0.01600 ETH`！）**；**`20.0 rETH`**（`38 bps`，拆单省 `+0.004666 ETH`）与 **`50.0 rETH`**（`36 bps`，拆单省 `+0.005505 ETH`）全部 **100% 挽救成交**。

---

## 三、全量门禁与线上 CI 状态

| 门禁 | 环境 | 结果 | 摘要 |
| --- | --- | :---: | --- |
| `make rust-check` | 本机 macOS & Aleph Linux | **EXIT 0** | **`66/66`** Rust 测试全过、`cargo fmt` / `clippy -D warnings` 0 警告 |
| `make check`（含 `make contract-check`） | 本机 macOS | **EXIT 0** | `pytest` **`7,707 passed, 138 subtests passed`**、Foundry **`195/195`**、`forge fmt --check` / `forge lint` / `ruff` / `mypy` / `check_dashboard` 全过 |
| `make security-check` + `make contract-security-check` + `make profit-deployment-check` | 本机 macOS | **EXIT 0** | Bandit / Secrets / pip-audit / Slither `--fail-low`（114 合约 0 Low+）/ compose policy 全部通过 |
| Wave 16 实库 & 实合约 E2E | 本机 & Aleph Linux | **EXIT 0** | 本机 **`172/172`（0 跳过）**；Aleph 原生 `liboasis_core.so` `167 passed, 5 skipped` |
| GitHub Actions CI (`51641242388`, Wave 15 `e365e94`) | GitHub Actions | **4/4 GREEN** | 全 4 个工作流 job 绿色通过 |
| GitHub Actions CI (`51646436385`, Wave 16 `8064fc1`) | GitHub Actions | **运行中** | 已触发在线全量 CI 核验 |
| Aleph 7 天只读守护 `PID 17609` | Aleph Linux | **HEALTHY** | 连续无故障运行 `1-01:33:46`（Run 0019、`25,744` 块、`1,144` burn / `76.26%`） |
