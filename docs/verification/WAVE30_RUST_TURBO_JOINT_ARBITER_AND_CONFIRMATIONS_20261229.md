# Wave 30 · Rust `wstETH` 两跳 `0.20 ms` 极速内核、同块联合主网仲裁与 `confirmations=1`

- 日期：2026-12-29
- 分支：`wave30/joint-arbiter-confirmations-and-live-proof`（基于 Wave 29 绿线 `6615dd7`，未改动 `main` 与主工作区并行未提交变更）
- 核心代码提交：
  - `99f4947` — `feat(reth,radar): add opt-in --confirmations {0,1} and route arbiter radar ingestion`
  - `fbd61c0` — `feat(fastpath): add Wave 30 same-block joint direct + wstETH 2-hop arbiter shadow and raw-byte replay`
  - `8bcacfb` — `perf(fastpath): crush wsteth_two_hop 19-size release latency to ~0.24ms p50`
- GitHub Actions CI：[`52452965507`](https://github.com/vimday/oasis-agent/actions/runs/52452965507)（`8bcacfb`，**4/4 全绿**：`Rust fastpath kernel` `47s`、`Profit-engine deployment confinement` `1m44s`、`Solidity hook` `2m15s`、`Python safety and accounting` `17m39s`）
- 权限与资金边界：**`execution_eligible: false`、`release_permitted: false`、`promotion_evaluated: false`、`counts_toward_direct_5bps_gate: false`**。本轮未部署合约、未签名广播主网交易、未产生付费 RPC 支出（`rpc_cost_usd = 0`），原直连三池静态 **5 bps** 验收门禁严格未变。

## 1. 工程升级清单（三路零冲突并行交付）

### A. Rust `wsteth_two_hop` + Python Bridge `5.8×` 极速优化（`8bcacfb`，修复慢速 CI runner 延迟抖动）

- 背景：Wave 29 文档 CI [`52442123520`](https://github.com/vimday/oasis-agent/actions/runs/52442123520) 在高负载 GitHub runner 上触发 `test_wsteth_two_hop_19size_ladder_release_latency_under_2ms` 抖动（`2.463 ms` vs `< 2.0 ms`）。本轮**不放松 `< 2.0 ms` 门禁**，直接定位并消除 Rust 除法与 Python JSON 编解码瓶颈：
  - [wsteth_two_hop.rs](../../crates/oasis-core/src/wsteth_two_hop.rs)：将逐位 `U512` 除法升级为 `2^64` 基 Knuth Algorithm D + Möller-Granlund 倒数除法与 `u128` 快路径；预构建 tick 分段前缀表与 O(1) 活跃 tick/边界查找；2-digit LUT 栈上十进制格式化；新增 opt-in 紧凑线协议 `oasis.rust-wsteth-two-hop-eval.compact.v1`（载荷由 **`138,114 B` 压降至 `9,970 B`（`13.85×`）**，默认 verbose C-ABI 输出 100% 向后兼容）；修复 Ekubo 不可用时 `Leg1EkuboQuote.fee_u64: Option<u64>` 对齐；新增位级差分单测（Rust 单测增至 **89/89**）。
  - [bridge.py](../../src/oasis_agent/fastpath/bridge.py)：切换至 `pydantic_core.to_json` / `from_json(allow_inf_nan=False, cache_strings="all")`，落地零分配严格原位校验与 fail-closed 紧凑载荷展开（拒绝调用方注入 `compact_wire`，全部负测 100% 保持）。
  - [test_rust_wsteth_two_hop_parity.py](../../tests/unit/test_rust_wsteth_two_hop_parity.py)：保持 `< 2.0 ms` 严格断言不变，新增分阶段耗时拆解与紧凑线协议篡改负测。
- **发布版 19 档全三池跨 tick 阶梯延迟对比**：

| 平台 | 优化前（`6615dd7`） | 优化后（`8bcacfb`） | 提速 |
| --- | --- | --- | --- |
| Mac 本机 | `p50 = 1.378 ms`（`p95 = 1.698 ms`） | **`p50 = 0.237 ms`（`p95 = 0.331 ms`）**（`enc 0.021 / ffi 0.059 / dec 0.158 ms`） | **`5.8×`** |
| **Aleph Intel i7-13700** | `p50 = 1.144 ms`（`p95 = 1.226 ms`） | **`p50 = 0.203 ms`（`p95 = 0.226 ms`）**（`enc 0.019 / ffi 0.051 / dec 0.136 ms`） | **`5.64×`** |
| GitHub 慢速 CI runner | 偶发 `2.463 ms` 失败 | **CI `52452965507` 4/4 全绿通过** | 稳定 `< 2.0 ms` |

### B. 单块单次 `Multicall3` 同块联合主网仲裁器与原字节回放器（`fbd61c0`）

- 新增 [run_reth_joint_arbiter_shadow.py](../../scripts/run_reth_joint_arbiter_shadow.py)（`oasis.reth-joint-arbiter-shadow.v1`）：在**同一主网块、单次 `blockHash` 绑定 `Multicall3.aggregate3` `eth_call`** 内同时读取直连 3 池（Ekubo `0x964a1828`、UniV4 `0xc1acf514` / `0xe8cd99d0`）、`wstETH` 两跳 3 池（Ekubo `0xb89fdd4f`、UniV4 `0xf24af07c` / `0x5a28ed79`）、`rETH` 状态与父块 EIP-4895 Minipool 提款；同步运行 `arbitrate_reth_burn_routes`、双向快慢路径 `AntiSelfBidLedger`、两两路线精确 Base-Fee 临界点求解、压力扫频及 `--rust-two-hop-mode shadow` 0-wei 差分审计，支持 `--confirmations {0,1}` 与 `--haircut-bps`。
- 新增离线零 RPC 核验器 [replay_reth_joint_arbiter.py](../../scripts/replay_reth_joint_arbiter.py)（`oasis.reth-joint-arbiter-replay.v1`）：重验 SQLite `RpcBudget`、原始 `rpc/` 请求响应哈希、`plan_sha256`、`parent_hash` 连续性、0-wei 报价/仲裁/临界点/账本一致与 `rust_shadow_parity`。
- 回归覆盖：[test_reth_joint_arbiter_shadow.py](../../tests/unit/test_reth_joint_arbiter_shadow.py)（22 项离线单测 + 端到端含实编译 `liboasis_core` 全部通过）。

### C. Opt-In `--confirmations {0,1}` 与机会雷达路线仲裁接入（`99f4947`）

- [run_reth_wsteth_forward_shadow.py](../../scripts/run_reth_wsteth_forward_shadow.py) 与 [replay_reth_wsteth_forward.py](../../scripts/replay_reth_wsteth_forward.py)：新增严格整数 `--confirmations {0,1}`（默认 `0` 100% 逐字节向后兼容；`1` 观察 `head - 1` 以规避免费节点头块状态滞后 `-32001`，绝不重试失败 RPC 请求）。
- [run_opportunity_radar.py](../../scripts/run_opportunity_radar.py)：新增 fail-closed `--reth-route-arbiter-json`（兼容 `oasis.reth-route-arbiter-analysis.v1` 与 `oasis.reth-joint-arbiter-replay.v1` 双 schema，强制校验 `report_sha256`、零浮点、非授权与直连 5 bps 隔离标记，写入 `evidence_manifest.json` 的 `reth_route_arbiter_sha256`）。
- 回归覆盖：[test_reth_wsteth_forward.py](../../tests/unit/test_reth_wsteth_forward.py) 与 [test_opportunity_radar.py](../../tests/unit/test_opportunity_radar.py)（跨 4 套件 178/178 通过）。

## 2. Aleph 真实主网与离线实测结果（全部 `rpc_cost_usd = 0`）

### A. 首次真实主网 45 块同块对齐联合仲裁实测（`26,733,751..26,733,795`，`--confirmations 1 --rust-two-hop-mode shadow`）

- 产物：`reth-joint-arbiter-wave30-45blk-20261229/shadow_report.json`（`plan_sha256 = 80a363ca…`，`report_sha256 = 2e704322…`）与离线零 RPC 原字节复验 `reth-joint-arbiter-wave30-45blk-verified-20261229.json`（`report_sha256 = cd91b841bf9bcc9860b0a1a905e9151510ac4d6ae96973ed098b64c477189212`）。
- **零故障与 100% 同块对齐**：`blocks_verified = 45/45`、`overlap_blocks_count = 45/45`、`direct_vs_two_hop_comparable_blocks = 45/45`、`zero_wei_replay_verified = true`、`requests_used = 258/300`（`--confirmations 1` 彻底消除头块 `-32001` 故障）。
- **主网实时 Rust Turbo 0-wei 差分**：`blocks_exact_zero_wei = 45/45`、**`total_rungs_compared = 855/855`、`total_mismatches = 0`（`max_abs_diff_wei = "0"`）**；实盘主网中位延迟 Python `7,464 us` -> **Rust `367 us`（`20.34×` 实盘中位提速）**！
- **首次同块三路线精确 Base-Fee 临界点三角（`0.1 rETH`、`0.2 rETH` 轻库存与 `5 bps` 补库成本）**：
  - `direct_single`（`181,900 gas`）vs `wsteth_two_hop`（`271,555 gas`）：中位精确临界点 **`0.045456 Gwei`**（区间 `0.025214..0.048844 Gwei`）——低于 `0.045 Gwei` 时两跳价差占优，高于 `0.045 Gwei` 后直连 Ekubo 凭 `-89,655 gas` 优势在实测 `45/45` 块全面胜出；
  - `light_inventory`（`144,500 gas`）vs `wsteth_two_hop`（`271,555 gas`）：中位精确临界点 **`0.454363 Gwei`**（与 Wave 29 `0.454371 Gwei` 高度一致）；
  - `light_inventory`（`144,500 gas`）vs `direct_single`（`181,900 gas`）：中位精确临界点 **`1.434592 Gwei`**（`2.0 Gwei` 档 `45/45` 块全面切换至轻库存）。
- **双向防自竞价实盘审计（`45/45` 双路径合格块）**：`self_bid_collisions_admitted = 0`、`self_bid_collisions_prevented = 90`（`45` 次低 EV 拒绝 + `45` 次提交锁 `submission_in_flight_locked` 拦截）、`slow_first_fast_replacements = 45/45`、`strict_ev_convergence_blocks = 45/45`。

### B. 机会雷达五报告全量自哈希接入（零 RPC）

- 产物：`opportunity-radar-wave30-20261229/radar_report.json`（`radar_report_sha256 = 343441a6ca58f9347d368a612b6fa27d2440f1e6f27efae8cf3ad5e23e006aff`，`execution_eligible = false`）。
- `evidence_manifest.json` 一次性完整校验并固化全部五份真实 Aleph 主网自哈希报告：`reth_dashboard_sha256 = 9ccd1eb5…`、`reth_direct_replay_sha256 = 9492bc42…`、`reth_minipool_oracle_sha256 = d3e196b0…`、`reth_wsteth_forward_sha256 = e93fdac0…`、`reth_route_arbiter_sha256 = cd91b841…`。

## 3. 全量工程门禁核验

| 检查项 | 结果 |
| --- | --- |
| `CARGO_NET_OFFLINE=true make rust-check` + `cargo build --release --locked` | 通过：**89/89** Rust 测试通过，fmt / clippy `-D warnings` 零告警 |
| `make contract-security-check` (`slither --fail-pedantic`) | 通过：0 告警 |
| `make security-check` (`pip-audit` + `bandit --ignore-nosec` + `scripts.check_secrets`) | 通过：`232,835` 行代码 **0 安全发现**（0 `#nosec`），密钥检查通过 |
| `make live-deployment-check profit-deployment-check` | 通过 |
| `mypy --strict`（Wave 30 全部 10 文件）+ 全仓 `mypy` | 通过：0 错误 |
| 完整 `make check`（Foundry + Ruff + Mypy + Pytest + 前端 12 模块） | 通过：Foundry **227/227**、Pytest **9,224 passed + 138 subtests**（保留 10 条既有 `os.fork` 弃用告警）、前端 12 模块通过 |
| `git diff --check 6615dd7..HEAD` | 清洁 |
| GitHub Actions CI `52452965507` (`8bcacfb`) | **4/4 全绿** |

## 4. 未解决阻碍与下一安全动作

1. **静态直连 5 bps 验收门禁与自然成交样本**：直连三池静态 **5 bps** 验收门禁继续诚实维持 `insufficient_evidence`（绝不放松）；本次 45 块联合窗口为无 Minipool 提款段（`minipool_parent_blocks_observed = 0`）。
2. **下一安全只读动作（Wave 31）**：
   - 使用新增 `--confirmations 1 --rust-two-hop-mode shadow` 在 Aleph 运行 240–360 块无中断长窗联合/自然成交采集，覆盖多轮 Minipool 突发簇与 `0xf24af07c` 自然买单突发簇；
   - 将同块联合仲裁器的 `0.045 / 0.454 / 1.435 Gwei` 临界点路由选择器接入 PBS 影子信封生成器（按实时 `base_fee_wei` 自动在 `direct_single` / `wsteth_two_hop` / `light_inventory` 间择优并由 `AntiSelfBidLedger` 锁存唯一信封）；
   - 待 7 天只读战役（`PID 17609`，当前运行 `5-11+` 天 / `71+` 轮）跑满 84 轮后生成 7 天全景终报。
