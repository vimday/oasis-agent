# Wave 17 核验记录：Rust `1.33–1.82 ms`（`318×–423×`）多 tick 拆单引擎、Phase 1 Gate 1 通关（`3/4`）与 `1,581` 笔主网 Burn `ProtocolFee` 归因回测（2026-12-26）

- **日期**：2026-12-26
- **关联代码提交**：`6f2611d`、`8ee31ff`、`ca7fa02`
- **权限与安全边界**：全程离线 / 本地与 Aleph 实机编译 / 免费只读公共 RPC（USD 0，零付费额度消耗），无任何真实私钥读取、签名或主网广播；离线历史回测显式标注 `frozen_orderbook_counterfactual: true`，全部输出保持 `shadow_only: true`、`execution_eligible: false`、`release_permitted: false`。

---

## 一、变更清单

1. **Rust `TickPrefixTable` + Möller-Granlund 倒数除法 + AM-GM 零松弛对偶剪枝（`ca7fa02`）**
   - [cl_multitick.rs](../../crates/oasis-core/src/cl_multitick.rs)、[test_rust_cl_multitick_parity.py](../../tests/unit/test_rust_cl_multitick_parity.py)
   - 按池一次预计算 `TickPrefixTable` / `TickSegmentPrefix`（O(1) 容量拒单、单段直通、O(log T) `partition_point` 二分跳转、O(1) `exact_cap` 边界缓存），彻底消除嵌套三分搜索中的重复跨 tick 步进与 `HashMap` 抖动；
   - 全检 base-2^64 Knuth D + Möller-Granlund `reciprocal_2by1`/`div2by1`/`reciprocal_3by2`/`div3by2`、预计算 `PrecompLiqDiv`/`PrecompFeeDiv` 与寄存器级特化除法，配合零堆分配内循环；
   - 落地数学可证零松弛的纯整数 **AM-GM 拉格朗日对偶下界剪枝（`dual_deficit_exact`）**，保留原步进器作为 `#[cfg(test)]` 参照并新增 3 套 Rust 差分/数学证明测试，Rust 测试扩至 **`69/69`**，与 Python 保持无条件 **`0 wei` / `0 bps` 逐位一致**。
2. **实时主网 Shadow 接入单次 FFI 批量梯队与 Rust 硬件位扫描双算（`6f2611d`）**
   - [reth_shadow_monitor.py](../../src/oasis_agent/fastpath/reth_shadow_monitor.py)、[run_reth_burn_live_shadow.py](../../scripts/run_reth_burn_live_shadow.py)、[test_reth_shadow_monitor.py](../../tests/unit/test_reth_shadow_monitor.py)
   - 将实时主网 Shadow 的 `parity`/`primary` 拆单路径升级为单次 C-ABI `bridge.optimize_cl_split_ladder(...)`（兼容旧库回退），并在 `--bitmap-refresh-blocks > 0` 且启用 `--use-rust-kernel` 时对每次 Pass-2 位图刷新同步执行 Rust `bridge.scan_tick_bitmaps(...)` 0-tick 双算校验，纯整数记录 `rust_split_batched_calls`、`rust_bitmap_scans`、`rust_bitmap_parity_mismatches` 与微秒延迟（`44/44` 单测通过）。
3. **全量历史 Burn 回测与 4-RPC 位图探针接入 `ProtocolFee` 归因、实测三腿 Gas 与批量 Rust FFI（`8ee31ff`）**
   - [reth_split_backtest.py](../../src/oasis_agent/fastpath/reth_split_backtest.py)、[run_reth_burn_split_backtest.py](../../scripts/run_reth_burn_split_backtest.py)、[test_reth_split_backtest.py](../../tests/unit/test_reth_split_backtest.py)、[probe_reth_cl_tick_bitmaps.py](../../scripts/probe_reth_cl_tick_bitmaps.py)、[test_cl_tick_bitmap.py](../../tests/unit/test_cl_tick_bitmap.py)
   - 新增 `--compare-legacy-lp-fee` 精确量化 UniV4 10 bps 协议费对路由/腿数/机制与虚高利润的影响、新增 `--tri-split-3leg-gas 406678`（Wave 15/16 Osaka 实测三腿 EVM Gas）、按同 `baseFee` 分批（≤32 档）调用 `optimize_cl_split_ladder`；4-RPC 位图探针同步升级为单次 FFI 批量梯队与 Rust 位图扫描 0-tick 校验（`99/99` 单测通过）。

---

## 二、Aleph 实机与以太坊主网实测结果

### 1. 里程碑：Phase 1 Gate 1（`target_burns_1500`）正式 `PASS` -> **`3 / 4` 门禁通关**

- 守护进程 `PID 17609` 连续零故障运行近 48 小时（`1-23:57:00`）完成至 **Run 0030**；零 RPC 离线刷新 `reports/research/reth-burn-campaign-dashboard-wave17-20261226/dashboard.json`（`dashboard_sha256 = f1b15f75…`、`merged_panel_sha256 = 07a1ffbb…`）：
  - **连续覆盖**：`31` 个切片（基础 2 日 + Runs 0001–0030），**`32,282` 个零断点连续主网区块（`26,675,912–26,708,193`）**，`gaps: []`，**`1,581` 次 burn（`105.4%`）**、**`349` 笔完整收据**、`85` 个独立地址，累计仅耗免费配额 `506 / 3,500`（`14.46%`）。
  - **Phase 1 四大验收门禁（`3 / 4 PASS`）**：
    - `zero_gaps`：**`PASS`**（`0` 缺口）
    - `high_base_fee_traces_30`：**`PASS`**（`36/30` 总量、`23/10` 轻库存）
    - **`target_burns_1500`**：**`PASS`（`1,581 / 1,500`）**
    - `campaign_runs_completed`：`IN_PROGRESS`（`30 / 84`）

