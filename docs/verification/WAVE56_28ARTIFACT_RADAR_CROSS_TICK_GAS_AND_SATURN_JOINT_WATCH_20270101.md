# Wave 56 · PR #23 主干合入、Rust+Python 跨 Tick 动态 Gas 校准（`0.302 ms` / 误差缩减 `105.6×` 至 `0.00109 bps`）、6 请求统一 CL+EL 滚动巡检与 28 产物 / 37 键雷达（连续 30 个 Wave 全绿）

- 日期：2027-01-01
- 主干合入记录：PR [#23](https://github.com/vimday/oasis-agent/pull/23)（Wave 55，代码 CI [`53006733934`](https://github.com/vimday/oasis-agent/actions/runs/53006733934) 4/4 全绿、PR 检查 8/8 全绿）已合入 `origin/main`（合并提交 `5b102dc`）。
- 本轮分支：`wave56/radar-28th-el-watch-tick-gas-calibration-and-saturn-cl-el-joint`（基于合并后的 `origin/main` `5b102dc`；未改动本地主工作区并行未提交变更）
- 核心代码提交：
  - `4b2db6a` — `feat(reth,radar): wire 28th Saturn-1 EL balance & DepositPool watch artifact`
  - `02c5cf8` — `feat(reth): add unified 6-call Saturn-1 CL + EL joint rolling time-series watcher`
  - `6392aa9` — `feat(fastpath): add optional cross-tick dynamic gas calibration to dual-deep 2-tx Rust+Python kernels`
- GitHub Actions CI：[`53015643816`](https://github.com/vimday/oasis-agent/actions/runs/53015643816)（`6392aa9`，**首次推送 4/4 全绿**，连续 **30 个 Wave 27–56 全绿通关**：`Rust fastpath kernel` `56s`、`Solidity hook` `2m5s`、`Profit-engine deployment confinement` `2m17s`、`Python safety and accounting` `17m30s`）
- 权限与资金边界：**`execution_eligible: false`、`release_permitted: false`、`promotion_evaluated: false`、`counts_toward_direct_5bps_gate: false`**，且永久锁定 `shadow_only: true`、`observation_only: true`。本轮未修改合约字节码、未部署合约、未签名广播主网交易、未产生付费 RPC 支出（`rpc_cost_usd_micros = 0`），原直连三池静态 **5 bps** 验收门禁严格未变。

## 1. 工程升级清单（三路零冲突并行交付，14 文件 `+9,653 / -205`）

### A. 编译态 Rust + Python 0 wei 对齐跨 Tick 动态 Gas 校准（`6392aa9`）

- 升级 [wsteth_two_hop.rs](../../crates/oasis-core/src/wsteth_two_hop.rs)、[reth_dual_deep_2tx.rs](../../crates/oasis-core/src/reth_dual_deep_2tx.rs)、[reth_dual_deep_whale.py](../../src/oasis_agent/fastpath/reth_dual_deep_whale.py)、[bridge.py](../../src/oasis_agent/fastpath/bridge.py) 与 [test_rust_reth_dual_deep_2tx_parity.py](../../tests/unit/test_rust_reth_dual_deep_2tx_parity.py)（Rust **149/149** 通过、`#![forbid(unsafe_code)]`、Clippy `-D warnings` 0 告警；`mypy --strict` 0 错）：
  - 在 `PreparedWstethQuote`（零分配 `Copy` 结构）补齐 `leg1_ticks_crossed` / `leg2_ticks_crossed` / `total_ticks_crossed` 并修正边界 tick 计数；在双深池 `2-tx` 内核与 1D/2D 拆单优化器中引入可选零默认参数 `ekubo_per_crossed_tick_gas` 与 `wsteth_per_crossed_tick_gas`（严格整数 `0..=200_000`，默认 `0` 不输出任何新增序列化字段，**100% 保持 Wave 52/53 `result_sha256` 逐比特不变**）；
  - 当任一每 tick Gas > 0 时，优化器按每个候选拆分实际跨越 tick 数动态计入 Gas 成本并在高 `baseFee` 下自动规避非经济 tick 边界，与 Python 达成 **0 wei 逐比特对齐**。

### B. 统一 6 请求（`USD 0`）Saturn-1 CL + EL 联合滚动时间序列巡检器（`02c5cf8`）

- 新增 [reth_saturn_joint_watch.py](../../src/oasis_agent/fastpath/reth_saturn_joint_watch.py)、[run_reth_saturn_joint_watch.py](../../scripts/run_reth_saturn_joint_watch.py) 与 [test_reth_saturn_joint_watch.py](../../tests/unit/test_reth_saturn_joint_watch.py)（schema `oasis.reth-saturn-joint-watch.v1`，66 项新测含 56 项篡改矩阵，`mypy --strict` 0 错，纯整数 0 浮点/0 `assert`）：
  - 单命令 `--live-joint` 串联 Step 1 信标链刷新（`4` 次免费 Beacon 请求）→ Step 2 执行层余额联查（`2` 次免费 `Multicall3` 请求）→ Step 3 跨层一致性核验与滚动时间序列封签（支持 `--prior-joint-watch-json` 单调递增链式累计 `rolling_history`、每拍及累计增量与 7 级联合严重度裁决，双账本事前预留、零重试、`USD 0`）。

### C. 第 28 类执行层余额与存款池联查产物接入 Opportunity Radar、FastAPI 6/6 与纯 DOM 控制台（`4b2db6a`）

- 升级 [run_opportunity_radar.py](../../scripts/run_opportunity_radar.py)、[routers_radar.py](../../src/oasis_agent/server/routers_radar.py)、[radar.js](../../src/oasis_agent/server/static/radar.js) 及三套雷达测试（[test_opportunity_radar.py](../../tests/unit/test_opportunity_radar.py)、[test_server_radar_api.py](../../tests/unit/test_server_radar_api.py)、[test_console_radar.py](../../tests/unit/test_console_radar.py)，新增 43 项测试，12 个前端模块 0 `innerHTML`）：
  - 新增 `--reth-saturn-el-balance-watch-json`（第 **28** 类：`oasis.reth-saturn-el-balance-watch.v1` → `reth_saturn_el_balance_watch` + `reth_saturn_el_balance_watch_sha256`），清单扩展至 **37 项**，原始与重签语义篡改均触发 **6/6** fail-closed HTTP `503` 与陈旧 DOM 清除。

## 2. Aleph 三项 2027-01-01 真实以太坊主网零成本实证（全部 `USD 0`）

### A. Proof 1：Aleph i7-13700 原生 Release Rust 跨 Tick 动态 Gas 基准与实时块 `26,751,694` 校准（`0 RPC`）

- Fresh Release `liboasis_core.so`（`5,549,928 B`）在真实主网块 `26,748,313`（`32+30` 真实 tick）上默认 `(0, 0)` **逐比特保持 Wave 52/53 哈希 `672c72066edd89be416bd05833deea0076f5f7e340e67d71c898180a54bf6ffa`**（`parity=True`），25 轮中位纯 Rust FFI 延迟：
  - `1cell_default0`：**`0.294 ms`**（最小 `0.281 ms`）；**`1cell_dynamic_15k_18k`：`0.302 ms`**（最小 `0.290 ms`，仅增 **`+0.008 ms`**，`parity=True`）；
  - `30cells_default0`：**`2.057 ms`**（最小 `2.014 ms`）；`30cells_dynamic_15k_18k`：**`3.369 ms`**（最小 `3.275 ms`，`parity=True`）。
- **2027-01-01 主网块 `26,751,694` 对齐实时 Docker Osaka Anvil EVM（`623,236` gas、`1.4193872838 ETH`、`0.2578 Gwei`、`dbd4677f…`）**：

| 跨 Tick 动态 Gas 参数 (`ekubo, wsteth`) | 离线估算 Gas（差值） | 实跨 Tick（Ekubo + wstETH） | 离线 Rust/Python 净利（0 wei 一致） | 相对实时 Osaka EVM 绝对误差 | 占净利基点（相对 `(0,0)` 改善） |
| --- | ---: | --- | ---: | ---: | ---: |
| `(0, 0)`（默认固定基线） | `560,445` (`-62,791`) | `12 + 7 = 19` | `1.4194036301 ETH` | `0.000016346 ETH` | `0.11516 bps`（基线） |
| **`(3,305, 3,305)`（单例实测校准）** | **`623,240` (`+4`)** | **`12 + 7 = 19`** | **`1.4193874386 ETH`** | **`0.000000155 ETH`** | **`0.00109 bps`（误差降 `105.6×`！）** |
| `(3,300, 3,300)`（整数规整值） | `623,145` (`-91`) | `12 + 7 = 19` | `1.4193874631 ETH` | `0.000000179 ETH` | `0.00126 bps`（误差降 `91.2×`） |

### B. Proof 2：Saturn-1 统一 6 请求 CL + EL 两拍滚动时间序列实测（Tick 1 离线 → Tick 2 实时 `6` 请求，`USD 0`）

- Tick 1（`5c05711e…`，`seq = 1`，`0 RPC`）：`head_slot = 15,991,812`、`el_block = 26,751,701`、`DepositPool = 16.336320 ETH`、`earliest_countdown_s = 1,071,696`、`joint_verdict = deposit_pool_surge_observed`；
- Tick 2（`b68e7f53ae3773239e158eadf2f6f4fa73f64aac2ea5ab556be2aac67646b864`，`seq = 2`，**实时 `4` Beacon + `2` EL = `6` 次免费请求，`USD 0`**）：
  - 单调链式推进 **`+1,298` slots（`15,991,812 -> 15,993,110`，`+15,576 s` = `4h 19m 36s`）**与 **`+319` 执行层区块（`26,751,701 -> 26,752,020`，`+3,828 s` = `1h 3m 48s`）**；
  - `RocketDepositPool` 持续高位停留于 **`16.336320 ETH`**（超 1 小时未消化，维持 `joint_verdict = deposit_pool_surge_observed`），最早解锁窗口 `0x3fe49eae…`（`2027-01-12T23:44:23Z`）倒计时推进至 **`1,056,120 s`（`12d 5h 22m`）**，4 座 Megapool 余额稳态维持 `16.782778 ETH`（`early_pre_window_activity_count = 0`）。

### C. Proof 3：Wave 56 28 产物 / 37 键雷达与 FastAPI 6/6 原始+重签语义双组篡改核验（`115df0ef…`，`0 RPC`）

- 雷达输出 `opportunity-radar-wave56-28artifacts-elwatch-20270101`（`radar_report_sha256 = 115df0efd211374206f9bde73e285de114bb88920b4835acda43e8cd8aea92de`，清单扩展至 **`37` 项**，第 28 项 `reth_saturn_el_balance_watch_sha256 = bafe35910ba9…`）：
  - FastAPI 全部 **6/6** `/api/v1/radar/*` 路由返回 HTTP `200`；
  - 对第 28 类执行层联查产物执行未重签原始篡改（`el_watch_verdict`）与重签 `radar_report_sha256` 语义篡改（`deposit_pool_balance_wei`），均触发全部 **6/6** 路由 fail-closed 返回 HTTP `503`。

## 3. 本地全量与安全验收结果（`6392aa9`）

| 验收项目 | 结果 |
| --- | --- |
| `make check`（含 Release Rust 动态库 + Solidity + Ruff + Mypy + Pytest + 前端） | **通过**（Python **11,334** 通过 / 21 项沙箱 Unix 套接字跳过 / **138** 子测试、Foundry **286** 合约测试、Rust **149** 测试、前端 **12** 本地模块，仅保留 10 条既有 `os.fork()` 弃用提示） |
| `make contract-security-check`（Slither `--fail-pedantic`） | **0 告警**（115 合约 / 94 检测器） |
| `make security-check`（`pip-audit` + `bandit --ignore-nosec` + `check_secrets`） | **0 漏洞 / 0 问题**（**344,907 LOC**）/ 密钥门禁通过 |
| `make live-deployment-check profit-deployment-check` | **通过**（`execution_eligible: false`） |
| GitHub Actions CI ([`53015643816`](https://github.com/vimday/oasis-agent/actions/runs/53015643816)) | **首次推送 4/4 全绿**（连续 **30 个 Wave 27–56** 全绿！） |

## 4. 下一步安全推进建议（Wave 57 · 29 产物 / 38 键联合巡检雷达、影子编排器接入 `3,300 gas/tick` 校准参数与 `16.34 ETH` 存款池现实规模对拍）

1. 待 PR #24 文档检查全绿后复核并合入 `main`。
2. **Wave 57 三线推进（严格保持 `execution_eligible: false`、`release_permitted: false` 及原直连 5 bps 门禁隔离）**：
   - **路线 1 — 将 `oasis.reth-saturn-joint-watch.v1` 接入第 29 类封签雷达产物（`37 -> 38` 清单键）与纯 DOM 时间序列面板**：直接可视化 7 级 CL+EL 联合严重度、滚动序列号与每拍增量；
   - **路线 2 — 将可选 `--ekubo-per-crossed-tick-gas` / `--wsteth-per-crossed-tick-gas`（默认 `0`）透传至单块影子捆绑编排器与多块漂移观察器**：使生产级 `run_reth_dual_deep_2tx_shadow` 与 `run_reth_dual_deep_2tx_shadow_monitor` 可一键启用 `3,300 gas/tick` 单例校准，并联动最新头部块 Docker Osaka EVM 复验 `< 0.005 bps` 闭环；
   - **路线 3 — 现实规模 `16.34 ETH` 实时存款池单笔 vs 双深池 `2-tx` 盈亏边界核验**：针对当前主网实际滞留的 `16.34 ETH`（约 `13.86 rETH`）存款池流动性，在 Aleph 上以 `USD 0` 实测单笔直烧 vs `2-tx` 拆单的盈亏临界 `baseFee` 与最优路由选择（严格影子观测，零签名、零广播）。
