# Wave 39 · PR #6 主干合入、`148,164 gas` 紧凑轻库存执行器、30 块主网 Penta-Rust（`167 us`）与 82 轮 6/6 雷达实证

- 日期：2026-12-30
- 主干合入记录：PR [#6](https://github.com/vimday/oasis-agent/pull/6)（Wave 38，经对照 [REVIEW.md](../../REVIEW.md) 自审 P0/P1/P2 = 0，push + PR 双路 CI 8/8 全绿）已合入 `origin/main`（合并提交 `4144c23`）。
- 本轮分支：`wave39/inventory-gas-sub144k-live-verdict-and-82run`（基于合并后的 `origin/main` `4144c23`；未改动本地主工作区并行未提交变更）
- 核心代码提交：
  - `cf41a16` — `feat(reth,shadow): wire opt-in sub-100us slim-verdict Rust shadow mode and replay (Penta-Rust)`
  - `fe06993` — `feat(pbs,radar,console): wire packed inventory burn (68B/100B) and 6/6 Rust joint_verdict parity`
  - `95ed1bc` — `perf(contracts): add gas-golfed fixed-width packed rETH inventory burn entrypoints`
- GitHub Actions CI：[`52667889359`](https://github.com/vimday/oasis-agent/actions/runs/52667889359)（`95ed1bc`，**首次推送 4/4 全绿**，连续 **13 个 Wave 27–39 全绿通关**：`Rust fastpath kernel` `1m1s`、`Solidity hook` `1m33s`、`Profit-engine deployment confinement` `1m53s`、`Python safety and accounting` `20m42s`）
- 权限与资金边界：**`execution_eligible: false`、`release_permitted: false`、`promotion_evaluated: false`、`counts_toward_direct_5bps_gate: false`**。本轮未部署合约、未签名广播主网交易、未产生付费 RPC 支出（`rpc_cost_usd = 0`），原直连三池静态 **5 bps** 验收门禁严格未变。

## 1. 工程升级清单（三路零冲突并行交付）

### A. 68B/100B 紧凑定宽轻库存执行入口（`95ed1bc`）

- [OasisInventoryBurnExecutor.sol](../../contracts/src/OasisInventoryBurnExecutor.sol) 与 [OasisInventoryBurnExecutor.t.sol](../../contracts/test/OasisInventoryBurnExecutor.t.sol)（32/32 单测 + 3×10,000 轮 fuzz 全通过，Slither `--fail-pedantic` 0 告警）：
  - 在 100% 保持既有入口（`executeInventoryBurn` / `executeInventoryBurnExact` / 双区托管 / 7 槽存储布局）不变的前提下，新增两项固定宽度零动态数组入口：
    - `executeInventoryBurnPacked(uint256 word0, uint256 word1)`（`0x03bc8054`，**68 B** calldata，0 minipools）
    - `executeInventoryBurnPacked1(uint256 word0, uint256 word1, address minipool)`（`0x63a44ce1`，**100 B** calldata，1 minipool）
  - 严格校验 `word1` 保留高位 `[160..255] == 0`（否则 `InvalidPackedParams()`），保留全部安全不变量（单次 `_hotConfig` SLOAD 鉴权/暂停/贿赂上限/暖槽哨兵、EIP-1153 `nonReentrant`、`sentinel > 0` 严格 `balanceOf` 哨兵检查、`minEthOut` / `minNetEthAfterBribe`、防 returnbomb 贿赂转账），并采用 `0x00..0x3f` 内存安全零扩张 scratch-space 内联汇编。
  - **Foundry 隔离单笔交易 Gas 对照（含 21k 基础费 + calldata）**：
    - `0d`：`exact` `59,074` -> `packed (sentinel=1)` **`57,143`（`-1,931 gas`）** -> `packed (sentinel=0)` **`56,321`（`-2,753 gas`）**；
    - `1d`：`exact` `77,143` -> `packed1 (sentinel=1)` **`74,936`（`-2,207 gas`）** -> `packed1 (sentinel=0)` **`74,114`（`-3,029 gas`）**。

### B. 实时主网 Penta-Rust 第 5 路精简裁决接线（`cf41a16`）

- [run_reth_joint_arbiter_shadow.py](../../scripts/run_reth_joint_arbiter_shadow.py)、[replay_reth_joint_arbiter.py](../../scripts/replay_reth_joint_arbiter.py) 与 [test_reth_joint_arbiter_shadow.py](../../tests/unit/test_reth_joint_arbiter_shadow.py)（41/41 通过）：
  - 新增 opt-in `--rust-joint-verdict-mode {off,shadow}`（缺省 `off` 与 Wave 30–37 逐字节兼容），将 Wave 38 亚百微秒 `FastpathBridge.evaluate_reth_joint_block_verdict` 作为第 5 路并发影子校验接入实时采集与离线原字节回放，共享单一懒加载 `FastpathBridge`，完整校验 `decision_sha256`、`winner`（12 字段）、`winning_quote`（7 字段）、全部 `stress_verdicts` 与 `crossovers`（不匹配退出码 `3`、篡改退出码 `2`）。

### C. Osaka 打包实链演练接入与 6/6 Rust 差分核雷达控制台（`fe06993`）

- [run_reth_dynamic_pbs_drill.py](../../scripts/run_reth_dynamic_pbs_drill.py)（新增 `--inventory-call-style {exact,packed}`，支持 68B/100B 严格位域打包与编译产物 ABI 差分校验）、[run_opportunity_radar.py](../../scripts/run_opportunity_radar.py)、[routers_radar.py](../../src/oasis_agent/server/routers_radar.py) 与 [radar.js](../../src/oasis_agent/server/static/radar.js)（616 passed，0 `innerHTML`，全部 6 条 `/api/v1/radar/*` 路由篡改即 HTTP `503`）：
  - 端到端透出 `reth_route_arbiter.rust_parity.joint_verdict`，使雷达控制台升级为 **6/6 Rust 差分核全绿全景监控**（`direct` / `two_hop` / `arbiter` / `joint_block` / `joint_verdict` + `opportunity_lifecycle`）。

## 2. Aleph 三项真实以太坊主网与全栈实测结果（全部 `rpc_cost_usd = 0`）

### A. 同一以太坊主网块 Docker Osaka Anvil 实链对照：`exact` (260B) vs `packed` (68B)（主网块 `26,740,319`）

- 固定区块：`26,740,319`（`0xe069770f…`，`USD 0` PublicNode，Aave v3 `aEthrETH` 非 DEX 供资，4/4 双引擎 Rust 共识 `158 us`，0 自竞价冲突，四账户全 `0 wei` 残差、`1 wei` 暖槽哨兵保留、`all_three_paths_executed_onchain = true`）：
  - `exact` 产物 `2676a882…`：`executeInventoryBurnExact`（260 B）实测 **`150,095 gas`**；
  - `packed` 产物 `a0d85164…`：**`executeInventoryBurnPacked`（68 B）实测 `148,164 gas`** — 同块精确净省 **`-1,931 gas`**（与 Foundry 隔离测得的 `-1,931 gas` 逐单位一致，较 Wave 38 `150,211 gas` 下降 **`-2,047 gas`**），距主导对手 `0x000000003f64...`（`144.5k` 0d）缩小至 **`+3.66k gas`** 且保留完整双区托管与安全守卫。
  - **全三执行器同块实测 vs 82/84 轮全网实测分位（`967` 笔唯一原始收据，`unknown_base_fee_count = 0`）**：
    - **`inventory` (`executeInventoryBurnPacked`, `148,164 gas`)** vs `inventory_only`（`n=610`，中位 `274,035` / p25 `193,674`）：省 **`-125,871 gas`（`-45.93%`）**、较 p25 省 **`-45,510 gas`（`-23.49%`）**；
    - **`atomic_ekubo` (`195,111 gas`)** vs `direct_eth_reth`（`n=120`，中位 `352,081` / p25 `267,383`）：省 **`-156,970 gas`（`-44.58%`）**、较 p25 省 **`-72,272 gas`（`-27.02%`）**；
    - **`atomic_wsteth_two_hop` (`272,391 gas`)** vs `wsteth_two_hop`（`n=67`，中位 `419,655` / p25 `357,640` / 最低 `285,391`）：省 **`-147,264 gas`（`-35.09%`）**、较 p25 省 **`-85,249 gas`（`-23.83%`）**、**低于全网 6.9 天最低实测 `-13,000 gas`（`-4.55%`，`beats_mainnet_min = true`）**。

### B. 30 块真实以太坊主网 Penta-Rust 同块实测：`Python` vs `5-FFI` vs `Full 1-FFI` vs `Slim-Verdict 1-FFI`（`181` 请求，`USD 0`）

- 区块范围：`26,740,331..26,740,360`（`--confirmations 1`，挂载 455 块生命周期模型 `594176f6…`，全部 30 块由 `wsteth_two_hop` 自然胜出）。
- 产物：`reth-penta-rust-verdict-wave39-30blk-20261230`（`plan_sha256 = e2db79d5…`、`shadow_report_sha256 = 24bf5292…`、`verified_replay_sha256 = 605bef3c…`、`blocks_verified = 30/30`、`zero_wei_replay_verified = true`、`self_bid_collisions_admitted = 0`）。
- **同一 30 个真实主网块四路实盘耗时对照（全部 5 路 Rust 差分均为 `0` 误差）**：

| 评估路径 | 单块中位耗时 | 30 块累计耗时 | 相对 Python 提速 | 差分核验范围 |
| --- | --- | --- | --- | --- |
| 纯 Python 基线 | `7,694 us`（`72 + 7,275 + 357`） | `231,960 us` | `1.00×` | 基准实现 |
| Wave 35 拆分 5 次独立 FFI | `632 us`（`123 + 313 + 196`） | `20,185 us` | `11.49×`（总计） | `90` 池 + `570` 档 + `30/120/30` `0` 误差 |
| Wave 37 完整 1 次 Single-FFI (`joint_block`) | `364 us` | `11,871 us` | `21.14×`（中位） / `19.54×`（总计） | 全管线 0 wei + `decision_sha256` `0` 误差 |
| **Wave 39 精简裁决 1 次 Single-FFI (`joint_verdict`)** | **`167 us`** | **`5,166 us`** | **`46.07×`（中位） / `44.90×`（总计）** | **`30` 主决策 + `120` 压力 + `30` 临界点 + 全部报价/胜者字段 `0` 误差（较完整 1-FFI 再降 `-54.1%` / 较 5-FFI 降 `-74.4%`）** |

### C. 82/84 轮（`97.61%`）战役刷新、打包三执行器结项与 6/6 Rust 雷达 FastAPI 6/6 实测（零 RPC）

- `PID 17609` 连续稳定运行 `6-10:01:00` 零干扰，推进至 **82 / 84 轮（`97.61%`，`49,506` 零缺口主网块 `26,690,312..26,739,817`、`967` 笔唯一原始收据、`797` 笔守恒核验、`1,985.6636 rETH` 销毁 / `2,340.1481 ETH` 赎回、`1,639 / 3,500` 请求、`USD 0`）**。
- 刷新链条：`dashboard`（`fec36bb7…`）-> `attribution`（`8dc6ded9…`）-> **Wave 39 82 轮打包三执行器结项** `reth-campaign-closeout-wave39-82runs-packed-20261230.json`（`report_sha256 = 838e939c…`，真实 `baseFee` 单调性进一步走强：`<0.1 Gwei` `61.25%` -> `0.3–0.6` `74.46%` -> `0.6–1.5` **`78.57%`**，`wsteth_eliminated_above_0_6_gwei = true`，`burn_size_direct_whale_share_bps = 0`，`inventory_zero_priority_share_bps = 4803`）-> **Wave 39 8 产物 6/6 雷达** `opportunity-radar-wave39-6of6-packed-20261230`（`radar_report_sha256 = e963d270…`，`evidence_manifest.json` 14 项 SHA-256 哈希绑定）。
- FastAPI 只读控制台 **6/6** `/api/v1/radar/*` 路由实测 HTTP `200`：**`6/6` Rust 差分核全部 `0` 误差**（`direct` / `two_hop` / `arbiter` / `joint_block` / `joint_verdict` + `opportunity_lifecycle`），`closeout_runs_completed = 82`、`closeout_all_three_paths = true`、`closeout_inv_gas = 148164`。

## 3. 本地全量与安全验收结果（`95ed1bc`）

| 验收项目 | 结果 |
| --- | --- |
| `CARGO_NET_OFFLINE=true make rust-check` | **通过**（**126/126** 单元测试，`clippy -D warnings` 0 告警） |
| `make check`（Solidity + Ruff + Mypy + Pytest + 前端） | **通过**（Foundry **241** 合约测试 [219 + 22]、Python **9,808** 测试 + **138** 子测试、前端 **12** 本地模块链接全通过，仅保留 10 条既有 `os.fork()` 弃用提示） |
| Wave 39 5 核心 Python 文件 `mypy --strict --explicit-package-bases` | **0 错误** |
| `make contract-security-check`（Slither `--fail-pedantic`） | **0 告警**（115 合约 / 94 检测器） |
| `make security-check`（`pip-audit` + `bandit --ignore-nosec` + `check_secrets`） | **0 漏洞 / 0 问题**（**259,204 LOC**）/ 密钥门禁通过 |
| `make live-deployment-check profit-deployment-check` | **通过**（`execution_eligible: false`） |
| GitHub Actions CI (`52667889359`) | **首次推送 4/4 全绿**（连续 13 个 Wave 27–39 全绿） |

## 4. 下一步安全推进建议

1. 待 PR #7 文档 CI 全绿后合入 `main`。
2. `PID 17609` 距 **84 / 84 轮 7.00 天整窗**仅余最后 2 轮（预计约 2 小时完成）：完成后即可零 RPC 一键封存 **7.00 天完整 84/84 轮终版结项报告**并刷新 8 产物 6/6 雷达；全链路严格保持 `execution_eligible: false`、`release_permitted: false` 及原直连 5 bps 验收门禁隔离不变。
