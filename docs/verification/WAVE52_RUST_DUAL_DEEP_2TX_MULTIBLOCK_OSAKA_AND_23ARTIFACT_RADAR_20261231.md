# Wave 52 · PR #19 主干合入、编译态单 FFI Rust 双深池 `2-tx` 核（`58.76×` / 0 wei 对齐）、跨 999 块 4 座真实主网块 60/60 单元 `100%` 胜出实链回放与 23 产物 / 32 键日历雷达

- 日期：2026-12-31
- 主干合入记录：PR [#19](https://github.com/vimday/oasis-agent/pull/19)（Wave 51，代码 CI [`52913537045`](https://github.com/vimday/oasis-agent/actions/runs/52913537045) 4/4 全绿、PR 检查 8/8 全绿）已合入 `origin/main`（合并提交 `c85c70a`）。
- 本轮分支：`wave52/rust-dual-deep-2tx-arbiter-23artifact-radar-and-multiblock-replay`（基于合并后的 `origin/main` `c85c70a`；未改动本地主工作区并行未提交变更）
- 核心代码提交：
  - `43e91ec` — `feat(reth): add multi-block 2-tx Osaka replay aggregator, composable CLI, and tamper-matrix tests`
  - `01862a7` — `feat(reth,radar): wire 22nd wstETH snapshot & 23rd Saturn unlock calendar artifacts`
  - `f6ecd6b` — `feat(rust,reth): add single-FFI dual-deep 2-tx whale split kernel and plan arbitrator`
- GitHub Actions CI：[`52937848532`](https://github.com/vimday/oasis-agent/actions/runs/52937848532)（`f6ecd6b`，**首次推送 4/4 全绿**，连续 **26 个 Wave 27–52 全绿通关**：`Rust fastpath kernel` `1m8s`、`Solidity hook` `2m10s`、`Profit-engine deployment confinement` `2m29s`、`Python safety and accounting` `18m27s`）
- 权限与资金边界：**`execution_eligible: false`、`release_permitted: false`、`promotion_evaluated: false`、`counts_toward_direct_5bps_gate: false`**。本轮未修改合约字节码、未部署合约、未签名广播主网交易、未产生付费 RPC 支出（`rpc_cost_usd_micros = 0`），原直连三池静态 **5 bps** 验收门禁严格未变。

## 1. 工程升级清单（三路零冲突并行交付）

### A. 编译态单 FFI 纯整数 Rust 无共享池双深池 `2-tx` 拆分核与防自竞价计划仲裁器（`f6ecd6b`）

- 新增 [reth_dual_deep_2tx.rs](../../crates/oasis-core/src/reth_dual_deep_2tx.rs) 并接线 [lib.rs](../../crates/oasis-core/src/lib.rs)、[ffi.rs](../../crates/oasis-core/src/ffi.rs)、[bridge.py](../../src/oasis_agent/fastpath/bridge.py)、[reth_dual_deep_whale.py](../../src/oasis_agent/fastpath/reth_dual_deep_whale.py) 与 [test_rust_reth_dual_deep_2tx_parity.py](../../tests/unit/test_rust_reth_dual_deep_2tx_parity.py)（Rust **146/146** 通过、`#![forbid(unsafe_code)]`、Clippy `-D warnings` 0 告警；Python 42 关联测试全过、`mypy --strict` 0 错）：
  - 注册单次 FFI 入口 `oasis_evaluate_reth_dual_deep_2tx_json`（schema `oasis.rust-reth-dual-deep-2tx.v1`，`#[serde(deny_unknown_fields)]`），在 Rust 内存内直接复用 `cl_multitick::quote_pool_multitick_exact_out` 与 `wsteth_two_hop::evaluate_wsteth_two_hop` 配合按规模 `HashMap<U256, ...>` 缓存及 32 规模锁步预热，完成全整数 2D 网格 + 边际注水 + 128 轮坐标微调 + 规范 `result_sha256` 封签，与 Python `analyze_dual_deep_whale_splits`（`explicit_pool_snapshot` 模式）达成 **100% 0 wei 逐比特对齐**；
  - 新增 `evaluate_dual_deep_whale_splits_rust` 与防自竞价仲裁器 `select_single_vs_dual_deep_2tx_plan`（schema `oasis.reth-dual-deep-2tx-plan.v1`）：仅当 `dual_deep_sequential_2tx` **严格超越**内部单池与可选外部单笔在位策略（如 `light_inventory`）时才升级为 2-tx 组合，0 wei 平局严格保留原单笔在位计划。

### B. 跨区块主网 Osaka `2-tx` 实链稳定性聚合器与三模回放 CLI（`43e91ec`）

- 新增 [reth_dual_deep_multiblock.py](../../src/oasis_agent/fastpath/reth_dual_deep_multiblock.py)、[run_reth_dual_deep_multiblock_replay.py](../../scripts/run_reth_dual_deep_multiblock_replay.py) 与 [test_reth_dual_deep_multiblock.py](../../tests/unit/test_reth_dual_deep_multiblock.py)（schema `oasis.reth-dual-deep-multiblock-replay.v1`，**14/14** 新测含 27 项篡改矩阵、28/28 关联测试通过，`mypy --strict` 0 错，纯整数 0 浮点/0 `assert`）：
  - 支持组合 `--existing-drill-json`（零 RPC 离线整合历史封签实链演练）、`--fork-blocks`（固定多块实链）与 `--live-sample-offsets`（单次严格 HTTPS `eth_blockNumber` 零重试解析公共节点最新窗口多块），在启动任何 Anvil 容器前 fail-closed 拦截重复区块、网格错配、覆盖或符号链接，输出跨区块胜率、精确整数中位数/极值/尾部收益、Gas 分布、反事实 `1-tx` 省 Gas 上界与 `architectural_verdict`。

### C. 第 22 / 23 类封签产物接入 Opportunity Radar、FastAPI 6/6 与纯 DOM 控制台（`01862a7`）

- 升级 [run_opportunity_radar.py](../../scripts/run_opportunity_radar.py)、[routers_radar.py](../../src/oasis_agent/server/routers_radar.py)、[radar.js](../../src/oasis_agent/server/static/radar.js) 及三套测试（**1,135/1,135** 通过，12 模块 0 `innerHTML`）：
  - 接入第 **22** 类 `--reth-wsteth-pools-snapshot-json`（`reth_wsteth_pools_snapshot` + `reth_wsteth_pools_snapshot_sha256`）与第 **23** 类 `--reth-saturn-unlock-calendar-json`（`reth_saturn_unlock_calendar` + `reth_saturn_unlock_calendar_sha256`），清单扩展至 **32 项**；在服务端与前端均实施结构+语义双向 fail-closed 校验与陈旧 DOM 清除，并在控制台只读展示 `wstETH` 多 Tick 深度与 Saturn-1 六态解锁日历卡片。

## 2. Aleph 三项真实以太坊主网实证与跨制度核验（全部 `USD 0`）

### A. Proof 1：Aleph i7-13700 原生 Release Rust 双深池 `2-tx` 核真实主网块 `26,748,313` 零误差基准与仲裁（`0 RPC`，25 轮中位数）

- 直接输入 Wave 51 实采的同一主网块 `26,748,313` 真实多 Tick 快照（`Ekubo ETH/rETH` 32 槽 `baf107de…` + `wstETH` 两跳 30 初始化 tick `ed04cc5a…` + Wave 49 Osaka Gas `b3fe6fbf…`），`verify_python_parity=True` 全 30 单元达成 **0 wei 逐比特对齐**（`result_sha256 = 672c72066edd…`）：

| 基准场景（主网块 `26,748,313` 全三池真实多 Tick） | Python 中位耗时 | **Rust E2E 中位** | **纯 Rust C-FFI 中位** | **加速比（E2E / FFI）** | 逐比特 0 wei 对齐 |
| --- | ---: | ---: | ---: | ---: | --- |
| **单块实时 (`1 cell`, `72 ETH @ 0.05 Gwei`)** | `71.263 ms` | **`4.776 ms`** | **`1.796 ms`** | `14.92×` / **`39.68×`** | **True (`dedd088d…`)** |
| **全 30 单元矩阵 (`6 surges × 5 baseFees`)** | `361.216 ms` | **`12.953 ms`** | **`6.147 ms`** | **`27.89×`** / **`58.76×`** | **True (`672c7206…`)** |

- **防自竞价计划仲裁验证**：`72 ETH @ 0.05 Gwei` 对阵单池在位 `1.205629 ETH` 时严格胜出并选择 `dual_deep_sequential_2tx`（`tx_count = 2`、净利 `1.296481 ETH`、净增 `+0.090851 ETH`、`29.55% / 70.45%`、`dual_2tx_strictly_dominates_incumbent`）；在精确 `0 wei` 平局测试中严格保留原单笔在位策略（`tx_count = 1`、`single_tx_incumbent_tie_preserved`）。

### B. Proof 2：跨 `999` 块（~3.3 小时）4 座真实主网块 `60/60` 单元未改字节码 Osaka `2-tx` 实链回放（`8c6004a4…`，`USD 0`）

- 组合 Wave 51 实链块 `26,748,313`（`3f11aef9…`）+ 3 座实时主网窗口新块（`26,749,254` `3dcea480…`、`26,749,284` `8b2115fa…`、`26,749,312` `7a41c6d6…`），覆盖两个独立 `rETH` 汇率与流动性制度（`1.178845 -> 1.178915`），全部 **`4/4` 块、`12/12` 涌入档、`60/60` 单元（`100.00%` / `10,000 bps`）均由零改字节码 `dual_deep_sequential_2tx` 胜出且全部不变量 `100% True`**：

| 真实主网区块 | 区块哈希 | `rETH` 汇率 | 2-tx 胜出 | 最小超额收益 (`24 ETH @ 2 Gwei`) | 最大超额收益 (`72 ETH @ 0.05 Gwei`) | `2-tx` 实测 Gas 区间 | 反事实 `1-tx` 最大省 Gas |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `26,748,313` | `0x317909db6a…` | `1.178845` | **`15/15`** | `+0.026782 ETH` | `+0.090852 ETH` | `511,452..548,391` | `0.000306 ETH` |
| `26,749,254` | `0x6a9e3355e4…` | `1.178915` | **`15/15`** | **`+0.016396 ETH`** | **`+0.138861 ETH`** | `526,990..564,045` | **`0.000338 ETH`** |
| `26,749,284` | `0x4b5d1b56ea…` | `1.178915` | **`15/15`** | `+0.016946 ETH` | `+0.137147 ETH` | `526,978..563,196` | `0.000336 ETH` |
| `26,749,312` | `0x27a260b1f5…` | `1.178915` | **`15/15`** | `+0.017038 ETH` | `+0.136866 ETH` | `526,990..563,196` | `0.000336 ETH` |

- **跨制度分布与架构裁决**：
  - 全部 60 单元中**最差尾部收益仍为正 `+0.016396 ETH`**，中位超额收益随规模线性放大：`24 ETH` **`+0.017579 ETH`**（`0.05 Gwei`）/ `48 ETH` **`+0.094998 ETH`** / `72 ETH` **`+0.137007 ETH`**（最佳 **`+0.138861 ETH`**）；
  - 拆单比例随两池相对流动性自适应漂移（`24 ETH` Ekubo 占比 `46.16% -> 64.21%`，`72 ETH` `29.51% -> 36.43%`），`2-tx` 合并 Gas 中位数 **`542,458`**（范围 `511,452..564,045`）；
  - 跨 4 块反事实 `1-tx` 省 Gas 上界仅 **`0.000338 ETH`**（`< 0.001000 ETH` 门槛，不足实际 `2-tx` 增益的 `0.25%`），跨区块裁决维持 **`preserve_eip170_use_2tx`**。

### C. Proof 3：Wave 52 23 产物 / 32 键雷达与 FastAPI 6/6 四组原始+语义篡改核验（`6af93728…`，`0 RPC`）

- 雷达输出 `opportunity-radar-wave52-23artifacts-cal-20261231`（`radar_report_sha256 = 6af93728863b0feabe4466c43200add11841fb4851c4d948d29c3e979f62fcd2`，清单扩展至 **`32` 项**，含第 22 项 `reth_wsteth_pools_snapshot_sha256 = ed04cc5a…` 与第 23 项 `reth_saturn_unlock_calendar_sha256 = fd87546a…`）：
  - FastAPI 全部 **6/6** `/api/v1/radar/*` 路由返回 HTTP `200`，`/api/v1/radar/reth-burn` 完整透出第 22 与第 23 节；
  - 分别对第 22（`total_univ4_ticks_fetched -> 999`）与第 23（`global_alert_level -> unlocked_shadow_trigger`）执行**未重签原始篡改**与**重签 `radar_report_sha256` 语义篡改**共 4 组测试，均触发全部 **6/6** 路由 fail-closed 返回 HTTP `503`。

## 3. 本地全量与安全验收结果（`f6ecd6b`）

| 验收项目 | 结果 |
| --- | --- |
| `make check`（含 Release Rust 动态库 + Solidity + Ruff + Mypy + Pytest + 前端） | **通过**（Python **10,879** 通过 / 21 项沙箱 Unix 套接字跳过 / **138** 子测试、Foundry **286** 合约测试、Rust **146** 测试、前端 **12** 本地模块，仅保留 10 条既有 `os.fork()` 弃用提示） |
| Wave 52 核心 Python 文件 `mypy --strict --explicit-package-bases` | **0 错误** |
| `cargo clippy --all-targets -- -D warnings` & `cargo fmt --check` | **0 告警 / 通过** |
| `make contract-security-check`（Slither `--fail-pedantic`） | **0 告警**（115 合约 / 94 检测器） |
| `make security-check`（`pip-audit` + `bandit --ignore-nosec` + `check_secrets`） | **0 漏洞 / 0 问题**（**325,508 LOC**）/ 密钥门禁通过 |
| `make live-deployment-check profit-deployment-check` | **通过**（`execution_eligible: false`） |
| GitHub Actions CI ([`52937848532`](https://github.com/vimday/oasis-agent/actions/runs/52937848532)) | **首次推送 4/4 全绿**（连续 **26 个 Wave 27–52** 全绿） |

## 4. 下一步安全推进建议（Wave 53 · 多块实链跨制度雷达集成、只读 `2-tx` 实时影子编排闭环与 Saturn-1 周期自巡检）

1. 待 PR #20 文档检查全绿后复核并合入 `main`。
2. **Wave 53 三线推进（严格保持 `execution_eligible: false`、`release_permitted: false` 及原直连 5 bps 门禁隔离）**：
   - **路线 1 — 单块全链路只读影子编排器（同块 8 次免费 `Multicall3` 实采 → Rust `1.8 ms` `2-tx` 实时决策 → 100 B + 164 B 紧凑 Calldata 影子封签与防自竞价记账）**：将 `probe_reth_cl_tick_bitmaps` + `probe_reth_wsteth_pools_snapshot` + 编译态 Rust `select_single_vs_dual_deep_2tx_plan` + `reth_arbiter_pbs` 串成端到端单块只读影子流水线，并在 Aleph 上实测从拉取主网状态到生成已校验 `2-tx` 捆绑（零签名/零广播）的端到端毫秒预算与离线-EVM 一致性；
   - **路线 2 — 将 `oasis.reth-dual-deep-multiblock-replay.v1` 接入第 24 类封签雷达产物及只读控制台**：在雷达页直观呈现跨区块 `2-tx` 胜率、最差尾部收益、实测 Gas 分位数与 `preserve_eip170_use_2tx` 架构裁决；
   - **路线 3 — 编译态 Rust `reth_dual_deep_2tx` 预解析池缓存与批量单块优化**：对 `reth_dual_deep_2tx.rs` 引入与 Wave 50 `PreparedDirectPool` 同款的池结构预解析与定长栈缓存，将单块 `72 ETH` 纯 Rust FFI 从 `1.796 ms` 进一步压入 **`< 0.5 ms`**。