### 2. Aleph Intel i7-13700 亚 2 ms Rust 延迟记录（`317.5×–422.7×` 加速、`0 wei` 一致）

- Aleph `make rust-check` **`69/69`**（`9.50s`）、原生 release `liboasis_core.so` 编译通过（`24.56s`）、Wave 17 `pytest` `160/160` 全通。
- 区块 `26,701,700` 24-tick 含 `protocol_fee` 100 轮基准（**`parity_mismatches = 0`**）：
  - **5 档全梯队**：**`p50 = 1.823 ms`（`min = 1.760 ms`、`p95 = 2.033 ms`）**，较 Wave 16 Rust（`38.04 ms`）再快 **`20.9×`**，较 Python（`578.66 ms`）快 **`317.5×`**；
  - **7 档全梯队**：**`p50 = 2.389 ms`（`min = 2.320 ms`、`p95 = 2.567 ms`）**，较 Wave 16 Rust（`56.31 ms`）再快 **`23.6×`**，较 Python（`833.12 ms`）快 **`348.8×`**。

### 3. Aleph 零 RPC `1,581` 笔全量主网 Burn 回测与 `ProtocolFee` 精准归因

- 报告：`reports/research/reth-burn-split-backtest-wave17-20261226/backtest.json`（`report_sha256 = a7099932…`、`frozen_orderbook_counterfactual: true`、`rpc_cost_usd = "0"`），基于 31 切片 `1,581` 笔真实主网 burn（总量 **`4,185.71 rETH`**）+ Wave 16 `ProtocolFee` 探针 + 实测 Osaka 三腿 Gas `406,678` + 68 笔 6 档贿赂曲线：
  - **Rust 批量引擎**：`3,158` 路评估总耗时仅 **`0.498 秒`（均 `157 µs/路` vs Python `59,848 µs/路` -> `381×` 加速）**，`42/42` 分层核验 **`0` 偏差**；
  - **多 tick 挽救**：可成交数由 `1,437/1,581` 升至 **`1,581/1,581`（100%）**，**挽救 `144` 笔主网超大单（`3,865.24 rETH`，占全量成交量 `92.34%`，最大单笔 `142.569 rETH`）**，`203` 笔拆单胜出（`19` 双腿 + `184` 三腿）相对单池净省 **`+0.8670 ETH`**，单 tick 区间位图额外省下 **`+0.2688 ETH`**；
  - **UniV4 `ProtocolFee`（10 bps）全样本量化冲击**：忽略协议费会低估 **`1,579 / 1,581`（`99.87%`）** 笔交易成本累计 **`0.8413 ETH`**（单笔最高 `0.00711 ETH`），导致 **`659` 笔（`41.7%`）路由配比出错**、**`31` 笔越过盈利门禁**，修正后直接剥离 **`0.00719 ETH`（`−29.3%`）虚高幻觉利润**。

### 4. Aleph 实时主网 4-RPC 位图探针 & 6 块快路径 Shadow 实测（区块 `26,708,760–26,708,765`）

- **4-RPC 实时主网位图探针**（`reports/research/reth-cl-tick-bitmap-probe-wave17-20261226/probe.json`，`b6af830b…`，区块 `26,708,760`，`4/10` 请求）：`rust_ladder_mode = "batched_single_ffi"`，7 档全梯队仅耗时 **`1.875 ms`** vs Python `792.49 ms`（**`422.73×` 实盘加速**，`0 wei` 偏差）；Rust 硬件位扫描耗时 **`79.2 µs`**（`rust_bitmap_parity_ok = true`、`0` 偏差）。
- **6 块实时主网 Shadow**（`reports/research/reth-burn-live-shadow-wave17-fast-rust-20261226/shadow_report.json`，`c87df863…`，区块 `26,708,760–26,708,765`，`24/40` 请求，`fault: null`，捕获 1 笔实盘 burn）：`rust_split_batched_calls = 6`、`rust_split_evaluated_count = 30`、`0` 偏差，Rust 均 **`1.331 ms`（最大 `1.404 ms`）** vs Python `470.40 ms`（**`353.40×` 实盘加速！**）；`rust_bitmap_scans = 2`（均 **`114 µs`**，`0` 偏差）、`4/6` 零增量 RPC 缓存命中、`6/6` 拆单胜出（最高净省 `+0.006085 ETH`）。

---

## 三、全量门禁与线上 CI 状态

| 门禁 | 环境 | 结果 | 摘要 |
| --- | --- | :---: | --- |
| `make rust-check` | 本机 macOS & Aleph Linux | **EXIT 0** | **`69/69`** Rust 测试全过、`cargo fmt` / `clippy -D warnings` 0 警告 |
| `make check`（含 `make contract-check`） | 本机 macOS | **EXIT 0** | `pytest` **`7,721 passed, 138 subtests passed`**、Foundry **`195/195`**、`forge fmt --check` / `forge lint` / `ruff` / `mypy` / `check_dashboard` 全过 |
| `make security-check` + `make contract-security-check` + `make profit-deployment-check` | 本机 macOS | **EXIT 0** | Bandit / Secrets / pip-audit / Slither `--fail-low`（114 合约 0 Low+）/ compose policy 全部通过 |
| Wave 17 实库 E2E | 本机 & Aleph Linux | **EXIT 0** | 本机 & Aleph 均 **`160/160`（0 跳过）** |
| GitHub Actions CI (`51647271836`, Wave 16 `b8eee51`) | GitHub Actions | **4/4 GREEN** | 全 4 个工作流 job 绿色通过 |
| GitHub Actions CI (`51819207480`, Wave 17 `ca7fa02`) | GitHub Actions | **运行中** | 已触发在线全量 CI 核验 |
