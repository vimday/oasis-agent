# MEV P0–P6 架构升级与离线/Anvil 核验记录

日期：2026-12-23。执行范围：基于业界深度调研完成 P0–P6 全栈工程升级、Rust/Python 零误差差分核验、Base `w3000` 留存数据复算与本地 Cancun Anvil 端到端演练。**零主网 RPC 请求（USD 0），未读取或使用 `.env` 主网私钥，无任何签名或广播，`execution_eligible = false`、`release_permitted = false`。**

架构与调研说明见 [MEV_FAST_SLOW_MEGAPACK_RESEARCH_20261223.md](../strategies/MEV_FAST_SLOW_MEGAPACK_RESEARCH_20261223.md)。

## 1. 交付提交与文件清单

| Commit | 内容 |
| :--- | :--- |
| `32da427` | P0 `numeraire.py`、P1 `lifecycle_model.py`、P2 `conflict_graph.py` 及 3 份单元测试 |
| `15e7988` | P3 `dual_path_engine.py`、P4/P6 `combo_optimizer.py`、P5 `candidate_arbiter.py` 及 3 份单元测试 |
| `2641eb9` | Rust `crates/oasis-core/src/{graph_arb,ffi}.rs`：池状态变更、有状态批次模拟与组合优化（ABI 保持 `1`，新增能力 `stateful_batch_simulation` / `combo_route_optimization`） |
| `0e4c785` | EIP-1153 `OasisBatchCycleExecutor.sol`、`OasisBatchCycleExecutor.t.sol`、`batch_bundle.py`、`test_batch_bundle.py` |
| `1522047` | 端到端集成/差分测试 `tests/unit/test_mev_p0_p6_integration.py` 与离线/Anvil 基准脚本 `scripts/run_mev_p0_p6_benchmark.py` |
| `b03df55` | 修正 `combo_optimizer.py` 中 `below_min_net` 未执行路线总收益口径，使其与 Rust `graph_arb.rs` 逐 wei 零差异 |
| `53db5dc` | 移除 8 个新增 Python 文件中的 `from __future__ import annotations`，满足 Python 3.15 门禁 |
| `edfd3d1` | 拆分 `OasisBatchCycleExecutor._validateBatch` → `_validateCycle`，清除唯一一条 Slither INFO 圈复杂度提示并补全 6 跳 / 16 总跳边界测试 |
| `52a4ff7` | 新增 `ResidentPoolGraph.simulate_batch` / `optimize_combo` 驻留零拷贝 FFI 与纯整数 Base PGA EV 出价器 `pga_bidder.py` |
| `58afc34` | 新增统一流水线 `MevShadowPipeline`（`mev_pipeline.py`）并导出 `oasis_agent.fastpath` / `oasis_agent.execution` 公共接口 |

既有未提交文件 `docs/strategies/LONG_TERM_PROFIT_ROADMAP.md` 与 `docs/strategies/AI_RESEARCH_DESK_EVOLUTION_20261127.md` 均原样保留未改动。

## 2. Base `w3000` 留存数据复算结果

输入原件 SHA-256：
- `reports/research/base-log-probe-w3000-20261129/summary.json`: `304069a697bc8bee3db681983a55feb32f0b1237d6a66efcb10f71e3cdd7bfac`
- `reports/research/base-child-fills-w3000-20261129/summary.json`: `684864a2b850da03c62f6d946eff1475dbc5788a8c9bf4c836e3e49b67e5a412`

- **P0 跨币种统一整数计价**：36 个正收益高度中 8 个为多锚高度；发现 **3 次赢家倒挂**与 **252 次两两倒挂**：
  - `63623165`：原 WETH 赢家 `625,895` micro-USD < 实际 USDC 最优 `625,944` micro-USD（45 次两两倒挂）
  - `63623336`：原 WETH 赢家 `235,337` micro-USD < 实际 USDC 最优 `235,374` micro-USD（45 次两两倒挂）
  - `63623337`：原 WETH 赢家 `159,878` micro-USD < 实际 USDC 最优 `159,902` micro-USD（135 次两两倒挂，使用块 `63623336` 报价）
- **P1 机会生命周期与竞争费用**：2,998 确认块、22 组配对 `H/C` 探测（2 跳 `0/18 = 0 ppm`，3 跳 `1/4 = 250,000 ppm`）；中位扫描至子头余量 `128 ms`；干净套利赢家（n=9）优先费占毛利最小/中位/最大 = `434,553` / `626,456` / `847,846 ppm`；73 个活跃池分级为 `2 MEDIUM_FREQ_PAIR`（`FAST_PATH_ONLY`）与 `71 LOW_FREQ_LONGTAIL`（`BOUNDED_COMBO`）。
- **P2 共享池冲突图**：205 条原始正候选 → 142 种不同池组合 → **37 个连通分量 / 37 个独立 MWIS 机会**；35/36 个正收益高度为单一连通分量并共用至少 1 个池：
  - `63622325`：75 条、2,775 条冲突边、1 个通用共用池 `0x4e392fbfe4d0557c82d2f97f02ec39daa31516dd`（贪心兜底 `exact=false`，`6,982` micro-USD）
  - `63623165`：18 条（9 组合）、153 条冲突边、2 个通用共用池（精确 MWIS `625,944` micro-USD）
  - `63623336`：18 条（9 组合）、153 条冲突边、2 个通用共用池（精确 MWIS `235,374` micro-USD）

## 3. Rust/Python 差分一致性与延迟基准

