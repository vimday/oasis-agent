# Wave 32 · Rust `0.13 ms` 路线仲裁内核、六产物只读雷达控制台与 180 块清洁主网归档

- 日期：2026-12-29
- 分支：`wave32/lifecycle-radar-rust-arbiter-and-clean-180blk`（基于 Wave 31 绿线 `d853ec1`，Wave 31 文档 CI [`52468772740`](https://github.com/vimday/oasis-agent/actions/runs/52468772740) 已 4/4 全绿；未改动 `main` 与主工作区并行未提交变更）
- 核心代码提交：
  - `71f9d14` — `feat(radar): integrate opportunity_lifecycle E2E across CLI, API, and console`
  - `abde5c4` — `feat(fastpath): wire opt-in lifecycle EV arbitration and burn receipt capture into joint arbiter shadow & replay`
  - `84d801c` — `feat(fastpath): add checked-integer Rust rETH route arbiter, crossover, and anti-self-bid kernel`
- GitHub Actions CI：[`52474814922`](https://github.com/vimday/oasis-agent/actions/runs/52474814922)（`84d801c`，**4/4 全绿**：`Rust fastpath kernel` `53s`、`Solidity hook` `1m51s`、`Profit-engine deployment confinement` `2m0s`、`Python safety and accounting` `14m0s`）
- 权限与资金边界：**`execution_eligible: false`、`release_permitted: false`、`promotion_evaluated: false`、`counts_toward_direct_5bps_gate: false`**。本轮未部署合约、未签名广播主网交易、未产生付费 RPC 支出（`rpc_cost_usd = 0`），原直连三池静态 **5 bps** 验收门禁严格未变。

## 1. 工程升级清单（三路零冲突并行交付）

### A. Rust 纯受检整数路线仲裁、Base-Fee 临界点与双向防自竞价内核（`84d801c`）

- 新增 [reth_arbiter.rs](../../crates/oasis-core/src/reth_arbiter.rs)（`oasis.rust-reth-arbiter-eval.v1` + 紧凑线协议 `oasis.rust-reth-arbiter-eval.compact.v1`），注册于 [lib.rs](../../crates/oasis-core/src/lib.rs) 与 C-ABI [ffi.rs](../../crates/oasis-core/src/ffi.rs)（`oasis_arbitrate_reth_burn_json`），并在 [bridge.py](../../src/oasis_agent/fastpath/bridge.py) 接入 `FastpathBridge.arbitrate_reth_burn`：
  - 全链路采用受检 `U256`/`U512`/`SignedU512`/`ExactRational`（Stein 二进制 GCD 约分，零浮点、零 `panic`、`#[serde(deny_unknown_fields)]`），单次 FFI 同步完成四类路径仲裁、多档 `stress_base_fees_wei` 扫频、全部路线族精确临界点 `compute_base_fee_crossover_wei`、规范 JSON `decision_sha256` 封签及双向 `AntiSelfBidLedger` 无状态审计。
  - [test_rust_reth_arbiter_parity.py](../../tests/unit/test_rust_reth_arbiter_parity.py)（7 组套件）验证与 Python [reth_burn_arbiter.py](../../src/oasis_agent/fastpath/reth_burn_arbiter.py) 在 0 wei 数值、精确负 `Fraction` 向下取整、`> u128` 宽整数、19 步 `AntiSelfBidLedger` 回放及 **`decision_sha256` 封签**上全部逐位一致（Rust 单元总测增至 **96/96**）。
- **发布版单次 FFI 延迟实测（4 路线仲裁 + 4 档压力扫频 + 6 组临界点）**：
  - Mac 本机：**`p50 = 0.1467 ms`、`p95 = 0.1717 ms`**（`py_enc 0.0101 / ffi 0.0597 / py_dec 0.0763 ms`）。
  - **Aleph Intel i7-13700**：**`p50 = 0.1318 ms`、`p95 = 0.1553 ms`**（`py_enc 0.0091 /` **`ffi 0.0489 ms`** `/ py_dec 0.0732 ms`）。与 Wave 30 的 `wsteth_two_hop`（`51 us` FFI）合计，整套 Rust 报价 + 仲裁纯 FFI 耗时仅 **`~100 us`（`0.10 ms`）**。

### B. 六类主网研究产物全链路接入只读机会雷达、FastAPI 与控制台（`71f9d14`）

- [run_opportunity_radar.py](../../scripts/run_opportunity_radar.py)：新增 fail-closed `--opportunity-lifecycle-json`，严格校验 `report_sha256` 与 `verify_lifecycle_model_seal`（`model_sha256`）、零浮点、非授权与直连 5 bps 隔离标记，写入 `report["opportunity_lifecycle"]` 与 `manifest["opportunity_lifecycle_sha256"]`。
- [routers_radar.py](../../src/oasis_agent/server/routers_radar.py) 与 [radar.js](../../src/oasis_agent/server/static/radar.js)：在 `/api/v1/radar/summary`、`/api/v1/radar/engines`、`/api/v1/radar/reth-burn` 与前端只读控制台落地 `opportunity_lifecycle` 的 fail-closed 交叉校验（任何损坏/哈希不匹配均在全部 6 条雷达路由返回 HTTP 503 并清空旧视图）与 XSS 安全表格渲染（跨 4 套件 **273/273** 通过，`scripts.check_dashboard` 12 模块通过）。

### C. 同块联合观测器接入生命周期 EV 校准与销毁收据采集（`abde5c4`）

- [run_reth_joint_arbiter_shadow.py](../../scripts/run_reth_joint_arbiter_shadow.py) 与 [replay_reth_joint_arbiter.py](../../scripts/replay_reth_joint_arbiter.py)：新增 opt-in `--lifecycle-model-json`（绑定 `lifecycle_model_sha256` 至 `plan.json` 并在每块同步产出原始 vs 生命周期校准决策与翻转统计，离线回放零额外参数即可原字节 0-wei 重算验证）与 opt-in `--capture-burn-receipts`（每块预算预留 `TokensBurned` `eth_getLogs` + `eth_getTransactionReceipt`，离线重验路由分类与守恒；默认缺省 100% 与 Wave 30 逐字节兼容）。
- 回归覆盖：[test_reth_joint_arbiter_shadow.py](../../tests/unit/test_reth_joint_arbiter_shadow.py)（27/27 通过，联合 `test_opportunity_lifecycle.py` 65/65 通过）。

## 2. Aleph 真实主网与全栈实测结果（全部 `rpc_cost_usd = 0`）

### A. 180 块 `--confirmations 1` 清洁可复验主网长窗归档（`26,734,345..26,734,524`）

- 产物：`reth-wsteth-natural-conf1-wave32-180blk-clean-20261229/shadow_report.json`（`report_sha256 = 63576bbf…`）与离线零 RPC 核验 `…-verified-20261229.json`（`report_sha256 = cf1b3d79…`）。
- **零故障满额收官**：`blocks_verified = 180/180`、`fault = null`、`requests_used = 1,358 / 1,750`（耗时 `35m51s`），捕获 `6` 笔销毁收据（`5` `inventory_only`、`1` `direct_eth_reth`）与 `1` 笔真实 `UniV4 0xf24af07c` Swap（`reverse_v4_swaps: 1`，验证端到端真实 `eth_getLogs` 解码与反向过滤）。
- **离线验证 Rust Turbo 0-wei 差分**：`180/180` 块、**`3,420/3,420` 档 0 wei 精确一致**，中位耗时 Python `7,341 us` -> **Rust `353 us`（`20.80×` 实盘中位提速）**。
- **因果时序诚实边界**：在 `--confirmations 1` 下，父块 `H` 于 `H+1` 出块后观测，离线回放器严格标记 `late_quote_pairs = 179`、`timely_publication_confirmed_pairs = 0`，绝不误计为子块前及时发布（事前及时发布严格归属 `--confirmations 0`）。

### B. 345 块清洁真实主网生命周期再校准（零 RPC）

- 产物：`opportunity-lifecycle-wave32-345blk-20261229.json`（`report_sha256 = bc609c9d…`、`model_sha256 = 17d8c68d…`，合并 Wave 28 120 块直连 + Wave 32 清洁 180 块 `wstETH` + Wave 30 45 块联合）：
  - `wsteth_two_hop`（`0xf24af07c` / `0x5a28ed79`，`n = 225` 块）：价格变动率 **`807 bps`/块（直连 Ekubo `61 bps`/块的 `13.2×`）**、竞争销毁率 `266 bps`、`lag=1..5` 净存活率 `10,000 bps`（`deep_combo`）；
  - `ekubo_eth_reth_964a1828`（`n = 165`）与 `univ4_eth_reth_e8cd99d0`（`n = 120`）同样保持 `lag=1..5` `10,000 bps` 净存活率（`deep_combo`）。

### C. 25 块主网同块联合仲裁 + 生命周期 EV + 销毁收据 + Rust 差分实测（`26,734,544..26,734,568`）

- 产物：`reth-joint-lifecycle-wave32-25blk-20261229/shadow_report.json`（`plan_sha256 = b13e9745…`）与零额外参数离线原字节复验 `…-verified-20261229.json`（`report_sha256 = f39ff56f…`）。
- **主网自然动态切换实证**：`blocks_verified = 25/25`、`overlap_blocks_count = 25/25`、`zero_wei_replay_verified = true`、`self_bid_collisions_admitted = 0`、`requests_used = 161/260`。随真实主网 `base_fee_wei` 波动，仲裁器实盘自然切换于 **`direct_single`（22 块）与 `wsteth_two_hop`（3 块）** 之间；同期捕获 **`3` 个 Minipool 提款父块** 与 **`2` 笔已原字节核验销毁收据**（块 `26,734,551` 与 `26,734,554`，均为 `inventory_only`、`conservation_verified = true`）；Rust Turbo 达成 `25/25` 块 / `475/475` 档 0 wei 一致（中位 `429 us` vs `7,252 us` = `16.9×` 提速）。

### D. 六产物统一机会雷达与 FastAPI `/api/v1/radar/*` 实测（零 RPC）

- 产物：`opportunity-radar-wave32-6artifacts-20261229/`（`radar_report_sha256 = 2a0051ba…`，`execution_eligible = false`），`evidence_manifest.json` 完整固化全部 6 类真实 Aleph 主网自哈希产物：`reth_dashboard_sha256 = 9ccd1eb5…`、`reth_direct_replay_sha256 = 9492bc42…`、`reth_minipool_oracle_sha256 = d3e196b0…`、`reth_wsteth_forward_sha256 = cf1b3d79…`、`reth_route_arbiter_sha256 = f39ff56f…`、`opportunity_lifecycle_sha256 = bc609c9d…`。
- 在 Aleph 上以 `create_app` 挂载该 6 产物目录，`/api/v1/radar/summary`、`/api/v1/radar/engines`、`/api/v1/radar/reth-burn` 全部返回 **HTTP 200**，完整输出全部校验字段且锁死 `execution_eligible: false`。

## 3. 全量工程门禁核验

| 检查项 | 结果 |
| --- | --- |
| `CARGO_NET_OFFLINE=true make rust-check` + `cargo build --release --locked` | 通过：**96/96** Rust 测试通过，fmt / clippy `-D warnings` 零告警 |
| `make contract-security-check` (`slither --fail-pedantic`) | 通过：0 告警 |
| `make security-check` (`pip-audit` + `bandit --ignore-nosec` + `scripts.check_secrets`) | 通过：0 发现，密钥检查通过 |
| `make live-deployment-check profit-deployment-check` | 通过 |
| `mypy --strict`（Wave 32 全部 10 个 Python 文件）+ 全仓 `mypy` | 通过：0 错误 |
| 完整 `make check`（Foundry + Ruff + Mypy + Pytest + 前端 12 模块） | 通过：Foundry **227/227**、Pytest **9,392 passed + 138 subtests**（保留 10 条既有 `os.fork` 弃用告警）、前端 12 模块通过 |
| `git diff --check d853ec1..HEAD` | 清洁 |
| GitHub Actions CI `52474814922` (`84d801c`) | **4/4 全绿** |

## 4. 未解决阻碍与下一安全动作

1. **原直连三池静态 5 bps 验收门禁仍未通过（证据不足）**：继续保持严格门禁与非授权边界不放松；长窗 `--confirmations 1` 诚实不计入子块前及时发布率。
2. **下一安全只读动作（Wave 33）**：
   - 将 Rust `FastpathBridge.arbitrate_reth_burn`（`48.9 us` FFI）以 opt-in `--rust-arbiter-mode shadow` 接入 `run_reth_joint_arbiter_shadow.py`，在实时主网同块同时验证 `wsteth_two_hop.rs` + `reth_arbiter.rs` 双 Rust 内核的 0-wei 与 `decision_sha256` 逐位一致性；
   - 将 `Wave 27–32` 六轮 4/4 全绿主线整理为清晰可读的合并 PR 清单（供人工评审合入 `main`）；
   - 待 7 天只读战役（`PID 17609`，当前 `72+/84` 轮）跑满 84 轮后生成最终 7 天全景竞争经济学终报。
