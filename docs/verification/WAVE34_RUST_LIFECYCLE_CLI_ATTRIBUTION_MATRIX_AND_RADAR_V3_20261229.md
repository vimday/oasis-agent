# Wave 34 · PR #1 主干合入、Rust 生命周期 CLI、75 轮战役归因矩阵与 7 产物双 Rust 雷达

- 日期：2026-12-29
- 主干合入记录：PR [#1](https://github.com/vimday/oasis-agent/pull/1)（Wave 25–33 共 34 笔提交，经对照 [REVIEW.md](../../REVIEW.md) 自审 P0/P1/P2 = 0，Wave 33 文档 CI [`52506062176`](https://github.com/vimday/oasis-agent/actions/runs/52506062176) 4/4 全绿）已合入 `origin/main`（合并提交 `e78ece4`）。
- 本轮分支：`wave34/rust-lifecycle-cli-campaign-attribution-and-radar-v3`（基于合并后的 `origin/main` `e78ece4`；未改动本地主工作区并行未提交变更）
- 核心代码提交：
  - `02f8381` — `feat(lifecycle): wire opt-in Rust shadow parity mode and repeatable multi-archive inputs into lifecycle CLI`
  - `bdd2b16` — `feat(reth): add offline campaign-wide burn attribution CLI and unit tests`
  - `c86a27e` — `feat(radar,console): add 7th campaign attribution artifact and dual-Rust parity telemetry`
- GitHub Actions CI：[`52511164463`](https://github.com/vimday/oasis-agent/actions/runs/52511164463)（`c86a27e`，**4/4 全绿**，连续 8 个 Wave 27–34 首次推送 4/4 全绿：`Rust fastpath kernel` `1m0s`、`Profit-engine deployment confinement` `1m36s`、`Solidity hook` `2m18s`、`Python safety and accounting` `12m21s`）
- 权限与资金边界：**`execution_eligible: false`、`release_permitted: false`、`promotion_evaluated: false`、`counts_toward_direct_5bps_gate: false`**。本轮未部署合约、未签名广播主网交易、未产生付费 RPC 支出（`rpc_cost_usd = 0`），原直连三池静态 **5 bps** 验收门禁严格未变。

## 1. 工程升级清单（三路零冲突并行交付）

### A. 离线生命周期校准 CLI 接入 Rust 影子模式与可重复多归档输入（`02f8381`）

- [analyze_opportunity_lifecycle.py](../../scripts/analyze_opportunity_lifecycle.py)：
  - 新增 opt-in `--rust-lifecycle-mode {off,shadow}`（默认 `"off"` 与 Wave 31/32 100% 逐字节兼容，零 FFI 初始化）；启用 `"shadow"` 时在读取文件前 fail-closed 初始化 `FastpathBridge`，同步计时并逐位校验 Python 与 Rust [opportunity_lifecycle.rs](../../crates/oasis-core/src/opportunity_lifecycle.rs) 输出的 `model_sha256`、`verify_lifecycle_model_seal` 与整表字典等价性，将零浮点 `rust_lifecycle_shadow` 封入 `report_sha256`，遇到诚实差异时原样落盘并返回退出码 `3`。
  - 支持 `--direct-shadow`、`--wsteth-shadow` 与 `--joint-shadow` 多次重复传入（`action="append"`），在单输入时保持 Wave 31/32 3 键 `sources` 结构，多输入时补充 `sources["all_sources"]` 并严格拒绝跨归档冲突。
- 回归覆盖：[test_opportunity_lifecycle.py](../../tests/unit/test_opportunity_lifecycle.py)（42/42 通过，联合 `test_rust_opportunity_lifecycle_parity.py` 47/47 通过）。

### B. 7 天主网战役全量原始收据分层归因 CLI（`bdd2b16`）

- 新增 [analyze_reth_campaign_attribution.py](../../scripts/analyze_reth_campaign_attribution.py)（`schema: "oasis.reth-campaign-attribution.v1"`，`chain_id: 1`，`requests_used: 0`）：
  - 零 RPC 扫描 `--campaign-dir/runs/*/panel.json` + 原始 `rpc/` 目录，委托 [analyze_reth_wsteth_hops.py](../../scripts/analyze_reth_wsteth_hops.py) `analyze_panel` 逐轮校验 `panel_sha256` 与原始日志（默认有收据即强制要求 `raw_receipt_logs_available = true`），跨轮按 `tx_hash` 去重并在关键字段冲突时 fail-closed 拒绝。
  - 纯整数零浮点产出 5 路径分类统计、`base_fee_regime_matrix`（按收据 `effectiveGasPrice` 分为 `< 0.1`、`0.1–0.3`、`0.3–0.6`、`0.6–1.5`、`>= 1.5 Gwei` 五档）、`burn_size_matrix`（`< 0.05`、`0.05–0.2`、`0.2–1.0`、`>= 1.0 rETH` 四档）与确定性 Top 10 销毁地址画像，规范自哈希 `report_sha256` 封签（[test_reth_campaign_attribution.py](../../tests/unit/test_reth_campaign_attribution.py) 15/15 通过）。

### C. 只读机会雷达、FastAPI 与控制台升级至 7 产物 + 双 Rust 差分遥测（`c86a27e`）

- [run_opportunity_radar.py](../../scripts/run_opportunity_radar.py)、[routers_radar.py](../../src/oasis_agent/server/routers_radar.py) 与 [radar.js](../../src/oasis_agent/server/static/radar.js)：
  - 新增第 7 类可选自哈希产物 `--reth-campaign-attribution-json`（写入 `report["reth_campaign_attribution"]` 与 `manifest["reth_campaign_attribution_sha256"]`），纳入 `_WAVE_RESEARCH_SECTION_KEYS` fail-closed 交叉校验（任何哈希/类型/权限位篡改均在全部 6 条 `/api/v1/radar/*` 路由返回 HTTP 503 并清空旧视图）。
  - 在 `reth_route_arbiter` 与 `opportunity_lifecycle` 中 fail-closed 透出 `rust_parity` 健康徽章（`0 mismatches`、精确 `SHA-256` 命中与中位 µs 耗时），并在 [radar.js](../../src/oasis_agent/server/static/radar.js) 以纯 DOM / `textContent` 安全渲染（0 XSS，`scripts.check_dashboard` 12 模块通过，跨 4 套件 **368/368** 通过）。

## 2. Aleph 四项真实主网与全栈实测结果（全部 `rpc_cost_usd = 0`）

### A. 6 归档 455 块真实主网生命周期 Rust CLI 实测（零 RPC）

- 产物：`opportunity-lifecycle-wave34-455blk-rust-shadow-20261229.json`（`report_sha256 = 57c82e36…`，一次合并 Wave 28 120 块直连 + Wave 28 60 块两跳 + Wave 32 180 块两跳 + Wave 30 45 块联合 + Wave 32 25 块联合 + Wave 33 25 块联合，合计 **`455` 个主网块 / `980` 条真实池-块观测 / 4 池**）。
- **Rust CLI 逐位一致结果**：`exact_dict_matched = true`、**`exact_model_sha256_matched = true`**（`model_sha256 = 594176f6…`）、`mismatches_count = 0`，Aleph 单次冷调用 Python `1,498 us` -> **Rust `673 us`（`2.23×`）**。
- **455 块主网池衰减特征**：`wsteth_two_hop:0x5a28ed79` 价格变动率 `939 bps`/块、`wsteth_two_hop:0xf24af07c` `915 bps`/块（直连 Ekubo `142 bps`/块的 **`6.4–6.6×`**），四池 `lag=1` 净存活率均为 `10,000 bps`（`4/4 deep_combo`）。

### B. 7 天主网战役 75/84 轮 898 笔原始收据分层归因矩阵（零 RPC）

- `PID 17609` 已连续稳定运行 `5-18:18:13`，推进至 **75 / 84 轮**（`26,690,312..26,735,646`，`45,335` 个零缺口连续主网块）。
- 产物：`reth-campaign-attribution-wave34-20261229.json`（`report_sha256 = e4b5caf2…`，`raw_logs_verified_runs = 75/75`、`unique_receipts = 898`、`unknown_burn_size_count = 0`、合计销毁 `1,464.11 rETH` / 赎回 `1,725.36 ETH`）：
  - **总量分布**：`inventory_only` **587 笔（65.36% / 775.62 rETH）**、`direct_eth_reth` **112 笔（12.47% / 4.44 rETH**，其中 Ekubo `0x964a1828` 100 笔、`0xc1acf514` 7 笔、`0xe8cd99d0` 5 笔）、`other_multi_venue` **96 笔（10.69% / 425.71 rETH）**、**`wsteth_two_hop` 67 笔（7.46% / 29.93 rETH**，达直连 **`6.74×`** 且 `66/67 = 98.5%` 经 `0xb89fdd4f -> 0xf24af07c`）、`unverified_conservation` 36 笔（4.00%）。
  - **按销毁规模分层（`burn_size_matrix`）**：
    - `< 0.05 rETH`（`707` 笔，占 78.7%）：`inventory_only` 占 **`72.70%`**（`514/707`），微利小单由轻库存主导；
    - `0.05–0.2 rETH`（`147` 笔，Minipool 主力区）：原子套利占比飙升至 **`40.12%`**（`direct_eth_reth` `23.12%` + `wsteth_two_hop` `17.00%`），逼近 `inventory_only`（`42.17%`）；
    - `>= 1.0 rETH`（`41` 笔大额鲸鱼单，占总销毁量 `98.4%`）：**`direct_eth_reth` 为 `0 / 41`（`0.00%`）**，仅 `other_multi_venue`（`46.34%`）、`inventory_only`（`24.39%`）与 `wsteth_two_hop`（`4.87%`）可承接。
  - **按有效 Gas 价格分层（`base_fee_regime_matrix`）与竞争对手画像**：
    - 诚实方法学注记：收据 `effectiveGasPrice` 包含 `baseFee + priorityFee`，不含链上 `block.coinbase.transfer()` 直接贿赂；因此高优先级竞价档（`>= 1.5 Gwei`，`80` 笔）中采用 priority-fee 竞价的原子机器人占比升至 `45.00%`（`direct_eth_reth` `33.75%` + `wsteth_two_hop` `11.25%`），而低 priority-fee 档（`< 0.1 Gwei`，`265` 笔）中走 `coinbase.transfer` 的 `inventory_only` 机器人占 **`75.09%`**。
    - Top 销毁地址清晰分化出专职物种：`0x7e562509…`（`29/31` 笔为纯 `wsteth_two_hop`）、`0x6a782b8b…`（`16` 两跳 + `14` 直连的纯原子混合机器人）、`0x45e305c9…`（`42/43` 笔纯轻库存）。

### C. 全 7 类主网研究产物机会雷达 + FastAPI 6/6 路由实测（零 RPC）

- 产物：`opportunity-radar-wave34-7artifacts-20261229`（`radar_report_sha256 = 5fd92269…`，清单核验全部 13 个 SHA-256 哈希，含 `reth_dashboard`、`reth_direct_replay`、`reth_split_backtest`、`reth_minipool_oracle`、`reth_wsteth_forward`、`reth_route_arbiter`、`opportunity_lifecycle`、`reth_campaign_attribution`）。
- FastAPI 实测全部 **6 条 `/api/v1/radar/*` 路由均返回 HTTP 200**，并完整暴露 `reth_route_arbiter.rust_parity`（`all_matched = true`、`total_mismatches = 0`）、`opportunity_lifecycle.rust_parity`（`980` 观测 `0` 误差）与 `reth_campaign_attribution`（`75` 轮 / `898` 收据）。

### D. 30 块 `--confirmations 0` 实时主网双 Rust 联合影子与零 RPC 回放（`26,735,692..26,735,721`）

- 产物：`reth-dual-rust-conf0-wave34-30blk-20261229`（`plan_sha256 = d2c4b8b2…`、`shadow_report_sha256 = c7473c3a…`、`verified_replay_sha256 = 9de661b9…`）。
- **零故障满额实测**：`confirmations = 0`、`blocks_verified = 30/30`、`overlap_blocks_count = 30/30`、`requests_used = 207`（USD 0）、`fault = null`、`zero_wei_replay_verified = true`，挂载 455 块生命周期模型（`594176f6…`），捕获 1 笔 `inventory_only` 销毁收据，`self_bid_collisions_admitted = 0`。
- **双 Rust 实时主网零差验证**：
  - `wsteth_two_hop.rs`：`30/30` 块、**`570/570` 档 `0 wei` 一致**，中位 Python `6,253 us` -> **Rust `740 us`（`8.45×` 中位提速）**；
  - `reth_arbiter.rs`：`30/30` 主决策 + **`120/120` 压力区制** + **`90/90` 临界点** 全部 **0 误差且 `decision_sha256` 逐位一致**，中位 Python `362 us` -> **Rust `199 us`**。

## 3. 本地全量与安全验收结果（`c86a27e`）

| 验收项目 | 结果 |
| --- | --- |
| `make check`（Solidity + Ruff + Mypy + Pytest + 前端） | **通过**（Foundry **227** 合约测试、Python **9,519** 测试 + **138** 子测试、前端 **12** 模块全通过，仅保留 10 条既有 `os.fork()` 弃用提示） |
| Wave 34 9 文件 `mypy --strict --explicit-package-bases` | **0 错误** |
| `make contract-security-check`（Slither `--fail-pedantic`） | **0 告警**（115 合约 / 94 检测器） |
| `make security-check`（`pip-audit` + `bandit --ignore-nosec` + `check_secrets`） | **0 漏洞 / 0 问题**（245,361 LOC）/ 密钥门禁通过 |
| `make live-deployment-check profit-deployment-check` | **通过**（`execution_eligible: false`） |
| GitHub Actions CI (`52511164463`) | **4/4 全绿**（含 Rust **108/108**） |

## 4. 下一步安全推进建议

1. 待 `PID 17609` 完成最后 9 轮（满 **84/84 轮 7.00 天整窗**）后，用 `scripts/analyze_reth_campaign_attribution.py` 产出终版 7.00 天归因与竞价模型报告，并补充真实 `block.baseFeePerGas` 与 `effectiveGasPrice` 分离字段，精确剥离 `priorityFee` 与 `coinbase.transfer` 贿赂。
2. 审阅 Wave 34 PR 并在 CI 全绿后合入 `main`；保持所有执行路径 `execution_eligible: false`、`release_permitted: false` 及原直连 5 bps 验收隔离不变。
