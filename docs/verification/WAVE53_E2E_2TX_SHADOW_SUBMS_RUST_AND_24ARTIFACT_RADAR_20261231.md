# Wave 53 · PR #20 主干合入、亚毫秒预解析 Rust 双深池 `2-tx` 核（`0.335 ms` / `201.84×`）、主网同块 8 次免费 `Multicall3` 端到端 `2-tx` 影子编排（`6.81 ms`）与 24 产物 / 33 键跨区块雷达

- 日期：2026-12-31
- 主干合入记录：PR [#20](https://github.com/vimday/oasis-agent/pull/20)（Wave 52，代码 CI [`52937848532`](https://github.com/vimday/oasis-agent/actions/runs/52937848532) 4/4 全绿、PR 检查 8/8 全绿）已合入 `origin/main`（合并提交 `551dfca`）。
- 本轮分支：`wave53/e2e-2tx-shadow-orchestrator-subms-rust-and-24artifact-radar`（基于合并后的 `origin/main` `551dfca`；未改动本地主工作区并行未提交变更）
- 核心代码提交：
  - `7dc21b6` — `feat(reth,radar): wire 24th dual-deep multiblock replay artifact into radar CLI, API & pure-DOM UI`
  - `2dbf0c7` — `feat(reth): add single-block 2-tx dual-deep shadow bundle orchestrator, CLI, and tamper-matrix tests`
  - `c096e6d` — `perf(rust,reth): pre-parse Ekubo and wstETH multi-tick pools for sub-ms dual-deep 2-tx kernel`
- GitHub Actions CI：[`52952757547`](https://github.com/vimday/oasis-agent/actions/runs/52952757547)（`c096e6d`，**首次推送 4/4 全绿**，连续 **27 个 Wave 27–53 全绿通关**：`Rust fastpath kernel` `1m19s`、`Solidity hook` `2m7s`、`Profit-engine deployment confinement` `2m20s`、`Python safety and accounting` `18m0s`）
- 权限与资金边界：**`execution_eligible: false`、`release_permitted: false`、`promotion_evaluated: false`、`counts_toward_direct_5bps_gate: false`**。本轮未修改合约字节码、未部署合约、未签名广播主网交易、未产生付费 RPC 支出（`rpc_cost_usd_micros = 0`），原直连三池静态 **5 bps** 验收门禁严格未变。

## 1. 工程升级清单（三路零冲突并行交付）

### A. 编译态亚毫秒预解析 Rust 双深池 `2-tx` 核（`c096e6d`）

- 升级 [wsteth_two_hop.rs](../../crates/oasis-core/src/wsteth_two_hop.rs)、[reth_dual_deep_2tx.rs](../../crates/oasis-core/src/reth_dual_deep_2tx.rs) 与 [test_rust_reth_dual_deep_2tx_parity.py](../../tests/unit/test_rust_reth_dual_deep_2tx_parity.py)（Rust **148/148** 通过、`#![forbid(unsafe_code)]`、Clippy `-D warnings` 0 告警）：
  - 在 `wsteth_two_hop.rs` 引入一次预解析池结构 `PreparedWstethTwoHopPools` 与 Möller-Granlund 128 位倒数除法预计算 `PrecompDivU128`，在 `reth_dual_deep_2tx.rs` 引入零分配预解析 `PreparedEkuboDirectMultiTick` 与单遍流式规范 SHA-256 封签；
  - 对外 JSON 协议（`oasis.rust-reth-dual-deep-2tx.v1`）与全整数算法保持 **100% 0 wei 逐比特一致**（Wave 52 真实主网块 `26,748,313` 全 30 单元 `result_sha256` 保持 `672c72066edd89be416bd05833deea0076f5f7e340e67d71c898180a54bf6ffa` 不变），同时将 Aleph i7-13700 单块纯 Rust FFI 延迟压降至 **`0.335 ms`（`201.84×`）**。

### B. 单块全链路只读 `2-tx` 影子捆绑编排器与防自竞价记账（`2dbf0c7`）

- 新增 [reth_dual_deep_shadow.py](../../src/oasis_agent/fastpath/reth_dual_deep_shadow.py)、[run_reth_dual_deep_2tx_shadow.py](../../scripts/run_reth_dual_deep_2tx_shadow.py) 与 [test_reth_dual_deep_shadow.py](../../tests/unit/test_reth_dual_deep_shadow.py)（schema `oasis.reth-dual-deep-2tx-shadow-bundle.v1`，`mypy --strict` 0 错，纯整数 0 浮点/0 `assert`）：
  - 将同块 8 次免费 `Multicall3` 主网状态采集（或零 RPC 离线快照输入）→ 编译态 Rust `select_single_vs_dual_deep_2tx_plan` → `AntiSelfBidLedger` 无共享池防自竞价双腿校验与在位策略支配判定 → 面向未改字节码 `OasisAtomicRethBurnExecutor` 的 `100 B`（`0xf5b95b7c` Ekubo 直烧）+ `164 B`（`0x6556e2e1` `wstETH` 两跳）= **`264 B`** 无签名紧凑 Calldata 捆绑封签串成端到端只读流水线；
  - 永久锁定 `unsigned_only: true`、`raw_signed_tx_present: false`、`broadcast_attempted: false` 与四项非授权标志，内置双腿偿付力拆分（`tx2_backloaded_solvent_split`）与完整篡改检测矩阵。

### C. 第 24 类跨区块实链回放产物接入 Opportunity Radar、FastAPI 6/6 与纯 DOM 控制台（`7dc21b6`）

- 升级 [run_opportunity_radar.py](../../scripts/run_opportunity_radar.py)、[routers_radar.py](../../src/oasis_agent/server/routers_radar.py)、[radar.js](../../src/oasis_agent/server/static/radar.js) 与三套雷达测试（[test_opportunity_radar.py](../../tests/unit/test_opportunity_radar.py)、[test_server_radar_api.py](../../tests/unit/test_server_radar_api.py)、[test_console_radar.py](../../tests/unit/test_console_radar.py)，12 个前端模块 0 `innerHTML`）：
  - 新增 `--reth-dual-deep-multiblock-json`（第 **24** 类封签产物：`oasis.reth-dual-deep-multiblock-replay.v1` → `reth_dual_deep_multiblock` + `reth_dual_deep_multiblock_sha256`），清单扩展至 **33 项**；
  - 在服务端与纯 DOM 前端均实施结构+语义双向 fail-closed 校验与陈旧 DOM 清除，只读展示跨区块 `2-tx` 胜率、最差尾部收益、实测 Gas 分位数与 `preserve_eip170_use_2tx` 架构裁决。

## 2. Aleph 四项真实以太坊主网零成本实证（全部 `USD 0`）

### A. Proof 1：Aleph i7-13700 原生预解析 Release Rust 基准（真实主网块 `26,748,313`，`0 RPC`，25 轮中位数）

- 使用与 Wave 52 完全相同的真实主网块 `26,748,313` 三池多 Tick 快照（`32+30` tick，Release `liboasis_core.so` `5,515,464 B`），`verify_python_parity=True` 验证 **0 wei 逐比特对齐**，全 30 单元 `result_sha256 = 672c72066edd89be416bd05833deea0076f5f7e340e67d71c898180a54bf6ffa` 逐位不变：

| 基准场景（主网块 `26,748,313` 全三池真实多 Tick） | Python 中位 | Wave 52 纯 Rust FFI | **Wave 53 纯 Rust FFI（最小）** | **Wave 53 Rust E2E** | **相对 Python / Wave 52 加速** |
| --- | ---: | ---: | ---: | ---: | ---: |
| **单块实时 (`1 cell`, `72 ETH @ 0.05 Gwei`)** | `67.707 ms` | `1.796 ms` | **`0.335 ms`** (`0.315 ms`) | **`3.046 ms`** | **`201.84×`** / **`5.36×`** |
| **全 30 单元矩阵 (`6 surges × 5 baseFees`)** | `347.437 ms` | `6.147 ms` | **`2.068 ms`** (`2.003 ms`) | **`8.841 ms`** | **`168.02×`** / **`2.97×`** |

### B. Proof 2A / 2B / 2C：单块离线校验、主网实时同块 8 次免费 `Multicall3` 与纯热路径时延实测

| 实证模式（均针对 `72 ETH` 涌入档） | 真实主网区块（哈希） | 免费 RPC 请求 | 胜出计划 & 净利（相对单池增量） | 拆单占比（Ekubo / wstETH） | 无签名捆绑（`264 B`）与哈希 | 热路径计算耗时 |
| --- | --- | ---: | --- | ---: | --- | --- |
| **2A · 离线复算 (`--verify-python-parity`)** | `26,748,313` (`0x317909db6a…`, `0.0629 Gwei`, `rETH 1.178845`) | `0` (`USD 0`) | `dual_deep_sequential_2tx` **`+1.296473 ETH`**（**`+0.090848 ETH`**） | `29.55% / 70.45%` (`18.048645 + 43.028066 rETH`) | `59221178eff5…`（报告 `3b12caaa3983…`） | 含全量 Python 对拍 `74.79 ms` |
| **2B · 实时同块 8 次免费 `Multicall3` (`--verify-python-parity`)** | `26,749,845` (`0x2ad0468a17…`, `0.1134 Gwei`, `rETH 1.178916`) | `8` (`USD 0`) | `dual_deep_sequential_2tx` **`+1.389051 ETH`**（**`+0.179124 ETH`**） | **`43.59% / 56.41%`** (`26.624035 + 34.449020 rETH`) | **`107532a2a2f5…`**（报告 `0a775bd57553…`） | 含全量 Python 对拍 `74.73 ms` |
| **2C · 实时块 `26,749,845` 纯热路径回放（无 Python 对拍）** | `26,749,845` (`0x2ad0468a17…`) | `0` (`USD 0`) | `dual_deep_sequential_2tx` **`+1.389051 ETH`**（逐字节一致） | `43.59% / 56.41%` | **`107532a2a2f5…`**（报告 `afe51695cabd…`） | **`6.814 ms`**（Rust 决策 `3.282 ms` / 账本 `0.333 ms` / Calldata `0.288 ms`） |

- 实时块 `26,749,845` 实采子证据完整绑定：`cl_probe_report_sha256 = a4e78c89d3773719abfc5cb6126205f77f54c07e2007e5dfb27b6470a79cc952`、`wsteth_pools_report_sha256 = e4cfb2a548ba30288d58df5634beb1fd0a534be510fe5deaf01383d3824beea4`、`plan_sha256 = bdd172fd6cb9fafdf8701ba420dcfc0cf23ff250a0ca8f87ac1e02803b649f1d`、`rust_result_sha256 = 2d0349717d1e5377b70e2ec97743e662d952f02b873eb298a35eaf6aa790dbd9`。
- 三组实证全部满足：`disjoint_pools_verified = true`、`active_pool_locks = 3`、`self_bid_collisions_admitted = 0`、`tx2_backloaded_solvent_split` 贿赂拆分（实时块 `0.513297 + 0.736849 = 1.250146 ETH`）、`unsigned_only = true`、`raw_signed_tx_present = false`、`broadcast_attempted = false`。

### C. Proof 4：Wave 53 24 产物 / 33 键雷达与 FastAPI 6/6 双组原始+语义篡改核验（`75b2309c…`，`0 RPC`）

- 雷达输出 `opportunity-radar-wave53-24artifacts-mb-20261231`（`radar_report_sha256 = 75b2309ca03b82679c31bcd0970c0144077743825071ed7c9d4cba043eac1b55`，清单扩展至 **`33` 项**，接入第 24 项 `reth_dual_deep_multiblock_sha256 = 8c6004a45361c48c57ac99f24aa742bd721590f07962b748336dd276a46b6ef4`，`verdict = preserve_eip170_use_2tx`）：
  - FastAPI 全部 **6/6** `/api/v1/radar/*` 路由返回 HTTP `200`；
  - 对第 24 类跨区块回放产物执行**未重签原始篡改**与**重签 `radar_report_sha256` 语义篡改**两组测试，均触发全部 **6/6** 路由 fail-closed 返回 HTTP `503`。

## 3. 本地全量与安全验收结果（`c096e6d`）

| 验收项目 | 结果 |
| --- | --- |
| `make check`（含 Release Rust 动态库 + Solidity + Ruff + Mypy + Pytest + 前端） | **通过**（Python **10,935** 通过 / 21 项沙箱 Unix 套接字跳过 / **138** 子测试、Foundry **286** 合约测试、Rust **148** 测试、前端 **12** 本地模块，仅保留 10 条既有 `os.fork()` 弃用提示） |
| `make contract-security-check`（Slither `--fail-pedantic`） | **0 告警**（115 合约 / 94 检测器） |
| `make security-check`（`pip-audit` + `bandit --ignore-nosec` + `check_secrets`） | **0 漏洞 / 0 问题**（**329,419 LOC**）/ 密钥门禁通过 |
| `make live-deployment-check profit-deployment-check` | **通过**（`execution_eligible: false`） |
| GitHub Actions CI ([`52952757547`](https://github.com/vimday/oasis-agent/actions/runs/52952757547)) | **首次推送 4/4 全绿**（连续 **27 个 Wave 27–53** 全绿） |

## 4. 下一步安全推进建议（Wave 54 · 第 25 类 `2-tx` 影子捆绑雷达集成、多块实时影子漂移巡检与 Saturn-1 `2027-01-12` 解锁窗口观察）

1. 待 PR #21 文档检查全绿后复核并合入 `main`。
2. **Wave 54 三线推进（严格保持 `execution_eligible: false`、`release_permitted: false` 及原直连 5 bps 门禁隔离）**：
   - **路线 1 — 将 `oasis.reth-dual-deep-2tx-shadow-bundle.v1` 接入第 25 类封签雷达产物（`34` 清单键）与控制台只读视图**：直观展示单块实时 `2-tx` 拆分决策、无共享池 `AntiSelfBidLedger` 准入状态、无签名 `264 B` Calldata 哈希与亚毫秒/毫秒级热路径耗时遥测；
   - **路线 2 — 多块连续免费 `Multicall3` `2-tx` 影子漂移观察器 + 实时 Osaka Anvil 逐笔回放闭环**：在 Aleph 上对连续主网新块运行只读 8 次免费 `Multicall3` 影子编排并按抽样块回放未改字节码 Osaka Anvil EVM 校验，量化跨时段报价漂移与 `6.8 ms` 热路径尾延迟分布（零签名、零广播、`USD 0`）；
   - **路线 3 — Saturn-1 `2027-01-12T23:44:23Z` 首批大额解锁窗口前瞻只读巡检工具**：基于 Wave 51 6 态信标链日历与 `0x3fe49eae…` / `0x39c3911c…` 退出验证者队列，构建低频只读 `0-cost` 变更检测与告警封签（严格观测，无交易权限）。
