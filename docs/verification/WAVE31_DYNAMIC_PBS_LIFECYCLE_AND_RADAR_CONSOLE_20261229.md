# Wave 31 · 动态仲裁 -> PBS 影子路由、机会生命周期校准与只读雷达控制台

- 日期：2026-12-29
- 分支：`wave31/dynamic-pbs-arbiter-and-long-window`（基于 Wave 30 绿线 `dd1aee3`，Wave 30 文档 CI [`52455449619`](https://github.com/vimday/oasis-agent/actions/runs/52455449619) 已 4/4 全绿；未改动 `main` 与主工作区并行未提交变更）
- 核心代码提交：
  - `6bc9a65` — `feat(fastpath): add pure-integer opportunity lifecycle decay model and offline calibrator`
  - `704680d` — `feat(radar): surface Wave 27-30 minipool oracle, wstETH forward, and route arbiter in API and console`
  - `a404a65` — `feat(fastpath): add dynamic route-arbiter to PBS shadow router and multi-regime Osaka Anvil drill`
- GitHub Actions CI：[`52466015632`](https://github.com/vimday/oasis-agent/actions/runs/52466015632)（`a404a65`，**4/4 全绿**：`Rust fastpath kernel` `43s`、`Profit-engine deployment confinement` `1m53s`、`Solidity hook` `2m19s`、`Python safety and accounting` `18m41s`）
- 权限与资金边界：**`execution_eligible: false`、`release_permitted: false`、`promotion_evaluated: false`、`counts_toward_direct_5bps_gate: false`、`shadow_only: true`**。本轮未部署合约、未签名广播主网交易、未产生付费 RPC 支出（`rpc_cost_usd = 0`），原直连三池静态 **5 bps** 验收门禁严格未变。

## 1. 工程升级清单（三路零冲突并行交付）

### A. 动态路线仲裁 -> PBS 影子信封路由器与三档 Osaka Anvil 主网分叉演练（`a404a65`）

- 新增 [reth_arbiter_pbs.py](../../src/oasis_agent/fastpath/reth_arbiter_pbs.py)（`oasis.reth-arbiter-pbs-selection.v1`，纯 `int`/`Fraction`，零浮点）：
  - `map_route_to_pbs_executor_mode`：严格 fail-closed 映射四类路线家族至规范 PBS 执行器模式（`direct_single` -> `atomic_ekubo` / `atomic_univ4`、`direct_split` -> `atomic_split_ekubo_univ4` / `atomic_tri_split`、`wsteth_two_hop` -> `atomic_wsteth_two_hop`、`light_inventory` -> `inventory`）。
  - `select_and_lock_pbs_route` 与 `verify_competing_route_blocked`：先核验 `decision_sha256`、`PbsBundlePolicy` 与 `validate_pbs_bundle_envelope`（强制脱敏 `eth_callBundle` / `mev_simBundle` 绝不输出原始签名交易），再经 `AntiSelfBidLedger.try_admit(decision, mark_submitted=True)` 原子锁存唯一执行信封，确保同一 `(block_number, collateral_epoch_id)` 的所有竞争路线均被 `submission_in_flight_locked` 拒绝。
- 新增 [run_reth_dynamic_pbs_drill.py](../../scripts/run_reth_dynamic_pbs_drill.py)（`oasis.reth-dynamic-pbs-drill.v1`）：在 Osaka Anvil 真实主网分叉上同步读取直连 Ekubo 与 `wstETH` 两跳状态并自动计算精确临界点，从恢复的 `evm_snapshot` 独立执行低 / 中 / 高三档 Base-Fee 动态切换演练。
- 回归覆盖：[test_reth_arbiter_pbs.py](../../tests/unit/test_reth_arbiter_pbs.py)（含离线本地 Osaka Anvil 端到端演练，5/5 全过）。

### B. 纯整数机会生命周期与衰减校准模型（`6bc9a65`）

- 新增 [opportunity_lifecycle.py](../../src/oasis_agent/fastpath/opportunity_lifecycle.py)（`oasis.opportunity-lifecycle-model.v1`，纯 `int`/`Fraction`，零浮点）：基于严格相邻块高差 `(H, H+k)`（绝不跨缺口插值）计算分池价格/流动性变动率、竞争销毁压力、多块滞后 `lag = 1, 2, 3, 5` 毛/净存活率与残余净利留存比；输出可验证的四档调度分类（`fast_only` / `bounded_combo` / `deep_combo` / `insufficient_evidence`），并提供 `apply_lifecycle_to_candidate` 将实测存活概率直接注入 `arbitrate_reth_burn_routes` 进行快/慢路径校准 EV 排序。
- 新增离线零 RPC 校准 CLI [analyze_opportunity_lifecycle.py](../../scripts/analyze_opportunity_lifecycle.py)（`oasis.opportunity-lifecycle-report.v1`，支持 `--direct-shadow` / `--wsteth-shadow` / `--joint-shadow` 自哈希与 `ladder_sha256` fail-closed 核验）与 [test_opportunity_lifecycle.py](../../tests/unit/test_opportunity_lifecycle.py)（38/38 通过）。

### C. FastAPI `/api/v1/radar/*` 与只读控制台 `radar.js` 接线（`704680d`）

- [routers_radar.py](../../src/oasis_agent/server/routers_radar.py)：对可选 `reth_minipool_oracle`、`reth_wsteth_forward`、`reth_route_arbiter` 与三份 manifest `*_sha256` 实施严格 fail-closed 校验（递归零浮点、非布尔整数、64-hex 自哈希交叉校验、非授权与直连 5 bps 隔离标记校验；任何损坏均返回 HTTP 503 防止展示陈旧视图），并在 `/api/v1/radar/summary`、`/api/v1/radar/engines` 与 `/api/v1/radar/reth-burn` 规范呈现（缺省时 100% 向后兼容）。
- [radar.js](../../src/oasis_agent/server/static/radar.js)：落地跨端点一致性校验、XSS 转义只读卡片与表格（展示 Minipool 预言机、两跳前向与自然成交、路线仲裁胜场与临界点 Gwei），校验失败或乱序响应时清空旧视图。
- 回归覆盖：[test_server_radar_api.py](../../tests/unit/test_server_radar_api.py) 与 [test_console_radar.py](../../tests/unit/test_console_radar.py)（新增 54 项测试，跨 5 套件 257/257 通过，`scripts.check_dashboard` 12 模块通过）。

## 2. Aleph 真实主网与离线实测结果（全部 `rpc_cost_usd = 0`）

### A. Aleph Docker Osaka Anvil 真实主网块 `26,734,269` 三档动态切换 PBS 演练

- 产物：`reth-dynamic-pbs-osaka-drill-wave31-20261229.json`（`report_sha256 = cb71bb1773b184abfcd2f59d1552f04e90eab4cf12e376dff2fc680e5937dc3b`，`fork_block_hash = 0x03436581…646f`，`real_state_only: false`：使用 `0.2 ETH` 合成回滚流动性，零库存起手）。
- **`all_scenarios_passed = true`、`all_invariants_passed = true`、`dynamic_regime_switching_verified = true`、`both_atomic_paths_executed_onchain = true`、`self_bid_collisions_admitted = 0`（阻断 `4` 次竞争自竞价）、`raw_signed_tx_redacted = true`**：

| 演练档位 | 实测临界点 / 档位 Base Fee | 动态择优执行器模式 | 链上实测结果 | 竞争路径防自竞价 |
| --- | --- | --- | --- | --- |
| `regime_low_base_fee` | `0.001671 Gwei`（低于实测 `0.003341 Gwei` 临界点） | **`atomic_wsteth_two_hop`** | Osaka Anvil 实跑 **`status=1`，`272,428 gas`**，毛利 `2,416,645,092,157,277 wei`（较直连多 `+299.6e9 wei`），`wstETH` 0-wei 守恒 | 竞争 `atomic_ekubo` 被 `submission_in_flight_locked` 阻断 |
| `regime_normal_base_fee` | `0.100000 Gwei`（高于 `0.003341 Gwei` 临界点） | **`atomic_ekubo`** | 恢复快照实跑 **`status=1`，`195,113 gas`**（省 `-77,315 gas`），毛利 `2,416,345,525,004,241 wei` | 竞争 `atomic_wsteth_two_hop` 被 `submission_in_flight_locked` 阻断 |
| `regime_high_base_fee_inventory` | `2.000000 Gwei`（高于 `1.535569 Gwei` 临界点） | **`inventory`** | 影子信封全项通过（`shadow_only=true`，原始交易已脱敏） | 竞争 `atomic_ekubo` 与 `atomic_wsteth_two_hop` 均被阻断 |

### B. 205 块清洁真实主网机会生命周期与衰减校准（零 RPC）

- 产物：`opportunity-lifecycle-wave31-20261229.json`（`report_sha256 = d87be008…`，`model_sha256 = 3d022294…`，合并 Wave 28 120 块直连 + Wave 29 40 块两跳 + Wave 30 45 块联合主网快照）：

| 主网池 / 路径 | 有效块数 | 价格变动率 | 流动性变动率 | 竞争销毁率 | `lag=1 / lag=5` 净存活率 | 校准分层 |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| `ekubo_eth_reth_964a1828` | 165 | `61 bps` (`0.61%`/块) | `61 bps` | `181 bps` | `10,000 / 10,000 bps` | `deep_combo` |
| `univ4_eth_reth_e8cd99d0` | 120 | `0 bps` | `0 bps` | `250 bps` | `10,000 / 10,000 bps` | `deep_combo` |
| `wsteth_two_hop:0xf24af07c` | 85 | **`722 bps` (`7.22%`/块)** | `0 bps` | `235 bps` | `10,000 / 10,000 bps` | `deep_combo` |
| `wsteth_two_hop:0x5a28ed79` | 85 | **`722 bps` (`7.22%`/块)** | `0 bps` | `235 bps` | `10,000 / 10,000 bps` | `deep_combo` |

- **实证洞见**：与 Base `200 ms` 块高衰减池（95.5% 下一块即消失）截然不同，Ethereum 主网 `rETH` 折价池本身价差在 `1..5` 块间持续存活（`100%`），而 `wstETH` 两跳的价格波动频率（`7.22%`/块）是直连 Ekubo（`0.61%`/块）的 **`11.8×`**；主网真正的时效瓶颈完全集中在父块 `H -> H+1` EIP-4895 Minipool 抵押品触发窗口。

### C. 173 块 `--confirmations 1` 实时主网长窗差分诊断与 FastAPI `/api/v1/radar/*` 实测

- 长窗诊断（`reth-wsteth-natural-conf1-wave31-180blk-20261229`，块 `26,734,094..26,734,266`，`35m22s`）：`--confirmations 1` 在全部 **173 连续块实现 0 次 `-32001` RPC 故障**（仅因预设 `--max-requests 1350` 预算封顶诚实停机，`report_sha256 = 22f815a7…`），捕获 `4` 笔销毁收据，Rust Turbo 实时主网差分达成 **`173/173` 块 / `3,287/3,287` 档 0 wei 一致**，中位耗时 Python `7,380 us` -> **Rust `344 us`（`21.45×` 实盘提速）**！
- FastAPI 实测（零 RPC）：在 Aleph 上以真实 Wave 30 五报告目录 `opportunity-radar-wave30-20261229` 启动 `create_app`，`/api/v1/radar/summary`、`/api/v1/radar/engines`、`/api/v1/radar/reth-burn` 全部返回 **HTTP 200**，完整输出 `reth_minipool_oracle`（`d3e196b0…`）、`reth_wsteth_forward`（`e93fdac0…`）、`reth_route_arbiter`（`cd91b841…`），全部保持 `execution_eligible: false`。
- 7 天只读战役（`PID 17609`）：持续零中断推进至 **Run `0072-26733260-26733853`（`72 / 84` 轮，运行 `5-12:57:43`）**。

## 3. 全量工程门禁核验

| 检查项 | 结果 |
| --- | --- |
| `CARGO_NET_OFFLINE=true make rust-check` | 通过：**89/89** Rust 测试通过，fmt / clippy `-D warnings` 零告警 |
| `make contract-security-check` (`slither --fail-pedantic`) | 通过：0 告警 |
| `make security-check` (`pip-audit` + `bandit --ignore-nosec` + `scripts.check_secrets`) | 通过：0 发现，密钥检查通过 |
| `make live-deployment-check profit-deployment-check` | 通过 |
| `mypy --strict`（Wave 31 全部 9 个 Python 文件）+ 全仓 `mypy` | 通过：0 错误 |
| 完整 `make check`（Foundry + Ruff + Mypy + Pytest + 前端 12 模块） | 通过：Foundry **227/227**、Pytest **9,321 passed + 138 subtests**（保留 10 条既有 `os.fork` 弃用告警）、前端 12 模块通过 |
| `git diff --check dd1aee3..HEAD` | 清洁 |
| GitHub Actions CI `52466015632` (`a404a65`) | **4/4 全绿** |

## 4. 未解决阻碍与下一安全动作

1. **原直连三池静态 5 bps 验收门禁仍未通过（证据不足）**：继续保持严格门禁与非授权边界不放松。
2. **下一安全只读动作（Wave 32）**：
   - 将 `opportunity_lifecycle` 校准报告接入 `run_opportunity_radar.py`、FastAPI `/api/v1/radar/*` 与 `radar.js`，使全链路 6 份主网研究产物统一进入只读控制台；
   - 基于 Wave 31 实测预算规律（`173` 块耗 `1,350` 请求 ≈ `7.8` 请求/块），以充足单次上限（如 `--max-blocks 180 --max-requests 1600 --confirmations 1`）完成清洁无 `BudgetRefused` 封顶的 180 块离线可复验长窗归档；
   - 待 7 天只读战役（`PID 17609`，当前 `72/84` 轮、余约 24 小时）跑满 84 轮后，产出最终 7 天全景竞争经济学终报。
