# Wave 35 · PR #2 主干合入、Tri-Rust 实时主网差分与真实 `baseFeePerGas`/Gas/竞价矩阵实证

- 日期：2026-12-29
- 主干合入记录：PR [#2](https://github.com/vimday/oasis-agent/pull/2)（Wave 34，经对照 [REVIEW.md](../../REVIEW.md) 自审 P0/P1/P2 = 0，文档 CI [`52513391608`](https://github.com/vimday/oasis-agent/actions/runs/52513391608) 4/4 全绿）已合入 `origin/main`（合并提交 `d5aafe5`）。
- 本轮分支：`wave35/tri-rust-joint-shadow-true-basefee-and-radar-v4`（基于合并后的 `origin/main` `d5aafe5`；未改动本地主工作区并行未提交变更）
- 核心代码提交：
  - `7ab2c15` — `feat(reth): add true base_fee_wei regime split, bidding channel matrix, and gas_used quantiles`
  - `9ba2b58` — `feat(fastpath): wire opt-in --rust-direct-mode shadow (Tri-Rust) into joint arbiter & replay`
  - `b7d8985` — `feat(radar,console): surface Wave 35 true base-fee/bidding/gas matrices and Tri-Rust parity`
- GitHub Actions CI：[`52520176654`](https://github.com/vimday/oasis-agent/actions/runs/52520176654)（`b7d8985`，**4/4 全绿**，连续 9 个 Wave 27–35 首次推送 4/4 全绿：`Rust fastpath kernel` `1m10s`、`Profit-engine deployment confinement` `2m13s`、`Solidity hook` `2m21s`、`Python safety and accounting` `21m49s`）
- 权限与资金边界：**`execution_eligible: false`、`release_permitted: false`、`promotion_evaluated: false`、`counts_toward_direct_5bps_gate: false`**。本轮未部署合约、未签名广播主网交易、未产生付费 RPC 支出（`rpc_cost_usd = 0`），原直连三池静态 **5 bps** 验收门禁严格未变。

## 1. 工程升级清单（三路零冲突并行交付）

### A. 真实区块 `baseFeePerGas` 剥离、竞价通道与 `gas_used` 分位数矩阵（`7ab2c15`）

- [analyze_reth_campaign_attribution.py](../../scripts/analyze_reth_campaign_attribution.py)：零新增 RPC，在保留 Wave 34 全部既有字段（含 `effectiveGasPrice` 视角的 `base_fee_regime_matrix`）100% 向后兼容的基础上，逐轮绑定并校验 `panel["receipts"]` 的真实 `base_fee_wei` 与 `priority_fee_wei`（强制校验 `base_fee_wei + priority_fee_wei == effective_gas_price_wei` 与跨轮一致性，冲突即 fail-closed），新增三张纯整数零浮点实证矩阵：
  1. `true_base_fee_regime_matrix` + `unknown_base_fee_count`（按真实区块 `baseFeePerGas` 五档分层）；
  2. `bidding_channel_matrix`（按五类路径统计 `priority_fee_wei == 0` 代理 `coinbase.transfer` 通道 vs `priority_fee_wei > 0` EIP-1559 小费通道、`zero_priority_share_bps`、精确 `priority_fee_paid_sum_wei` 与下中位 `median_priority_fee_wei`）；
  3. `gas_used_by_route_class`（按五类路径输出 `n`/`min`/`p25`/`median`/`p75`/`max` 精确整数 `gas_used` 分位数）。
- 回归覆盖：[test_reth_campaign_attribution.py](../../tests/unit/test_reth_campaign_attribution.py)（26/26 通过，联合 `test_reth_wsteth_receipts.py` 84/84 通过）。

### B. 联合主网观测与零 RPC 回放接入 `--rust-direct-mode shadow`（Tri-Rust 全覆，`9ba2b58`）

- [run_reth_joint_arbiter_shadow.py](../../scripts/run_reth_joint_arbiter_shadow.py) 与 [replay_reth_joint_arbiter.py](../../scripts/replay_reth_joint_arbiter.py)：新增 opt-in `--rust-direct-mode {off,shadow}`（默认 `"off"` 与 Wave 30/32/33 100% 逐字节兼容），调用编译态 Rust `FastpathBridge.evaluate_cl_depth`（[cl_depth.rs](../../crates/oasis-core/src/cl_depth.rs)）覆盖全部 3 座直连 ETH/rETH 池（Ekubo `0x964a1828` + UniV4 `0xe8cd99d0`/`0xc1acf514` 含 `protocol_fee`），并与 `--rust-two-hop-mode shadow`、`--rust-arbiter-mode shadow` **复用单一 `FastpathBridge()` 实例**，离线回放器 fail-closed 复核 `rust_direct_shadow` 并对诚实差异返回退出码 `3`、对篡改返回退出码 `2`（[test_reth_joint_arbiter_shadow.py](../../tests/unit/test_reth_joint_arbiter_shadow.py) 33/33 通过，联合 `test_rust_cl_depth_parity.py` 39/39 通过）。

### C. 7 产物机会雷达 CLI、FastAPI 与控制台 UI 升级（`b7d8985`）

- [run_opportunity_radar.py](../../scripts/run_opportunity_radar.py)、[routers_radar.py](../../src/oasis_agent/server/routers_radar.py) 与 [radar.js](../../src/oasis_agent/server/static/radar.js)：fail-closed 透出 Wave 35 四项战役深度矩阵与 `rust_parity["direct"]`（整合为完整 `Tri-Rust` 健康状态：`direct` + `two_hop` + `arbiter`），100% 兼容 Wave 34 产物，篡改即全 6 条 `/api/v1/radar/*` 路由 HTTP 503 并清空旧视图，`radar.js` 零 `innerHTML` 纯 DOM 安全渲染（`scripts.check_dashboard` 12 模块通过，跨 4 套件 **451/451** 通过）。

## 2. Aleph 三项真实主网与全栈实测结果（全部 `rpc_cost_usd = 0`）

### A. 75/84 轮 898 笔主网收据真实 `baseFeePerGas` × 竞价通道 × `gas_used` 全量实证（零 RPC）

- 产物：`reth-campaign-attribution-wave35-true-basefee-20261229.json`（`report_sha256 = 8c03e55f…`，`PID 17609` 连续稳定 `5-19:13:33`，`runs_scanned = 75/75`，`26,690,312..26,735,646`，**`unique_receipts = 898`、`unknown_base_fee_count = 0`、`100%` 精确通过 `base_fee_wei + priority_fee_wei == effective_gas_price_wei`**）。
- **1. 真实 `block.baseFeePerGas` 单调印证理论临界点（`true_base_fee_regime_matrix`）**：

| 真实区块 `baseFeePerGas` 区间 | 总收据数 | `inventory_only` 占比 | `direct_eth_reth` 占比 | `wsteth_two_hop` 占比 | 与理论临界点模型对照 |
| --- | ---: | ---: | ---: | ---: | --- |
| `< 0.1 Gwei` | 616 | **63.47%**（391） | 12.17%（75） | **7.79%**（48） | 低于 `0.454 Gwei`，两跳与直连原子共存 |
| `0.1–0.3 Gwei` | 227 | **67.84%**（154） | 12.77%（29） | **7.04%**（16） | 库存占比稳步上升 |
| `0.3–0.6 Gwei` | 43 | **76.74%**（33） | 11.62%（5） | **6.97%**（3） | 跨过 `0.454 Gwei` 附近，库存跃升至四分之三以上 |
| `0.6–1.5 Gwei` | 12 | **75.00%**（9） | **25.00%**（3） | **0.00%（0）** | **高于 `0.454 Gwei` 两跳完全被挤出（`0/12`），直连（临界点 `1.543 Gwei`）仍存活** |
| `>= 1.5 Gwei` | 0 | — | — | — | 本 6.25 天窗口内主网真实 baseFee 未破 `1.5 Gwei` |

- **2. 竞价通道彻底分化（`bidding_channel_matrix`）**：
  - **`inventory_only`（587 笔）**：**`49.57%`（291/587）采用 `0 wei` priority fee（下中位 `median_priority_fee_wei = 1 wei`）**，近半数轻库存竞争者走 `block.coinbase.transfer()` 私密 PBS 直贿；
  - **`direct_eth_reth`（112 笔）**：**`91.97%`（103/112）走 EIP-1559 priority fee**（中位 **`0.462 Gwei`**，仅 `8.03%` 零小费）；
  - **`wsteth_two_hop`（67 笔）**：**`92.54%`（62/67）走 EIP-1559 priority fee**（中位 **`0.299 Gwei`**，仅 `7.46%` 零小费）。
- **3. 主网真实 `gas_used` 分位数 vs 我方合约实测基准（`gas_used_by_route_class`）**：
  - `inventory_only`（`n = 587`）：min `137,149` / p25 `193,674` / **median `269,305`** / p75 `373,253`；
  - `direct_eth_reth`（`n = 112`）：min `178,019` / p25 `267,306` / **median `352,900`** — 我方 Osaka Anvil `OasisAtomicBurnExecutor`（**`195,113 gas`**）较主网中位低 **`-44.7%`**、较 p25 低 **`-27.0%`**；
  - `wsteth_two_hop`（`n = 67`）：min `285,391` / p25 `357,640` / **median `419,655`** — 我方 Osaka Anvil `atomic_wsteth_two_hop`（**`272,340 gas`**）**低于全网 6.25 天最低实测值（`-4.6%`）且较主网中位低 `-35.1%`**。

### B. 30 块实时主网 Tri-Rust 同块联合影子与零 RPC 回放（`26,735,961..26,735,990`）

- 产物：`reth-tri-rust-joint-wave35-30blk-20261229`（`plan_sha256 = 42caa300…`、`shadow_report_sha256 = 29c67923…`、`verified_replay_sha256 = a1d84f72…`，`requests_used = 208`，USD 0，`fault = null`，`blocks_verified = 30/30`，`zero_wei_replay_verified = true`，本低 gas 窗口 `wsteth_two_hop` 切换并赢得 `30/30` 块）。
- **三路编译态 Rust 内核实时主网同步零差验证（复用同一 `FastpathBridge`）**：
  1. `cl_depth.rs`（`rust_direct_shadow`）：**`30/30` 块、`90/90` 池 `0 wei` 一致**（`max_abs_diff_wei = 0`，中位 `137 us` vs 纯单 tick Python `71 us` — 诚实量化 3 次小负载 JSON FFI 往返开销高于单 tick Python 纯算术，适合校验而非拆单热循环）；
  2. `wsteth_two_hop.rs`（`rust_two_hop_shadow`）：**`30/30` 块、`570/570` 档 `0 wei` 一致**，中位 Python `6,654 us` -> **Rust `339 us`（`19.63×` 中位提速）**；
  3. `reth_arbiter.rs`（`rust_arbiter_shadow`）：**`30/30` 主决策 + `120/120` 压力档 + `90/90` 临界点 `decision_sha256` 逐位一致**，中位 Python `422 us` -> **Rust `226 us`**。

### C. 全 7 产物 Wave 35 Tri-Rust + 真实 `baseFee` 雷达与 FastAPI 6/6 路由实测（零 RPC）

- 产物：`opportunity-radar-wave35-trirust-20261229`（`radar_report_sha256 = c3d3ba3b…`）。
- FastAPI 实测全部 **6/6 条 `/api/v1/radar/*` 路由 HTTP 200**，同一份雷达产物端到端透出 **全部 4 颗 Rust 内核 0 误差认证**（`Tri-Rust`: `direct` + `two_hop` + `arbiter` 0 mismatches + `opportunity_lifecycle` 980 观测 `exact_model_sha256_matched = true`）以及 `true_base_fee_regime_matrix`、`bidding_channel_matrix`、`gas_used_by_route_class`。

## 3. 本地全量与安全验收结果（`b7d8985`）

| 验收项目 | 结果 |
| --- | --- |
| `make check`（Solidity + Ruff + Mypy + Pytest + 前端） | **通过**（Foundry **227** 合约测试、Python **9,616** 测试 + **138** 子测试、前端 **12** 模块全通过，仅保留 10 条既有 `os.fork()` 弃用提示） |
| Wave 35 10 文件 `mypy --strict --explicit-package-bases` | **0 错误** |
| `make contract-security-check`（Slither `--fail-pedantic`） | **0 告警**（115 合约 / 94 检测器） |
| `make security-check`（`pip-audit` + `bandit --ignore-nosec` + `check_secrets`） | **0 漏洞 / 0 问题**（247,037 LOC）/ 密钥门禁通过 |
| `make live-deployment-check profit-deployment-check` | **通过**（`execution_eligible: false`） |
| GitHub Actions CI (`52520176654`) | **4/4 全绿**（含 Rust **108/108**） |

## 4. 下一步安全推进建议

1. 等 PR #3 文档 CI 全绿后合入 `main`；待 `PID 17609` 跑满 **84/84 轮 7.00 天整窗**（尚余约 9 轮 / 17 小时），一键刷新终版 7.00 天 `oasis.reth-campaign-attribution.v1` 结项实证。
2. 如需消除单 tick 直连池 3 次独立 JSON FFI 往返开销（`137 us` vs Python `71 us`），可在下一波把单块 `direct + two_hop + arbiter` 合并为单次紧凑批量 FFI 调用，将全链路 Rust 延迟继续压缩至 `< 0.5 ms`；同时保持所有路径 `execution_eligible: false`、`release_permitted: false` 及原直连 5 bps 验收隔离不变。
