# 以太坊 L1 MEV Rust 内核、PBS Bundle 演练、经验贿赂接线与基础设施就绪核验（2026-12-23）

本记录核验结合 `@mev15_eth`《以太坊MEV基础设施新人选型指南》（2026-10-02）推进的 Wave 9 全部工程交付与 Aleph 实机/主网验证：（1）`crates/oasis-core` 强类型零浮点 Rust rETH Burn 机制/胜率/贿赂 EV 内核与 0-wei 差分一致性；（2）实测 `burn_bribe_model` 与直接 `ETH/rETH` UniV4 池（`0xc1acf514…`、`0xe8cd99d0…`）接入 EV 与实时影子；（3）PBS 多构块者 `eth_callBundle`/`mev_simBundle` 信封校验器与 Aleph Docker Cancun Anvil 主网分叉三场景演练；（4）`Reth minimal 2.5+ + Lighthouse` L1 基础设施就绪审计器在 Aleph 的实测结果及四阶段路线蓝图。全程零私钥、零签名、零主网广播、USD 0，所有产物标记 `execution_eligible: false`、`release_permitted: false`。

## 1. 提交与交付物

| 提交 | 内容 |
| --- | --- |
| `abb987d` | `burn_win_model.py`、`apply_reth_burn_win_model.py`、`reth_shadow_monitor.py`、`run_reth_burn_live_shadow.py` 及单测：向后兼容接入 `BurnBribeModel`（`--bribe-traces`/`--bribe-quantile`）、gas 覆写（`--inventory-gas-override 201968` / `--atomic-gas-override 227000`）及实证验证的直接 `ETH/rETH` UniV4 池（`0xc1acf514…`、`0xe8cd99d0…`）。 |
| `03f6cbc` | `scripts/check_l1_mev_infra_readiness.py`、`tests/unit/test_check_l1_mev_infra_readiness.py`（26 测）与策略蓝图 `docs/strategies/ETH_L1_MEV_INFRA_AND_NEXT_STEPS_20261223.md`：纯整数 6 门禁 `Reth minimal 2.5+ + Lighthouse` 就绪审计器与四阶段 Go/No-Go 演进方案。 |
| `712d34c` + `cd5bbca` | `src/oasis_agent/fastpath/pbs_bundle.py`、`scripts/run_pbs_bundle_fork_drill.py`、`tests/unit/test_pbs_bundle.py`：strict integer PBS Bundle 校验器（`maxPriorityFeePerGas == 0`、`1.25×` baseFee 防 10× 错价爆仓守卫、`revertingTxHashes == []` 零回滚守卫、脱敏 `eth_callBundle`/`mev_simBundle` 模拟载荷）与三场景主网分叉演练脚本（含 Docker-only 主机参数先验修复）。 |
| `ffb8456` | `crates/oasis-core/src/reth_burn.rs`、`lib.rs`、`ffi.rs`、`src/oasis_agent/fastpath/bridge.py`、`tests/unit/test_rust_reth_burn_parity.py`：编译期强类型零浮点 Checked `u128`/`i128` Rust 内核（`oasis_evaluate_reth_burn_json`），跨 9,960 网格点与 Python 逐 wei 零差异。 |

## 2. Aleph 实机与主网实测结果（Linux x86_64，USD 0）

### 2.1 编译态 Rust rETH Burn 内核与 0-wei 差分一致性
- Aleph `make rust-check`（`cargo fmt --check`、`clippy -D warnings`、`cargo test`）：**`48/48 passed`**（9.52 s），`cargo build --release` 产出 `liboasis_core.so`。
- Aleph Wave 9 专项 `pytest`（含 4,200 机制网格 + 5,760 EV 网格 = **9,960 点 0-wei 差分一致性**）：**`73 passed, 1 skipped`**（跳过仅因 Aleph 使用 Docker Foundry 而非本地 `anvil` 二进制）。
- Aleph i7-13700 端到端 C-ABI ctypes 延迟实测（2,000 次调用，release 构建）：**`p50 = 20.55 µs`、`p95 = 23.43 µs`、`p99 = 36.04 µs`**（本机 Apple Silicon 实测 `p50 = 25.96 µs`、`p99 = 31.62 µs`），消除解释型语言动态类型强转风险。

