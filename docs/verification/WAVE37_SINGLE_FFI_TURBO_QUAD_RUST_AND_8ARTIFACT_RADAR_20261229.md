# Wave 37 · PR #4 主干合入、`0.33 ms` 单次 FFI Turbo、Quad-Rust 实时主网 1-FFI vs 5-FFI 实测与 8 产物雷达

- 日期：2026-12-29
- 主干合入记录：PR [#4](https://github.com/vimday/oasis-agent/pull/4)（Wave 36，经对照 [REVIEW.md](../../REVIEW.md) 自审 P0/P1/P2 = 0，文档 CI [`52536411532`](https://github.com/vimday/oasis-agent/actions/runs/52536411532) 4/4 全绿）已合入 `origin/main`（合并提交 `9d29b27`）。
- 本轮分支：`wave37/single-ffi-turbo-live-shadow-and-8artifact-radar`（基于合并后的 `origin/main` `9d29b27`；未改动本地主工作区并行未提交变更）
- 核心代码提交：
  - `618207a` — `feat(reth,shadow): wire opt-in single-FFI joint-block Rust shadow mode and replay`
  - `3ceaa9f` — `feat(radar,console): add 8th sealed campaign closeout artifact and Single-FFI joint_block parity telemetry`
  - `fbfbb58` — `perf(fastpath): turbo compact wire and fused decoder for reth_joint_block`
- GitHub Actions CI：[`52552650397`](https://github.com/vimday/oasis-agent/actions/runs/52552650397)（`fbfbb58`，**4/4 全绿**，连续 **11 个 Wave 27–37 首次推送 4/4 全绿**：`Rust fastpath kernel` `48s`、`Profit-engine deployment confinement` `1m42s`、`Solidity hook` `1m58s`、`Python safety and accounting` `19m55s`）
- 权限与资金边界：**`execution_eligible: false`、`release_permitted: false`、`promotion_evaluated: false`、`counts_toward_direct_5bps_gate: false`**。本轮未部署合约、未签名广播主网交易、未产生付费 RPC 支出（`rpc_cost_usd = 0`），原直连三池静态 **5 bps** 验收门禁严格未变。

## 1. 工程升级清单（三路零冲突并行交付）

### A. Single-FFI 统一联合主网块内核接入实时主网影子与离线回放（`618207a`）

- [run_reth_joint_arbiter_shadow.py](../../scripts/run_reth_joint_arbiter_shadow.py)、[replay_reth_joint_arbiter.py](../../scripts/replay_reth_joint_arbiter.py) 与 [test_reth_joint_arbiter_shadow.py](../../tests/unit/test_reth_joint_arbiter_shadow.py)：
  - 新增 opt-in `--rust-joint-block-mode {off,shadow}`（缺省 `off` 保持与 Wave 30–35 逐字节兼容），将 Wave 36 的 `FastpathBridge.evaluate_reth_joint_block` 直接接入实时 `Multicall3` 同块联合观测器与离线原字节回放器。
  - 在全部 4 种 Rust 影子模式（`direct` / `two_hop` / `arbiter` / `joint_block`，即 **Quad-Rust**）同时开启时共享单一懒加载 `FastpathBridge`，并完整透传 `--lifecycle-model-json` 的 `pool_lifecycle_adjustments`。
  - 严格保留 fail-closed 退出语义：诚实记录 Rust/Python 差分不匹配返回退出码 `3`，证据或 SHA-256 篡改返回退出码 `2`。

### B. `reth_joint_block` Turbo 紧凑线协议与融合零闭包解码器（`fbfbb58`）

- [reth_joint_block.rs](../../crates/oasis-core/src/reth_joint_block.rs)、[bridge.py](../../src/oasis_agent/fastpath/bridge.py) 与 [test_rust_reth_joint_block_parity.py](../../tests/unit/test_rust_reth_joint_block_parity.py)（13 组套件）：
  - 优化单次 FFI 紧凑线协议与融合零闭包 Python 解码路径，在保持全部纯受检整数校验、0 wei 精度与 `decision_sha256` 逐位一致前提下，将单块回传线负载从 **`20,112 B` 压降至 `11,566 B`（`-42.5%`）**。
  - **发布版单次 FFI 全链路延迟实测（3 直连池 + 19 档两跳 + 轻库存 + 4 档压力 + 3 组临界点 + 全套 SHA-256 封签）**：
    - **Mac 本机**：`py_enc 0.0224 ms` / **`ffi 0.0979 ms`（首次突破亚百微秒 `97.9 us`）** / `py_dec 0.2043 ms`，**`total_p50 = 0.3341 ms`、`total_p95 = 0.4372 ms`**，对比 Python `9.3910 ms` 提速 **`28.11×`**（独立静默实测 `0.3241 ms` / **`29.20×`**，较 Wave 36 `0.4896 ms` 再降 `-31.8%`~`-33.8%`）；
    - **Aleph Intel i7-13700**：`py_enc 0.0251 ms` / **`ffi 0.1040 ms`（`104.0 us`）** / `py_dec 0.2042 ms`，**`total_p50 = 0.3272 ms`、`total_p95 = 0.3898 ms`**，对比 Python `7.5719 ms` 提速 **`23.14×`**（较 Wave 36 `0.5003 ms` 再降 **`-34.6%`**）。

### C. 8 产物封签雷达与 Single-FFI `joint_block` 差分遥测（`3ceaa9f`）

- [run_opportunity_radar.py](../../scripts/run_opportunity_radar.py)、[routers_radar.py](../../src/oasis_agent/server/routers_radar.py)、[radar.js](../../src/oasis_agent/server/static/radar.js) 及 3 套单测（[test_opportunity_radar.py](../../tests/unit/test_opportunity_radar.py)、[test_server_radar_api.py](../../tests/unit/test_server_radar_api.py)、[test_console_radar.py](../../tests/unit/test_console_radar.py)）：
  - 雷达 CLI、只读 API 与静态控制台升级至 **8 类可选主网自哈希研究产物**：新增 `--reth-campaign-closeout-json`（`oasis.reth-campaign-closeout.v1`），在 `evidence_manifest.json` 中记录 `reth_campaign_closeout_sha256` 并在全部 6 条 `/api/v1/radar/*` 路由中实施篡改即拒绝（HTTP `503`）。
  - 端到端透出 `reth_route_arbiter.rust_parity.joint_block`（中位耗时、总提速比、90 池 / 570 档 / 120 压力 / 90 临界点零差统计），与既有 `direct` / `two_hop` / `arbiter` / `opportunity_lifecycle` 组成 **5/5 Rust 差分核全景监控**；前端 [radar.js](../../src/oasis_agent/server/static/radar.js) 保持 `0` 处 `innerHTML` 纯 DOM 构建。

## 2. Aleph 三项真实主网与全栈实测结果（全部 `rpc_cost_usd = 0`）

### A. Turbo 单次 FFI 内核 Aleph Intel i7-13700 实测（零 RPC）

- Aleph Linux x86_64 实测 Rust **123/123** 全通过，`test_rust_reth_joint_block_parity.py` **13/13** 全通过（`1.00s`）：纯 Rust FFI **`104.0 us`**、端到端 **`p50 = 0.3272 ms`、`p95 = 0.3898 ms`**、较 Python（`7.5719 ms`）提速 **`23.14×`**。

### B. 30 块真实以太坊主网 Quad-Rust 同块实测：`1-FFI` vs `5-FFI` vs `Python`（`197` 次免费 PublicNode 请求）

- 区块范围：`26,736,876..26,736,905`（`--confirmations 1`，挂载 455 块生命周期模型 `594176f6…`，同时开启全部 4 项 Rust 影子校验）。
- 产物：`reth-quad-rust-1ffi-vs-5ffi-wave37-30blk-20261229`（`plan_sha256 = 35e19ca1…`、`shadow_report_sha256 = 011f624c…`、`verified_replay_sha256 = 32ac002f…`、`blocks_verified = 30/30`、`zero_wei_replay_verified = true`、`fault = null`、`route_win_counts: direct_single = 30`、`self_bid_collisions_admitted = 0`）。
- **同一 30 个真实主网块实盘耗时对照（全部 4 路 Rust 差分均为 `0` 误差）**：

| 评估路径 | 单块中位耗时 | 30 块累计耗时 | 相对 Python 提速 | 差分核验范围 |
| --- | --- | --- | --- | --- |
| 纯 Python 基线 | `6,036 us`（直连 `74` + 两跳 `5,506` + 仲裁 `435`） | `191,455 us` | `1.00×` | 基准实现 |
| Wave 35 拆分 5 次独立 FFI | `642 us`（直连 `123` + 两跳 `297` + 仲裁 `222`） | `20,941 us` | `9.14×`（总计） | `90/90` 池 0 wei + `570/570` 档 0 wei + `30/120/90` `decision_sha256` 一致 |
| **Wave 37 合并 1 次 Single-FFI（`joint_block`）** | **`390 us`** | **`12,704 us`** | **`15.48×`（中位） / `15.07×`（总计）** | **`90/90` 直连 + `570/570` 两跳 + `30` 主决策 + `120` 压力 + `90` 临界点 `0` 误差** |

- **关键架构实证**：在 3 池直连 CL 这种超轻量计算上，拆成 3 次独立 C-ABI 调用的 FFI 边界开销（`123 us`）反而高于纯 Python（`74 us`）；合并为 **1 次 Single-FFI 跨边界调用**后，真实主网实盘端到端延迟较 5 次独立 FFI 骤降 **`-39.3%`**（中位 `642 us -> 390 us`、总计 `20,941 us -> 12,704 us`），验证了「粗粒度单次 FFI 跨边界 + 零中间 JSON」的工程收益。

### C. 8 产物 Wave 37 雷达端到端 + FastAPI 6/6 路由实测 & 7 天战役进度（零 RPC）

- 产物：`opportunity-radar-wave37-8artifacts-20261229`（`radar_report_sha256 = 431bb537…`，`evidence_manifest.json` 共 **14 项 SHA-256 哈希**全部绑定验证）。
- FastAPI 只读控制台 **6/6** `/api/v1/radar/*` 路由实测返回 HTTP `200`：
  - **5/5 Rust 差分核全绿 `0` 误差**：`reth_route_arbiter.rust_parity.all_matched = true`（`direct` + `two_hop` + `arbiter` + `joint_block` 全部 `total_mismatches = 0`）且 `opportunity_lifecycle.rust_parity.exact_model_sha256_matched = true`（`594176f6…`）；
  - `reth_campaign_closeout.available = true`（`362b2376…`，`completion_bps = 9047`，`beats_mainnet_min = true`）。
- Aleph 7 天连续主网战役 `PID 17609` 稳定运行 `5-22:23:40`，已推进至 **`77 / 84` 轮（`91.67%`）**，距离满 7.00 天整窗仅余 7 轮（约 13 小时），全程未受干扰。

## 3. 本地全量与安全验收结果（`fbfbb58`）

| 验收项目 | 结果 |
| --- | --- |
| `CARGO_NET_OFFLINE=true make rust-check` | **通过**（`cargo fmt`、`clippy -D warnings` 0 告警、**123/123** 单元测试通过，Mac + Aleph Linux x86_64 双平台通过） |
| Wave 37 聚焦回归 pytest | **588 passed**（`27.11s`） |
| `make check`（Solidity + Ruff + Mypy + Pytest + 前端） | **通过**（Foundry **227** 合约测试、Python **9,731** 测试 + **138** 子测试、前端 **12** 本地模块链接全通过，仅保留 10 条既有 `os.fork()` 弃用提示） |
| Wave 37 10 个 Python 文件 `mypy --strict --explicit-package-bases` | **0 错误** |
| `make contract-security-check`（Slither `--fail-pedantic`） | **0 告警**（115 合约 / 94 检测器） |
| `make security-check`（`pip-audit` + `bandit --ignore-nosec` + `check_secrets`） | **0 漏洞 / 0 问题**（**256,025 LOC**）/ 密钥门禁通过 |
| `make live-deployment-check profit-deployment-check` | **通过**（`execution_eligible: false`） |
| GitHub Actions CI (`52552650397`) | **4/4 全绿**（连续 11 个 Wave 27–37 首次推送 4/4 全绿） |

## 4. 下一步安全推进建议

1. 待 PR #5 文档 CI 全绿后合入 `main`。
2. 待 Aleph `PID 17609` 跑满 **84 / 84 轮 7.00 天整窗**（尚余 7 轮 / 约 13 小时）后，运行 `analyze_reth_campaign_attribution.py` 与 `build_reth_campaign_closeout.py` 一键封存 **7.00 天完整结项报告**并刷新 8 产物雷达；同时可继续推进主网前向 2-hop / direct 自然成交覆盖与单次 FFI 零分配内核微调，全链路严格保持 `execution_eligible: false`、`release_permitted: false` 及原直连 5 bps 验收门禁隔离不变。