50 轮、6 条路线、5 个 V2+AerodromeStable 池、`max_bundle_size=3`（启用条件负单路挽救）：
- **零差异核验**：`zero_wei_batch_diff = true`、`ordered_total_net_diff_wei = "0"`、`independent_total_net_diff_wei = "0"`、`combo_exact_parity = true`。
- **最优组合**：选中 `["r5_mixed_stable", "r1_fwd_12", "r6_rev_31"]`，相对最佳单路 `r1_fwd_12`（`2,748,468,635,448,718,300` wei）增量净收益 **`+553,275,343,608,432,562` wei**。
- **耗时（µs）**：
  - Rust 内核：`min 599` / `p50 611` / `p95 675` / `p99 688` / `max 688`
  - Rust FFI 端到端：`min 757` / `p50 792` / `p95 910` / `p99 957` / `max 957`
  - Python 参考实现：`min 5,888` / `p50 5,940` / `p95 6,246` / `p99 6,303` / `max 6,303`（Rust FFI 提速约 **7.5×**，内核约 **9.7×**）

### Wave 2 驻留零拷贝 FFI、PGA 出价标定与流水线回放
- **驻留零拷贝对比（50 轮，逐 wei 零差异：`resident_batch_exact_parity = true`、`resident_combo_exact_parity = true`）**：
  - 驻留 FFI 端到端：`min 702` / **`p50 716`** / `p95 843` / **`p99 931`** / `max 931` µs（较无状态 FFI `p50 874` / `p99 1,061` µs 再降 **18.1%**，较 Python `p50 6,219` / `p99 6,874` µs 提速约 **8.7×**）
  - 驻留内核：`min 582` / **`p50 591`** / `p95 663` / **`p99 717`** / `max 717` µs
- **Base `w3000` PGA 出价器标定（`pga_bidder.py`）**：从留存子块回执提取 **11 个经验 CDF 阶梯点**（`5,041,531` → `47,651,194` wei）；样本报价（毛差 `120,000` micro-USD、`win_gas = 249,363`、存活率 `850,000 ppm`）给出最优出价 `47,651,195` wei（占毛边际 `16.5%`）、期望 EV `82,712` micro-USD，且 `EarlyAborted` 前置守卫较无守卫深度回滚增加 **`+4,033` micro-USD EV**。
- **`MevShadowPipeline` 端到端回放**：在默认 USD 500 总额度 / USD 250 单通道额度约束下，快路径 `p50/p99 = 1,400 / 1,400 µs`（未超时）、后台慢路径完成 `1` 次、无重复竞价、产出 `1` 条有效且 `execution_eligible = false` 的编码意图。

## 4. EIP-1153 合约 Gas 与本地 Cancun Anvil E2E

### Foundry 单测对比（`OasisBatchCycleExecutor.t.sol`）
- `EarlyAborted` 前置守卫：`63,111` gas（≤ `65,000` 探针预算）
- 2 闭环 Mega-Pack：`249,363` gas
- `OasisBatchCycleExecutor` 分 2 笔单独提交：`369,808` gas（含 21k base tx，打包节省 **`120,445` gas / 32.6%**）
- 旧 `OasisAtomicExecutor` 分 2 笔单独提交：`498,054` gas（节省 **`248,691` gas / 49.9%**）
- 6 跳单闭环 / 16 总跳边界测试：`987,754` gas（17 总跳正确拒绝）

### 本地 Cancun Anvil E2E（`chain_id=8453`，临时测试私钥，`total_accounting_residual_wei="0"`）
- `tx1_fast_1cycle`：`status=1`，`gas_used=154,822`，`net_profit_wei=993,602,475,666,352,129`，`residual=0`
- `tx2_slow_2cycle_megapack`：`status=1`，`gas_used=231,304`，`net_profit_wei=2,098,315,262,818,028,932`，`residual=0`
- `tx3_early_aborted_guard`：`status=1`，`gas_used=58,634`，`EarlyAborted=true`，分类 `early_abort_probe`，tracker `active`，`residual=0`

## 5. 全量门禁检查结果

在 Wave 2 合入并补充基准脚本后的完整代码树上（含 `edfd3d1`、`52a4ff7`、`58afc34`）：

| 命令 | 退出码与结果 |
| --- | --- |
| `make rust-check` | **0**。`fmt --check`、`clippy --workspace --all-targets --locked -- -D warnings`、`cargo test --workspace --locked`：41 passed, 0 failed, 0 warnings（19.25 s）。 |
| `make check` | **0**。`compileall`、`ruff check`、`ruff format --check`（1,042 files）、`mypy src`（414 source files）全过；`pytest`：**7,180 passed, 10 既有 `os.fork` 警告, 138 subtests passed**（389.92 s）；前端：**10 local modules** 通过；Foundry（`FOUNDRY_PROFILE=ci forge test`）：**21 suites, 144 passed, 0 failed, 0 skipped**（`OasisBatchCycleExecutorTest` 11/11、`OasisBatchCycleExecutorInvariantTest` 512 runs / 65,536 calls / 0 reverts），`forge fmt --check`、`forge build`、`forge lint` 全过。 |
| `make security-check` | **0**。`pip_audit` 无已知漏洞；`bandit -r src scripts -ll` 0 Med/High（162,034 LOC）；`scripts.check_secrets` 通过。 |
| `make contract-security-check` | **0**。Slither `--fail-low` 检查 103 合约、94 detectors，**`OasisBatchCycleExecutor.sol` 零告警（含 INFO 全为 0）**，其余 8 条 INFO 为 `OasisIntentVault.sol` / `EthV2OrderedBatchProbe.sol` 既有项。 |
| `git diff --check` | **0**。受保护清单（`pyproject.toml`、`uv.lock`、`crates/Cargo.toml`、`contracts/package.json`）零修改；既有未提交文档 `LONG_TERM_PROFIT_ROADMAP.md` 与 `AI_RESEARCH_DESK_EVOLUTION_20261127.md` 原样保留。 |