### 2.2 Aleph L1 MEV 基础设施就绪审计（`--probe-network`）
- 产物：`reports/research/l1-mev-infra-readiness-aleph-20261223/readiness.json`（`report_sha256 = 6ff050f8267cd5e676af5a8b173af08ec2148e68a57bdc0c1224e6f3d857f26c`）。
- 结论：**`overall_status = UPGRADE_REQUIRED`**（`passed_gates = 2/6`：`cpu_cores` 12P/24L 通过、`storage_free_gib` 730 GiB 通过 300 GiB 最小线但低于 1 TiB 生产建议线）：
  - `memory_mib`：`24,030 MiB`（`23 GiB`），低于 `32,768 MiB` 门槛 `8,738 MiB` → `UPGRADE_REQUIRED`；
  - `native_linux_kernel`：`6.18.58.1-microsoft-standard-WSL2` → `WARN_WSL2_RESEARCH_ONLY`；
  - `toolchain`：已装 `rustc`/`cargo`/`docker`，缺裸机 `forge`/`reth >= 2.5`/`lighthouse`；
  - `builder_rtt`（只读单次 TCP+TLS 实测）：`rpc.titanbuilder.xyz` TCP **`74.0 ms`** / TLS `68.6 ms`（`REGIONAL_L1_VIABLE`），`rpc.beaverbuild.org` TCP **`252.0 ms`**，`relay.flashbots.net` TCP **`257.0 ms`**，`eth.drpc.org` TCP **`195.5 ms`** / TLS **`1,032.7 ms`**，`ethereum-rpc.publicnode.com` TCP `190.7 ms`。结论客观确认：Aleph 保持为研究/影子/分叉主机，生产 L1 节点应迁往 EU/US-East `>= 64 GiB` RAM / `>= 1 TiB` NVMe 裸金属独服。

### 2.3 Aleph Docker Cancun Anvil 主网分叉 PBS Bundle 三场景演练（区块 `26,676,034`）
- 产物：`reports/research/pbs-bundle-fork-drill-26676034-20261223/drill.json`（`report_sha256 = 6968244b42c2bf11af77412df29a980774b81387bc0c2c8a03406354a91f2e3f`），`all_invariants_passed: true`、`raw_signed_tx_redacted: true`（报告零原始已签交易字节）。
  1. **场景 1（Admitted PBS Bundle，`executeInventoryBurnExact` + EIP-2930 AL + `maxPriorityFeePerGas == 0`）**：`status = 1`、**`gas_used = 201,968`**、`block.coinbase` 实收精确 **`91,675,000,000,000 wei`**（**`coinbase_residual_wei = 0`**）、`net_profit_wei = 7,001,106,845,415,090 wei`，生成脱敏 `eth_callBundle` 与 `mev_simBundle` 摘要，准入通过。
  2. **场景 2（负控 A：复现 `@mev15_eth` 10× 错价事故）**：`max_fee_per_gas = 10 × next_base_fee` 在模拟前即被策略门禁硬拦截（`negative_control_a_blocked: true`，`fee_cap_exceeds_multiplier`），未触碰链上状态。
  3. **场景 3（负控 B：不可达 `minEthOut` 零回滚门禁）**：分叉模拟 `status = 0`、`gas_used = 199,376`、`coinbase_diff_wei = 0`、合约 ETH/rETH 余额零变动，被 `reconcile_bundle_simulation` 拒绝（`admitted: false`，`tx_reverted`）。

### 2.4 实测贿赂 EV 网格与升级版实时主网影子（直接 `ETH/rETH` UniV4 池）
- **实测贿赂 + `201,968`/`227,000` gas 决策网格**：[win_model_empirical_136bps_exact202k.json](../../reports/research/reth-burn-panel-2d-drpc-20261223/win_model_empirical_136bps_exact202k.json)（`ea3e934c…`）与 [win_model_empirical_83bps_exact202k.json](../../reports/research/reth-burn-panel-2d-drpc-20261223/win_model_empirical_83bps_exact202k.json)（`8f711f0b…`）验证：在 `0.05 rETH / 0.20–0.30 Gwei` 下轻库存期望净值跃升至 `+116.96T / +111.49T wei`（`136 bps`）与 `+32.48T / +27.01T wei`（`83 bps`），但 `InventoryRiskPolicy` 默认 `max_basis_stress_bps = 50`（0.50% 脱锚风控硬线）在当前 `> 50 bps` 折价下自动触发 `inventory_basis_stress` 阻止盲目建仓，体现严格的风控优先纪律。
- **Aleph 升级版 6 块实时主网影子**：`reports/research/reth-burn-live-shadow-wave9-20261223/shadow_report.json`（`report_sha256 = d48348a4e524d6f5877b422db1bfe4328fef5e930f94008be2fc3c2408d2e033`），连续跟踪实时区块 `26,692,121–26,692,126`（`6/6` 块、`21/40` 免费请求、`fault: null`），**实证直接 `ETH/rETH` UniV4 池 `0xc1acf514…`（`128 bps`）首次实时胜出 `univ3_500`（`119 bps`）**。
- **Aleph 7 天只读前向采集守护进程**：`PID 1833893` 持续健康运行（累计运行 `01:26:31`，状态 `S` 等待下一 2 小时周期，已完成 Run 0003、`15,776` 连续区块）。

## 3. 全仓门禁结果
- **本机**：`make rust-check`（`48/48`）、`cargo build --release`、`cd contracts && forge build`、`make check`（`compileall`、`ruff`、`mypy`、`pytest` **`7,498 passed, 138 subtests passed`**、前端校验、Foundry **`147 + 22 passed`**）、`make security-check`（`pip_audit`、`bandit` `182,328` 行 0 Medium/High、`scripts.check_secrets`）、`git diff --check` 全退出 0。
- **Aleph**：`make rust-check`（`48/48`）、Wave 9 专项 `pytest`（`73 passed, 1 skipped`）全退出 0。
