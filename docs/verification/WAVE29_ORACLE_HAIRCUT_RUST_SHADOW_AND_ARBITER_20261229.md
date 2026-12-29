# Wave 29 · 父块预言机安全折减、实时 Rust 0-wei 差分与跨路径统一仲裁

- 日期：2026-12-29
- 分支：`wave29/oracle-haircut-rust-shadow-and-arbiter`（基于 Wave 28 绿线 `5292e3a`，未改动 `main` 与主工作区并行未提交变更）
- 核心代码提交：
  - `655cb9c` — `feat(reth): add minipool oracle haircut/tolerance bands and same-block bitmap revalidation`
  - `abf92f5` — `feat(fastpath): wire live Rust wstETH two-hop shadow parity and replay verification`
  - `a13316d` — `feat(fastpath): add unified pure-integer rETH burn route arbiter and offline analyzer`
- GitHub Actions CI：[`52438843533`](https://github.com/vimday/oasis-agent/actions/runs/52438843533)（`a13316d`，**4/4 全绿**：`Solidity hook` `1m34s`、`Profit-engine deployment confinement` `1m53s`、`Rust fastpath kernel` `52s`、`Python safety and accounting` `12m50s`）
- 权限与资金边界：**`execution_eligible: false`、`release_permitted: false`、`promotion_evaluated: false`、`counts_toward_direct_5bps_gate: false`**。本轮未部署合约、未签名广播主网交易、未产生付费 RPC 支出（`rpc_cost_usd = 0`），原直连三池静态 **5 bps** 验收门禁严格未变。

## 1. 工程升级清单（三路零冲突并行交付）

### A. 父块预言机安全折减档与 Minipool 块自动 Bitmap 复核（`655cb9c`）

- [reth_minipool_oracle.py](../../src/oasis_agent/fastpath/reth_minipool_oracle.py) 与 [backtest_reth_minipool_oracle.py](../../scripts/backtest_reth_minipool_oracle.py)：
  - 新增可选 `haircut_bps_candidates: Sequence[int] = ()` 与 CLI `--haircut-bps`（`1..500` 严格整数，拒绝重复/布尔/越界；默认空序列保持与 Wave 27/28 `candidate_sizes_wei` 及 `prediction_sha256` 逐字节一致）。
  - 新增纯整数误差带指标 `within_1_bps`（`abs_diff_wei * 10_000 <= tx_reth_burned_wei`）与 `within_15_bps`，并与 `standard_19` / `natural_32` 同口径计算相对提升（bps）。
- [run_reth_burn_live_shadow.py](../../scripts/run_reth_burn_live_shadow.py)、[reth_shadow_monitor.py](../../src/oasis_agent/fastpath/reth_shadow_monitor.py) 与 [replay_reth_direct_quotes.py](../../scripts/replay_reth_direct_quotes.py)：
  - 新增 opt-in `--revalidate-bitmap-on-minipool-block`（严格校验依赖 `capture_parent_minipool_quotes=True` 且 `bitmap_refresh_blocks > 0`，默认 `False` 100% 向后兼容）。仅在父块 `Multicall3` 确认存在真实 Rocket Pool Minipool 提款且当块未刷新时，按原预算触发同块 Pass 2/3 bitmap 刷新（`bitmap_refresh_reason = "minipool_parent_trigger"`），并支持 `replay_reth_forward.py` 逐次原始 `eth_call` 核验。
- 回归覆盖：[test_reth_minipool_oracle.py](../../tests/unit/test_reth_minipool_oracle.py) 与 [test_reth_burn_live_shadow.py](../../tests/unit/test_reth_burn_live_shadow.py)（80/80 通过）。

### B. 实时主网 Rust `wsteth_two_hop` 0-wei 差分影子接线与离线回放核验（`abf92f5`）

- [run_reth_wsteth_forward_shadow.py](../../scripts/run_reth_wsteth_forward_shadow.py)：新增 opt-in `--rust-two-hop-mode {off,shadow}`（默认 `off` 保持 100% 向后兼容）。在 `shadow` 模式下，每块同步计时并比对 Python `quote_wsteth_two_hop_ladder` 与 Rust `FastpathBridge.evaluate_wsteth_two_hop` 全档输出（`status`、`selected_v4_pool_id`、`wsteth_intermediate_wei`、`eth_in_wei`、`eth_redeemed_wei`、`gross_spread_wei`、`net_before_bribe_wei`、竞品盈亏平衡），不改动规范 Python 阶梯，按纯整数微秒记录 `rust_shadow_parity` 与 `summary["rust_two_hop_shadow"]`（零浮点，精确 `Fraction` 加速比）。
- [replay_reth_wsteth_forward.py](../../scripts/replay_reth_wsteth_forward.py)：当 `config.rust_two_hop_mode == "shadow"` 时对逐块 `rust_shadow_parity` 做 fail-closed 完整性与汇总独立重算（篡改直接抛出 `ValueError`，诚实非零差异记为 `all_zero_wei_matched: false`）。
- 回归覆盖：[test_reth_wsteth_forward.py](../../tests/unit/test_reth_wsteth_forward.py)（18/18 通过，含实编译 `liboasis_core` 0-wei 端到端及 13 项篡改/缺失 fail-closed 负测）。

### C. 跨路径纯整数统一仲裁器与双向防自竞价账本（`a13316d`）

- 新增 [reth_burn_arbiter.py](../../src/oasis_agent/fastpath/reth_burn_arbiter.py)（`schema = oasis.reth-burn-route-arbiter.v1`，零浮点，纯 `int` / `Fraction`，自哈希 `decision_sha256` 封签）：
  - 统一评估四类 `rETH` 销毁执行路径：`direct_single`（Ekubo `181,900 gas` / UniV4 `207,000 gas`）、`direct_split`（`265,000 gas`）、`wsteth_two_hop`（`271,555 gas`）与 `light_inventory`（`144,500 gas`，校验 `inventory_reth_wei >= reth_burn_wei` 并扣除补库/机会成本）。
  - 计算精确期望净收益 `ev_floor_wei`、`max_bid_capacity_wei` 与两两路线精确 Gas 临界点 `compute_base_fee_crossover_wei`；通过 `AntiSelfBidLedger` 实施双向快慢路径防自竞价（同块同抵押品周期未锁定时仅允许严格更高 EV 替换，提交锁定后 `submission_in_flight_locked` 绝对拒绝，跨周期共用池以 `shared_pool_contention` 拒绝）。
- 新增离线主网分析 CLI [analyze_reth_route_arbiter.py](../../scripts/analyze_reth_route_arbiter.py)（`schema = oasis.reth-route-arbiter-analysis.v1`，`requests_used = 0`）与 [test_reth_burn_arbiter.py](../../tests/unit/test_reth_burn_arbiter.py)（10/10 通过）。

## 2. Aleph 真实主网与离线实测结果（全部 `rpc_cost_usd = 0`）

### A. 实时主网 40 块 Rust vs Python 0-wei 差分证明（`26,733,236..26,733,275`）

- 产物：`reth-wsteth-rust-shadow-wave29-40blk-20261229/shadow_report.json`（`report_sha256 = 058e2efa…`）与离线核验 `reth-wsteth-rust-shadow-wave29-40blk-verified-20261229.json`（`report_sha256 = e93fdac0…`）。
- 40/40 连续主网块零故障、`39/39` 及时发布确认、`288/320` 请求，2 笔销毁收据完整采集。
- **实时主网差分结果**：`blocks_exact_zero_wei = 40 / 40`，**`total_rungs_compared = 760 / 760`**，**`total_mismatches = 0`（`max_abs_diff_wei = "0"`）**。
- **Aleph Intel i7-13700 实时主网延迟加速**：Python 中位 `7,589 us`（`7.589 ms`）vs Rust 中位 **`1,445 us`（`1.445 ms`，中位提速 `5.25×`）**；40 块总耗时 `306,734 us` vs `88,666 us`（`speedup_ratio = 153367 / 44333 = 3.46×`）。

### B. 实时主网 45 块 Minipool 块自动 Bitmap 复核 + 样本外 `-10 bps` 预言机实测（`26,733,275..26,733,319`）

- 产物：`reth-minipool-bmp-reval-wave29-45blk-20261229/shadow_report.json`（`report_sha256 = 36554d2e…`）、离线回放 `…-verified-20261229.json`（`report_sha256 = 9492bc42…`）与 `-10 bps` 预言机回测 `…-oracle-h10-20261229.json`（`report_sha256 = d3e196b0…`）。
- **彻底消除 `0xe8cd99d0` `bitmap_not_revalidated`**：45/45 连续主网块零故障（`229/340` 请求）；在唯一触发 Minipool 提款的父块 `26,733,311` 上自动执行 `minipool_parent_trigger` 刷新（`bitmap_minipool_revalidation_count = 1`，其余 44 块零额外开销），离线回放确认 **`0xe8cd99d0` `quoted: 2/2`、`timely_predicted_pairs: 1/1`、`0` 次 `bitmap_not_revalidated`**，`0x964a1828` 同步 `quoted: 2/2`，报价提前量 **`5,882 ms`**。
- **样本外主网实时销毁验证 `-10 bps` 折减规律**：
  - 块 `26,733,312`（`0x69040022…`，完全样本外新块）：未折减 `floor` 预测 `4,667,235,484,580,090` wei vs 实毁 `4,662,464,559,675,929` wei（差 `10.23 bps`）；启用 `--haircut-bps 10` 后预测 `4,662,568,249,095,508` wei，误差骤降 **`46×`** 至 `103,689,419,579` wei（**`0.222 bps`，`within_1_bps = true`**），而静态 `standard_19` / `natural_32` 最近档位误差高达 `724 bps`（`7.24%`）。
  - 同步对 Wave 28 120 块（`reth-parent-pred-multitick-wave28-120blk-oracle-haircut10-20261229.json`，`report_sha256 = 5cda4a73…`）复测 `--haircut-bps 10`：`within_1_bps_hits` 达 **`2/3`（100% 命中全部 2 笔 Minipool 触发销毁，中位最近误差 `0.000308 bps`）**，相对静态档提升 `+6,666 bps`。合并 Wave 28 + Wave 29 全部 **3/3（100%）** 实时主网 Minipool 触发销毁均在父块提前 `>= 5.88s` 落入 `within_1_bps`！

### C. 180 块真实主网跨路径路线仲裁与 Gas 战临界点实测（零 RPC）

- 产物：`reth-route-arbiter-wave29-20261229.json`（`report_sha256 = e68a6a6b…`，输入为 Wave 28 清洁 120 块直连 + 60 块 `wstETH` 两跳真实主网快照，`0.1 rETH` 探针、`0.2 rETH` 轻库存与 `5 bps` 补库成本，`self_bid_collisions_admitted = 0`）：

| Base Fee 档位 | `direct_single` 胜场 | `wsteth_two_hop` 胜场 | `light_inventory` 胜场 | 相对实测切换块数 | 中位最大竞价能力（wei） |
| --- | ---: | ---: | ---: | ---: | ---: |
| `0.05 Gwei` | 120 | 60 | 0 | 0 | `2,416,054,560,118,624` |
| `0.30 Gwei` | 120 | 60 | 0 | 0 | `2,370,579,560,118,624` |
| `0.60 Gwei` | 120 | 0 | **60** | 60 | `2,316,009,560,118,624` |
| `2.00 Gwei` | 0 | 0 | **180** | 180 | `2,078,427,381,866,879` |

- **真实主网精确 Gas 战临界点**：
  - `light_inventory`（`144,500 gas`）反超 `wsteth_two_hop:0xf24af07c`（`271,555 gas`，`Δgas = 127,055`）：中位临界点 **`0.454371 Gwei`**（60/60 块）。
  - `light_inventory`（`144,500 gas`）反超 `direct_single:ekubo_eth_reth_964a1828`（`181,900 gas`，`Δgas = 37,400`）：中位临界点 **`1.543374 Gwei`**（120/120 块）。

### D. 164 块主网故障中止诊断与 7 天战役进度

- 200 块 `--capture-natural-v4-swaps` 长窗捕获连续运行 164 块（`26,733,066..26,733,229`，捕获 `8` 笔销毁收据：`5` `inventory_only`、`2` `direct_eth_reth`、`1` `other_multi_venue`），于第 165 块 `26,733,230` 遇 PublicNode 瞬时 `JsonRpcError code -32001` 诚实 fail-closed 停机（`report_sha256 = fd0bf12c…`）；离线 `replay_reth_wsteth_forward.py` 严格拒绝故障会话（退出码 `2`），保留为诊断记录不计入清洁验证。
- 7 天只读主网战役（`PID 17609`）持续稳定运行至 **`5-10:21:19`**，已自动完成 **Run `0071-26732663-26733259`**（`71 / 84` 轮）。

## 3. 全量工程门禁核验

| 检查项 | 结果 |
| --- | --- |
| `CARGO_NET_OFFLINE=true make rust-check` | 通过：**88/88** Rust 测试通过，fmt / clippy `-D warnings` 零告警 |
| `make contract-security-check` (`slither --fail-pedantic`) | 通过：0 告警 |
| `make security-check` (`pip-audit` + `bandit --ignore-nosec` + `scripts.check_secrets`) | 通过：0 发现，密钥检查通过 |
| `make live-deployment-check profit-deployment-check` | 通过 |
| `mypy --strict`（Wave 29 全部 13 个文件）+ 全仓 `mypy`（454 文件） | 通过：0 错误 |
| 完整 `make check`（Foundry + Ruff + Mypy + Pytest + 前端 12 模块） | 通过：Foundry **227/227**、Pytest **9,178 passed + 138 subtests**（保留 10 条既有 `os.fork` 弃用告警）、前端 12 模块通过 |
| `git diff --check 5292e3a..HEAD` | 清洁 |
| GitHub Actions CI `52438843533` (`a13316d`) | **4/4 全绿** |

## 4. 未解决阻碍与下一安全动作

1. **公共免费节点瞬态 `-32001` 恢复与自然 `0xf24af07c` 买单样本**：`0xf24af07c` 在高价差时段自然成交较稀疏，且单源免费 RPC 偶发瞬态 `-32001`（块头领先状态 1 块）会中止长窗会话；直连三池静态 **5 bps** 验收门禁继续保持 `insufficient_evidence` 不放松。
2. **下一安全只读动作（Wave 30）**：
   - 将单块 `direct_single`（`reth_direct_multitick`）与 `wsteth_two_hop`（Rust `1.44 ms`）接入同一同步父块观测器，采集**同块对齐**（`overlap_blocks_count > 0`）的真实主网跨路径报价，直接实测同块 `direct_single vs wsteth_two_hop` 的精确 `base_fee` 临界点与 `AntiSelfBidLedger` 冲突消解；
   - 为只读采集器加入有界可审计的“头块延迟 1 块确认（`confirmations=1`）”选项以规避免费节点的头块 `-32001` 竞态（绝不自动重试失败请求以遵守原预算纪律）；
   - 待 `PID 17609` 跑满 84 轮（当前 `71/84`）产出 7 天完整全景竞争经济学终报。
