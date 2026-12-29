# Wave 36 · PR #3 主干合入、0.49 ms 单次 FFI 统一主网块内核、生命周期双原子 Osaka 演练与 76 轮结项实证

- 日期：2026-12-29
- 主干合入记录：PR [#3](https://github.com/vimday/oasis-agent/pull/3)（Wave 35，经对照 [REVIEW.md](../../REVIEW.md) 自审 P0/P1/P2 = 0，文档 CI [`52524058456`](https://github.com/vimday/oasis-agent/actions/runs/52524058456) 4/4 全绿）已合入 `origin/main`（合并提交 `90d8c2f`）。
- 本轮分支：`wave36/single-ffi-joint-kernel-pbs-lifecycle-and-closeout`（基于合并后的 `origin/main` `90d8c2f`；未改动本地主工作区并行未提交变更）
- 核心代码提交：
  - `155e90b` — `feat(fastpath,pbs): add lifecycle-calibrated EV consensus and dual-atomic Osaka drill verification`
  - `075f918` — `feat(reth): add offline 7-day campaign closeout CLI and executive report builder`
  - `678d919` — `feat(fastpath,rust): add unified single-FFI rETH joint-block kernel and Python bridge`
- GitHub Actions CI：[`52532584456`](https://github.com/vimday/oasis-agent/actions/runs/52532584456)（`678d919`，**4/4 全绿**，连续 **10 个 Wave 27–36 首次推送 4/4 全绿**：`Rust fastpath kernel` `1m9s`、`Profit-engine deployment confinement` `1m59s`、`Solidity hook` `2m16s`、`Python safety and accounting` `20m26s`）
- 权限与资金边界：**`execution_eligible: false`、`release_permitted: false`、`promotion_evaluated: false`、`counts_toward_direct_5bps_gate: false`**。本轮未部署合约、未签名广播主网交易、未产生付费 RPC 支出（`rpc_cost_usd = 0`），原直连三池静态 **5 bps** 验收门禁严格未变。

## 1. 工程升级清单（三路零冲突并行交付）

### A. 单次 FFI 统一联合主网块 Rust 内核（`678d919`）

- 新增 [reth_joint_block.rs](../../crates/oasis-core/src/reth_joint_block.rs)（`oasis.rust-reth-joint-block.v1` + 紧凑线协议 `oasis.rust-reth-joint-block.compact.v1`），注册于 [lib.rs](../../crates/oasis-core/src/lib.rs) 与 panic-safe C-ABI [ffi.rs](../../crates/oasis-core/src/ffi.rs)（`oasis_evaluate_reth_joint_block_json`），并在 [bridge.py](../../src/oasis_agent/fastpath/bridge.py) 接入 `FastpathBridge.evaluate_reth_joint_block`：
  - 将 Wave 35 的 5 次独立 C-ABI 往返（3 次直连 CL 深度 + 1 次 19 档 `wstETH` 两跳 + 1 次路线仲裁/压力/临界点）合并为**单次零中间 JSON 序列化的纯受检整数 Rust 调用**，复用 [cl_depth.rs](../../crates/oasis-core/src/cl_depth.rs)、[wsteth_two_hop.rs](../../crates/oasis-core/src/wsteth_two_hop.rs) 与 [reth_arbiter.rs](../../crates/oasis-core/src/reth_arbiter.rs)，并支持可选 `pool_lifecycle_adjustments` 实时注入衰减校准。
  - Rust 单测突破 120 项至 **123/123 通过**（新增 15 项测试），[test_rust_reth_joint_block_parity.py](../../tests/unit/test_rust_reth_joint_block_parity.py)（12 组套件）验证与 Python 整条管线 **0 wei 且 `decision_sha256` 逐位一致**。
- **发布版单次 FFI 全链路延迟实测（3 直连池 + 19 档两跳 + 轻库存 + 4 档压力 + 3 组临界点 + 全部 SHA-256 校验）**：
  - **Mac 本机**：`py_enc 0.0232 ms` / **`ffi 0.1327 ms`（`132.7 us`）** / `py_dec 0.3309 ms`，**`total_p50 = 0.4896 ms`、`total_p95 = 0.6685 ms`**，较 Python `9.2192 ms` 提速 **`18.83×`**；
  - **Aleph Intel i7-13700**：`py_enc 0.0263 ms` / **`ffi 0.1343 ms`（`134.3 us`）** / `py_dec 0.3419 ms`，**`total_p50 = 0.5003 ms`、`total_p95 = 0.5588 ms`**，较 Python `7.4225 ms` 提速 **`14.84×`**。

### B. 7 天主网战役结项与执行摘要生成器（`075f918`）

- 新增零 RPC 纯整数 CLI [build_reth_campaign_closeout.py](../../scripts/build_reth_campaign_closeout.py)（`schema: "oasis.reth-campaign-closeout.v1"`）与测试 [test_reth_campaign_closeout.py](../../tests/unit/test_reth_campaign_closeout.py)：
  - fail-closed 综合 `dashboard.json`、`oasis.reth-campaign-attribution.v1`（强制 Wave 35 真实 `baseFee`/竞价/`gas_used` 矩阵）、可选 `oasis.reth-dynamic-pbs-drill.v1` 与 `oasis.opportunity-lifecycle-report.v1`，生成规范自哈希 `report_sha256` 封签 JSON 及零浮点确定性 Markdown 结项报告（`--markdown-out`）。

### C. 生命周期校准 EV + 双引擎 Rust 共识 + 双原子路径 Osaka PBS 演练（`155e90b`）

- [reth_arbiter_pbs.py](../../src/oasis_agent/fastpath/reth_arbiter_pbs.py) 与 [run_reth_dynamic_pbs_drill.py](../../scripts/run_reth_dynamic_pbs_drill.py)：新增 opt-in `--lifecycle-model-json`（在双引擎 Python+Rust 共识与 `AntiSelfBidLedger` 锁前应用实盘生命周期校准）与 opt-in `--verify-both-atomic-paths`（零伪造报价下诚实区分自然切换 `both_atomic_paths_selected_naturally` 与独立次级原子实链校验 `regime_explicit_secondary_atomic`，缺省与 Wave 31/33 100% 兼容；[test_reth_arbiter_pbs.py](../../tests/unit/test_reth_arbiter_pbs.py) 联合生命周期测试 **55/55** 通过）。

## 2. Aleph 三项真实主网与全栈实测结果（全部 `rpc_cost_usd = 0`）

### A. 单次 FFI 统一主网块内核 Aleph Intel i7-13700 实测（零 RPC）

- Aleph Linux x86_64 实测 Rust **123/123** 全通过，`test_rust_reth_joint_block_parity.py` **12/12** 全通过（`0.97s`），纯 Rust FFI **`134.3 us`**、端到端 **`0.5003 ms`（`p95 = 0.5588 ms`、`14.84×` 提速）**。

### B. Aleph Docker Osaka Anvil 生命周期 + 双引擎 Rust 共识 + 双原子实链分叉演练（主网块 `26,736,330`）

- 产物：`reth-dynamic-pbs-lifecycle-dual-atomic-wave36-20261229.json`（`report_sha256 = e7173dfc…`，硬分叉 `osaka`，挂载 455 块生命周期模型 `594176f6…` + `--rust-arbiter-verify` + `--verify-both-atomic-paths`）。
- **核心结果**：`all_scenarios_passed = true`、`all_invariants_passed = true`、**`both_atomic_paths_selected_naturally = true`**、**`both_atomic_paths_executed_onchain = true`**（自然三区制直接完整覆盖 **`['atomic_wsteth_two_hop', 'atomic_ekubo', 'inventory']`**，无需额外隔离场景）、`lifecycle_calibration.scenarios_calibrated = 3`、**`rust_dual_engine_consensus = 3/3 all_sha256_matched = true`（中位 `184 us`）**、`self_bid_collisions_admitted = 0` / `prevented = 4`。
- **实链 Gas 实测（全资产 / coinbase / 日志残差均 `0 wei`）**：
  - `atomic_wsteth_two_hop`：**`272,391 gas`**；
  - `atomic_ekubo`：**`195,111 gas`**。

### C. 7 天战役推进至 76/84 轮（90.47%）与四产物自动结项报告实测（零 RPC）

- `PID 17609` 连续稳定运行 `5-20:28:10`，完成 **76 / 84 轮（`90.47%`，`45,932` 个零缺口连续主网块 `26,690,312..26,736,243`、`912` 笔原始收据、`1,556.6504 rETH` 销毁、`1,834.4430 ETH` 赎回、`1,536 / 3,500` 请求、`\$0.00` RPC 成本）**。
- 产物：`reth-campaign-closeout-wave36-20261229.json`（`report_sha256 = 362b2376…`，`dashboard_sha256 = 81acf8b0…`）及自动生成的确定性 Markdown 摘要 `reth-campaign-closeout-wave36-20261229.md`：
  - **精确有理数机制检验（912/912 收据 `unknown_base_fee_count = 0`）**：`inventory_share_rises_with_base_fee = true`（`< 0.1 Gwei` `63.40%` -> `0.1–0.3` `66.66%` -> `0.3–0.6` **`76.74%`** -> `0.6–1.5` **`75.00%`**；`>= 0.3 Gwei` 综合 `76.36%`）、**`wsteth_eliminated_above_0_6_gwei = true`（`0/12`）**、鲸鱼单（`>= 1.0 rETH`）直连池占比 **`0.00%`（`0/43`）**、两跳 vs 直连销毁量比 **`6.7204×`**、`inventory_only` 零 priority-fee 占比 **`49.07%`**（vs 直连 `7.82%` / 两跳 `7.46%`）。
  - **Osaka Anvil 实测合约 Gas vs 76 轮全网实测基准**：
    - `atomic_ekubo`（`195,111 gas`）vs 主网直连（`n = 115`，中位 `352,081` / p25 `267,383`）：**省 `156,970 gas`（`-44.58%`）**、较 p25 省 **`72,272 gas`（`-27.02%`）**；
    - `atomic_wsteth_two_hop`（`272,391 gas`）vs 主网两跳（`n = 67`，中位 `419,655` / p25 `357,640` / 最低 `285,391`）：**省 `147,264 gas`（`-35.09%`）**、较 p25 省 **`85,249 gas`（`-23.83%`）**、**较全网 6.38 天最低实测再省 `13,000 gas`（`-4.55%`，`beats_mainnet_min = true`）**。

## 3. 本地全量与安全验收结果（`678d919`）

| 验收项目 | 结果 |
| --- | --- |
| `CARGO_NET_OFFLINE=true make rust-check` | **通过**（`cargo fmt`、`clippy -D warnings` 0 告警、**123/123** 单元测试通过，Mac + Aleph Linux x86_64 双平台通过） |
| `make check`（Solidity + Ruff + Mypy + Pytest + 前端） | **通过**（Foundry **227** 合约测试、Python **9,639** 测试 + **138** 子测试、前端 **12** 模块全通过，仅保留 10 条既有 `os.fork()` 弃用提示） |
| Wave 36 7 文件 `mypy --strict --explicit-package-bases` | **0 错误** |
| `make contract-security-check`（Slither `--fail-pedantic`） | **0 告警**（115 合约 / 94 检测器） |
| `make security-check`（`pip-audit` + `bandit --ignore-nosec` + `check_secrets`） | **0 漏洞 / 0 问题**（251,464 LOC）/ 密钥门禁通过 |
| `make live-deployment-check profit-deployment-check` | **通过**（`execution_eligible: false`） |
| GitHub Actions CI (`52532584456`) | **4/4 全绿** |

## 4. 下一步安全推进建议

1. 待 PR #4 文档 CI 全绿后合入 `main`。
2. 下一波（Wave 37）可将 `FastpathBridge.evaluate_reth_joint_block`（`0.50 ms` 单次 FFI）接入 `scripts/run_reth_joint_arbiter_shadow.py`（opt-in `--rust-joint-block-mode {off,shadow}`）替代 5 次独立往返并做实盘对照；并待 `PID 17609` 跑满 **84/84 轮 7.00 天整窗**（尚余 8 轮 / 约 15 小时）用 `build_reth_campaign_closeout.py` 一键封存 7.00 天终版结项报告，同时保持全部路径 `execution_eligible: false`、`release_permitted: false` 及原直连 5 bps 验收隔离不变。
