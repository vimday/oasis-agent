# Wave 42 · PR #9 主干合入、`126.4 us`（`202.36×`）链上可烧容量截断 Rust 扫核、全三路紧凑 PBS 库与 60 块主网 100% 尘块回滚防护实证

- 日期：2026-12-30
- 主干合入记录：PR [#9](https://github.com/vimday/oasis-agent/pull/9)（Wave 41，CI [`52686395945`](https://github.com/vimday/oasis-agent/actions/runs/52686395945) 4/4 全绿、PR 检查 8/8 全绿）已合入 `origin/main`（合并提交 `d3d9169`）。
- 本轮分支：`wave42/capacity-bounded-sweep-packed-pbs-and-live-proof`（基于合并后的 `origin/main` `d3d9169`；未改动本地主工作区并行未提交变更）
- 核心代码提交：
  - `03a55e3` — `feat(fastpath): add capacity-bounded single-FFI Rust rETH size-sweep kernel`
  - `9083063` — `feat(pbs): unify 3-executor packed PBS library, collateral guard, and drill deduplication`
  - `2c41833` — `feat(reth,radar,console): add capacity-bounded size sweep, q_cap injection, and capacity telemetry`
- GitHub Actions CI：[`52702097579`](https://github.com/vimday/oasis-agent/actions/runs/52702097579)（`2c41833`，**首次推送 4/4 全绿**，连续 **16 个 Wave 27–42 全绿通关**：`Rust fastpath kernel` `1m9s`、`Profit-engine deployment confinement` `1m57s`、`Solidity hook` `2m14s`、`Python safety and accounting` `20m45s`）
- 权限与资金边界：**`execution_eligible: false`、`release_permitted: false`、`promotion_evaluated: false`、`counts_toward_direct_5bps_gate: false`**。本轮未部署合约、未签名广播主网交易、未产生付费 RPC 支出（`rpc_cost_usd = 0`），原直连三池静态 **5 bps** 验收门禁严格未变。

## 1. 工程升级清单（三路零冲突并行交付）

### A. 链上可烧容量截断单次 FFI Rust 跨规模扫核（`03a55e3`）

- [reth_joint_block.rs](../../crates/oasis-core/src/reth_joint_block.rs)、[bridge.py](../../src/oasis_agent/fastpath/bridge.py) 与 [test_rust_reth_joint_block_parity.py](../../tests/unit/test_rust_reth_joint_block_parity.py)（Rust 单测增至 **130/130**，`clippy -D warnings` **0 告警**；Python 差分套件 **21/21**，0 跳过）：
  - 在 `RethJointBlockSizeSweepRequest` 中新增可选向后兼容字段 `max_collateral_eth_wei: Option<U256>`（严格整数/空值反序列化，缺省省略时与 Wave 40–41 无界行为逐字节一致）。
  - 使用 U512 无溢出向下整除精确计算协议最大可烧上限 `max_burnable_reth_wei = (cap_eth * 10^18) / exchange_rate_wad`（保证 `(max_burnable_reth_wei * exchange_rate_wad) / 10^18 <= cap_eth`），逐档标注 `capacity_eligible`（`eth_redeemed_wei <= cap_eth`），并同步追踪无界最优解与容量截断最优解，输出 `capacity_bounded`、`max_collateral_eth_wei`、`max_burnable_reth_wei`、`sizes_filtered_by_capacity`、`unbounded_best_size_reth_wei`、`unbounded_best_expected_net_profit_wei` 及 `unbounded_would_exceed_capacity`（指示无界扫核是否会直接触发主网链上回滚）。
  - **7 档容量截断单次 FFI 发布版实测**：
    - **Aleph Intel i7-13700（Linux x86_64）**：容量截断 7 档 **`p50 = 0.1264 ms`（`126.4 us`，`p95 = 0.1689 ms`，较 7× Python 提速 `202.36×` — 首次在 Aleph 突破 200 倍）**；无界 7 档 `0.1411 ms`（`181.31×`）；精简裁决 `0.0946 ms`（`79.67×`）；
    - **Mac 本机**：容量截断 7 档 **`p50 = 0.1383 ms`（`p95 = 0.1615 ms`，较 7× Python 提速 `223.22×`）**；无界 7 档 `0.1574 ms`（`196.15×`）。

### B. 三大执行器统一紧凑 PBS 信封库（`68B + 100B + 164B`）与锁前抵押容量双闸门（`9083063`）

- [pbs_bundle.py](../../src/oasis_agent/fastpath/pbs_bundle.py)、[reth_arbiter_pbs.py](../../src/oasis_agent/fastpath/reth_arbiter_pbs.py)、[run_reth_dynamic_pbs_drill.py](../../scripts/run_reth_dynamic_pbs_drill.py) 及 3 套测试文件（**87/87** 通过，含真实编译 `OasisAtomicRethBurnExecutor.json` / `OasisInventoryBurnExecutor.json` ABI 逐字节校验、编译版 Osaka Anvil E2E 与真实 Rust 精简裁决 E2E）：
  - 将 Wave 40 100B Ekubo（`AtomicEkuboBurnPackedIntent`，选择器 `0xf5b95b7c`）与 Wave 41 164B `wstETH` 两跳（`AtomicWstethTwoHopBurnPackedIntent`，选择器 `0x6556e2e1`）紧凑编解码与脱敏信封构建器沉淀进 `pbs_bundle.py`，与 `InventoryBurnPackedIntent`（`68B 0x03bc8054` / `100B 0x63a44ce1`）形成三执行器唯一真源，并将 [run_reth_dynamic_pbs_drill.py](../../scripts/run_reth_dynamic_pbs_drill.py) 全部 6 组打包辅助去重委托至 `pbs_bundle.py`。
  - 在 `reth_arbiter_pbs.py` 新增 `InsufficientBurnCollateralError`、`build_packed_bundle_envelope_for_decision` 与原子锁前管线 `select_and_lock_packed_pbs_route`（Rust 精简裁决共识 -> `eth_redeemed_wei <= available_collateral_eth_wei` fail-closed 容量守卫 -> 脱敏信封校验 -> `AntiSelfBidLedger` 加锁），确保在 1-wei 尘块或双引擎分歧时**零账本锁污染**、零回滚空包浪费。

### C. 主网影子/零 RPC 回放边界 `q_cap` 自动注入与雷达/控制台容量防回滚遥测（`2c41833`）

- [run_reth_joint_arbiter_shadow.py](../../scripts/run_reth_joint_arbiter_shadow.py)、[replay_reth_joint_arbiter.py](../../scripts/replay_reth_joint_arbiter.py)、[run_opportunity_radar.py](../../scripts/run_opportunity_radar.py)、[routers_radar.py](../../src/oasis_agent/server/routers_radar.py)、[radar.js](../../src/oasis_agent/server/static/radar.js) 及 4 套测试文件（**745/745** 通过，前端 12 模块 0 `innerHTML`）：
  - 新增 opt-in `--size-sweep-capacity-mode {unbounded,collateral,collateral_plus_eip4895}`（缺省 `unbounded` 保持 Wave 41 100% 兼容）：实时采集与零 RPC 离线回放自动按 `effective_collateral_eth_wei` 注入精确边界档 `q_cap = min(max_burnable_reth_wei, max(sweep_sizes))`（保持 `<= 32` 档），与 Track 1 Rust 内核逐档逐字段验证 0 误差，并支持零 RPC 追溯升级既有 Wave 41 无界采集以量化主网回滚防护率。
  - 雷达、FastAPI 6 条 `/api/v1/radar/*` 路由与纯 DOM 控制台端到端透传并 fail-closed 校验 5 项容量遥测（`capacity_mode`、`blocks_capacity_exhausted`、`blocks_unbounded_would_revert`、`capacity_cap_sizes_injected`、`total_sizes_filtered_by_capacity`），篡改即在全部 6 条接口返回 HTTP `503` 并清空陈旧 DOM。

## 2. Aleph 三项真实以太坊主网与容量防护实证（全部 `rpc_cost_usd = 0`）

### A. Proof 1：Wave 41 主网 30 块（`26,741,033..26,741,062`）零 RPC 追溯容量截断回放

- 对 Wave 41 保留的 30 块主网采集执行离线 `--size-sweep-capacity-mode collateral` 回放（`verified-wave42-collateral.json`，`report_sha256 = 8722af18516e201a69a5096b212a3e7ce249595589ee9fd5f6f05a69d0e5a72b`，`requests_used = 0`，`zero_wei_replay_verified = true`）：
  - 实证常态主网块中 `RocketTokenRETH.getTotalCollateral()` 被搜索者抽干至 `1 wei`（热尘），导致 Wave 41 无界扫核在 **`30 / 30`（100%）** 区块上选出的 `5.0 rETH` 方案**均会触发主网链上回滚**（`blocks_unbounded_would_revert = 30`、`blocks_capacity_exhausted = 30`、`total_sizes_filtered_by_capacity = 210 / 210`、`optimal_route_win_counts = {none: 30}`），6/6 Rust 引擎零误差（中位 `214 us` vs `1,689 us`）。

### B. Proof 2：新主网 30 块实时 `collateral_plus_eip4895` Hexa-Rust 实采与零 RPC 回放（块 `26,741,593..26,741,622`，`197` 次免费 RPC，`USD 0`）

- 实时采集 `reth-hexa-rust-cap-bounded-wave42-30blk-20261230/shadow_report.json`（`plan_sha256 = 2d18d58a…`，`report_sha256 = b24762f5…`，`0` 故障，`0` 自竞价冲突）+ 零 RPC 回放 `verified.json`（`report_sha256 = 9db1add3…`，`zero_wei_replay_verified = true`）：
  - **真实主网残余尘实况**：全部 30 个区块上 `getTotalCollateral()` 为 `6,653,273,934,410 wei`（`6.653 µETH`，合最大可烧 `~5.644 µrETH`）。静态无界 `0.10 rETH` 探针误报 `30/30` 块可盈利（`direct_single: 10, wsteth_two_hop: 20`）。
  - **边界 `q_cap` 自动注入与 100% 回滚防护**：Wave 42 在 **30/30 块全部自动注入精确边界档 `q_cap`**（`capacity_cap_sizes_injected = 30`，总评估 **`240` 档 = `30 × 8`**），精准截断超容量的 **`210 / 240`** 档并测算注入的 `q_cap`（`5.644 µrETH`）无法覆盖 Gas，从而拦截 **`30 / 30`（100%）必回滚/负收益空包**（`blocks_unbounded_would_revert = 30`、`blocks_capacity_exhausted = 30`、`optimal_route_win_counts = {none: 30}`），实时 **`197 us`** / 离线回放 **`194 us`**（8 档单次 FFI，`10.75×` vs Python `2,119 us`），6/6 Rust 引擎（含 `joint_verdict` 回放 `156 us` / **`51.09×`** vs `8,527 us`）全部 **0 误差**。
  - **跨 60 个连续主网块的实证规律**：常态区块中 Rocket Pool `rETH` 抵押池处于热尘耗尽态（`1 wei` 或 `6.65 µETH`），真实可盈利销毁机会严格由离散注入事件触发（EIP-4895 minipool `distributeBalance()` 提款分配或 `RocketDepositPool` 存款流入），直接印证 `0d/1d/2d` 事件驱动架构的必要性。

### C. Proof 3：Wave 42 容量感知 7/7 Rust Parity + 84/84 认证雷达与 FastAPI 6/6 验证（`0 RPC`）

- 雷达输出 `opportunity-radar-wave42-cap-bounded-7of7-20261230`（`radar_report_sha256 = a971a73e03be2b64429ba290be14aea53ff0904eb77c037ef1dbe3fa300f84f8`）：
  - FastAPI 全部 **6/6** `/api/v1/radar/*` 路由实测 HTTP `200`，**7/7 Rust Parity** `all_matched = true` / `total_mismatches = 0`，完整呈现 `capacity_mode = "collateral_plus_eip4895"`、`blocks_unbounded_would_revert = 30`、`blocks_capacity_exhausted = 30`、`capacity_cap_sizes_injected = 30`、`total_sizes_filtered_by_capacity = 210` 与 84/84 `seven_day_window_satisfied = true`。
  - 实测篡改 `blocks_unbounded_would_revert` 在全部 **6/6** 路由 fail-closed 返回 HTTP `503`。

## 3. 本地全量与安全验收结果（`2c41833`）

| 验收项目 | 结果 |
| --- | --- |
| `CARGO_NET_OFFLINE=true make rust-check` | **通过**（**130/130** 单元测试，`clippy -D warnings` 0 告警，Mac + Aleph 双平台通过） |
| `make check`（含编译版 Rust 动态库 + Solidity + Ruff + Mypy + Pytest + 前端） | **通过**（Foundry **253** 合约测试、Python **9,955** 测试 + **138** 子测试、**0 跳过 / 0 失败**、前端 **12** 本地模块链接全通过，仅保留 10 条既有 `os.fork()` 弃用提示） |
| Wave 42 8 核心 Python 文件 `mypy --strict --explicit-package-bases` | **0 错误** |
| `make contract-security-check`（Slither `--fail-pedantic`） | **0 告警**（115 合约 / 94 检测器） |
| `make security-check`（`pip-audit` + `bandit --ignore-nosec` + `check_secrets`） | **0 漏洞 / 0 问题**（**264,863 LOC**）/ 密钥门禁通过 |
| `make live-deployment-check profit-deployment-check` | **通过**（`execution_eligible: false`） |
| GitHub Actions CI ([`52702097579`](https://github.com/vimday/oasis-agent/actions/runs/52702097579)) | **首次推送 4/4 全绿**（连续 16 个 Wave 27–42 全绿） |

## 4. 下一步安全推进建议（Wave 43）

1. 待 PR #10 文档 CI 全绿后复核并合入 `main`。
2. **基于 60 块常态尘块实证的 Wave 43 事件驱动升级（严格保持 `execution_eligible: false`、`release_permitted: false` 及原直连 5 bps 门禁隔离）**：
   - **`1d` 紧凑原子执行器入口扩展**：在 `OasisAtomicRethBurnExecutor.sol` 与 `pbs_bundle.py` 新增 1-minipool 定宽紧凑入口（`executeAtomicBurnEkuboPacked1` `132 B`、`executeAtomicBurnWstethTwoHopPacked1` `196 B`），与 `OasisInventoryBurnExecutor.executeInventoryBurnPacked1`（`100 B`）齐平，直接覆盖触发主网抵押池注水的 `minipool.distributeBalance() + rETH.burn()` 黄金路径。
   - **7.07 天（84/84 轮、50,720 块、3,531 销毁）零 RPC 流入事件回测引擎**：针对真实发生 `TokensBurned` / `distributeBalance()` 注水的事件块而非常态 `1 wei` 尘块，离线复算容量截断 `size_sweep` 与三执行器（`0d/1d`）的实际可达净盈利与竞价上限分布。
   - **主网 EIP-4895 实时事件监听影子探针**：面向父块/当前块 `withdrawals` 命中 Rocket Pool minipool 的真实注水窗口捕获 `1d` 触发时序与容量边界 `q_cap` 真实成交表现。
