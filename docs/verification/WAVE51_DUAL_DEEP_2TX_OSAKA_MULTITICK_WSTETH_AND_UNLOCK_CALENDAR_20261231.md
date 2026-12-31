# Wave 51 · PR #18 主干合入、主网块 `26,748,313` 同块全三池多 Tick 深度直采（`wstETH` 两跳 `30/30` 实证）、零改字节码 `2-tx` 顺序双深池 Osaka EVM 实链通关（与离线模型 6 位小数吻合）、Saturn-1 六态解锁日历与 21 产物雷达

- 日期：2026-12-31
- 主干合入记录：PR [#18](https://github.com/vimday/oasis-agent/pull/18)（Wave 50，代码 CI [`52894546911`](https://github.com/vimday/oasis-agent/actions/runs/52894546911) 4/4 全绿、PR 检查 8/8 全绿）已合入 `origin/main`（合并提交 `302f871`）。
- 本轮分支：`wave51/dual-deep-osaka-2tx-multitick-wsteth-and-calendar-watch`（基于合并后的 `origin/main` `302f871`；未改动本地主工作区并行未提交变更）
- 核心代码提交：
  - `ba52d5c` — `feat(reth): add 4-call Multicall3 wstETH two-hop multi-tick pool snapshot probe`
  - `a007a45` — `feat(reth): add zero-RPC Saturn-1 unlock calendar state machine and transition verifier`
  - `9a6b4e2` — `feat(reth,radar): add 2-tx dual-deep Osaka drill and wire 20th & 21st radar artifacts`
  - `83f0898` — `test(reth): check __future__ imports via AST to satisfy code standard gate`
- GitHub Actions CI：[`52913537045`](https://github.com/vimday/oasis-agent/actions/runs/52913537045)（`83f0898`，**4/4 全绿**，连续 **25 个 Wave 27–51 全绿通关**：`Rust fastpath kernel` `57s`、`Solidity hook` `1m45s`、`Profit-engine deployment confinement` `2m12s`、`Python safety and accounting` `18m52s`）
- 权限与资金边界：**`execution_eligible: false`、`release_permitted: false`、`promotion_evaluated: false`、`counts_toward_direct_5bps_gate: false`**。本轮未修改合约字节码、未部署合约、未签名广播主网交易、未产生付费 RPC 支出（`rpc_cost_usd_micros = 0`），原直连三池静态 **5 bps** 验收门禁严格未变。

## 1. 工程升级清单（三路零冲突并行交付）

### A. 零改合约字节码主网 Osaka Anvil `2-tx` 顺序双深池实链演练与第 20 / 21 类封签雷达产物（`9a6b4e2`）

- 新增 [run_reth_dual_deep_2tx_osaka_drill.py](../../scripts/run_reth_dual_deep_2tx_osaka_drill.py) 与 [test_run_reth_dual_deep_2tx_osaka_drill.py](../../tests/unit/test_run_reth_dual_deep_2tx_osaka_drill.py)（schema `oasis.reth-dual-deep-2tx-osaka-drill.v1`，**10/10** 通过含 ABI 选择器对齐与 23 项篡改矩阵、`mypy --strict` 0 错，**0 字节 Solidity 合约改动**）：
  - 在同一确认主网分叉块与严格 `evm_snapshot` / `evm_revert` 隔离下扫描多档合成巨鲸涌入（默认 `24,48,72 ETH`，诚实标注 `real_state_only: false`），直接对链上已编译的 `OasisAtomicRethBurnExecutor` 通过只读 `eth_call` 无模型误差求解最优拆单，并同态执行三组策略：`ekubo_direct_only_1tx`（100 B）、`wsteth_two_hop_only_1tx`（164 B）与同块 `dual_deep_sequential_2tx`（`evm_setAutomine(false)` + 连续 Nonce `n`/`n+1` + `evm_mine`，顺序执行 100 B Ekubo 与 164 B `wstETH` 两跳）。
  - 逐笔验证 `status == 1`、严格同块打包、每笔恰好 1 次 `TokensBurned`（双交易共 2 次）、0 wei 全资产残差、三池完全无共享冲突（`Ekubo Direct != wstETH Leg1 != wstETH Leg2`）及多档 `baseFee` 下净利对照与反事实 `1-tx` 省 Gas 上界（标注 `counterfactual_only: true`）。
- [run_opportunity_radar.py](../../scripts/run_opportunity_radar.py)、[routers_radar.py](../../src/oasis_agent/server/routers_radar.py) 与 [radar.js](../../src/oasis_agent/server/static/radar.js)（**1,083/1,083** 雷达/API/前端/2-tx 演练测试通过，12 模块 0 `innerHTML`）：
  - 接入第 **20** 类可选封签产物 `--reth-dual-deep-whale-json`（`reth_dual_deep_whale` + `reth_dual_deep_whale_sha256`）与第 **21** 类 `--reth-dual-deep-2tx-drill-json`（`reth_dual_deep_2tx_drill` + `reth_dual_deep_2tx_drill_sha256`），清单扩展至 **30 项**；原始哈希或重签清单后的语义篡改均触发全部 **6/6** `/api/v1/radar/*` 路由 fail-closed 返回 HTTP `503`。

### B. 4 次免费主网 `Multicall3` `wstETH` 两跳多 Tick 深度快照探针（`ba52d5c`）

- 新增 [probe_reth_wsteth_pools_snapshot.py](../../scripts/probe_reth_wsteth_pools_snapshot.py) 与 [test_probe_reth_wsteth_pools_snapshot.py](../../tests/unit/test_probe_reth_wsteth_pools_snapshot.py)（schema `oasis.reth-wsteth-pools-snapshot.v1`，**17/17** 通过、`mypy --strict` 0 错）：
  - 仅需 **4 次免费公共 JSON-RPC 请求**（`eth_getBlockByNumber` + 三轮带 `getBlockNumber()` / `getLastBlockHash()` 同块防漂移守卫的 `Multicall3.aggregate3`），同块完整捕获 Leg 1 **Ekubo Core `ETH/wstETH`**（`0xb89fdd4f…`，`sload` 向下步进 32 槽）与 Leg 2 **UniV4 `wstETH/rETH` 主池（`0xf24af07c…`）及副池（`0x5a28ed79…`）**的 `StateView.getTickBitmap` 与精确初始化 Tick 流动性；
  - 落盘前自动通过 `parse_wsteth_pools_snapshot(..., verify_report_sha256=True)` 闭环自检，可直接作为 `--wsteth-pools-json` 喂入 `scripts/analyze_reth_dual_deep_whale.py`（`wsteth_curve_source == "explicit_pool_snapshot"`），彻底消除常数乘积外推假设。

### C. 零 RPC Saturn-1 信标链 + 执行层六态解锁日历状态机与迁移核验器（`a007a45`、`83f0898`）

- 新增 [reth_saturn_unlock_calendar.py](../../src/oasis_agent/fastpath/reth_saturn_unlock_calendar.py)、[build_reth_saturn_unlock_calendar.py](../../scripts/build_reth_saturn_unlock_calendar.py) 与 [test_reth_saturn_unlock_calendar.py](../../tests/unit/test_reth_saturn_unlock_calendar.py)（schema `oasis.reth-saturn-unlock-calendar.v1`，**35/35** 新测、96/96 关联测试通过、`mypy --strict` 0 错，纯整数 0 浮点/0 `assert`/0 网络）：
  - 强关联校验 Wave 49 执行层退出探针与 Wave 50 信标链倒计时（默认严格校验 `exit_unlocks_sha256` 一致），实现全部 6 项生命周期状态（`slashed_long_delay` / `exiting_scheduled` / `imminent_window_lt_24h` / `beacon_withdrawable_awaiting_final_proof` / `execution_unlocked_callable` / `distributed_or_drained`，外加 `unknown_far_future`）、5 级自适应轮询间隔（`12s / 300s / 3,600s / 21,600s / 86,400s`）、Wave 48 `1d` `301,246 gas` 盈亏平衡 `baseFee`、封顶 `projection_only: true` 蓄能外推及单调时间窗口下的状态迁移差分。

## 2. Aleph 四项真实以太坊主网实证与同块六位小数闭环核验（全部 `USD 0`）

### A. Proof 1：主网块 `26,748,313`（`0x317909db…`）全三池同块多 Tick 实采与双深池拆单模型（`8` 次免费 RPC / `USD 0`）

- **1A — `wstETH` 两跳多 Tick 快照**（`ed04cc5a…`，4 次免费 `Multicall3` / `USD 0`，`rETH` 汇率 `1.178845`）：
  - 实采 Leg 1 `Ekubo ETH/wstETH`（`tick = -224,901`，`L = 1.06×10²⁴`，`4` 初始化 tick）+ Leg 2a `UniV4 wstETH/rETH` 主池（`tick = 855`，**`29/29` 初始化 tick**）+ Leg 2b 副池（`tick = 824`，`1/1` tick）；
  - 真实多 Tick 梯队报价：`1 rETH` `+208 bps`（`1` tick）→ `20 rETH` `+193 bps`（`3` ticks）→ **`80 rETH` `92.803118 ETH`（毛差 `+1.504513 ETH` / `+162 bps`，仅跨越 `5` ticks）**。
- **1B/1C — 同块 `26,748,313` `CL tickBitmap` 实采**（`baf107de…`，4 次免费 `Multicall3` / `USD 0`，Rust 内核 **0 wei 误差 / `405×` 加速**）：实测 `Ekubo ETH/rETH` 32 槽深度 **`70.04 rETH`**。
- **1D — 同块全三池真实多 Tick 双深池拆单分析**（`b94e8155…`，`wsteth_curve_source = "explicit_pool_snapshot"`，`0 RPC`）：
  - **`dual_deep_sequential_2tx` 在 `30 / 30`（`100%`）全部（`24..120 ETH` × `0.05..2.0 Gwei`）单元全面胜出**，首次交叉即提前至 **`24.00 ETH`**（较最优单池多赚 `+0.02716 ETH`），并在 `120.00 ETH`（`101.79 rETH`，`23.90%` Ekubo / `76.10%` `wstETH`）达到净利 **`1.973670 ETH`（较最优单池超额 `+0.156176 ETH`）**；
  - 同时仍维持 **`recommend_new_1tx_contract_entrypoint: false`**（`0` 次胜负翻转，反事实 `1-tx` 最多仅省 `0.000331 ETH < 0.001 ETH`）。

### B. Proof 2：同一主网块 `26,748,313` Docker Osaka Anvil 零改字节码 `2-tx` 顺序双深池实链通关（`3f11aef9…`）

- 全部 **`3/3` 涌入档（`24 / 48 / 72 ETH`）**、`15/15` 全部 `baseFee` 单元均由未修改字节码的同块 `dual_deep_sequential_2tx`（100 B + 164 B）实链胜出，且**全部 5 项链上不变量 `100% True`**（`all_same_block_verified`、`all_two_tokens_burned_verified`、`all_zero_wei_residuals`、`all_pool_disjointness_verified`、`all_invariants_passed`）：

| 涌入规模 @ `0.05 Gwei`（同块 `26,748,313`） | 离线全三池多 Tick 模型（Proof 1D `b94e8155…`） | **实链 Osaka EVM `2-tx` 执行（Proof 2 `3f11aef9…`）** | 实测 `2-tx` 总 Gas（`tx1 + tx2`） | 拆单比例 (Ek/ws) | 较最优单池超额收益 | 模型 vs EVM 偏差 |
| ---: | ---: | ---: | ---: | --- | ---: | ---: |
| **`24.00 ETH`** (`20.36 rETH`) | `0.481787 ETH` | **`0.481788 ETH`** | `210,328 + 301,124 = 511,452` | `46.16% / 53.84%` | **`+0.027162 ETH`** | **`0.000001 ETH`** |
| **`48.00 ETH`** (`40.72 rETH`) | `0.909479 ETH` | **`0.909480 ETH`** | `210,328 + 316,899 = 527,227` | `34.76% / 65.24%` | **`+0.057912 ETH`** | **`0.000001 ETH`** |
| **`72.00 ETH`** (`61.08 rETH`) | `1.296480 ETH` | **`1.296481 ETH`** | `210,328 + 338,063 = 548,391` | `29.51% / 70.49%` | **`+0.090852 ETH`** | **`0.000001 ETH`** |

- **六位小数级零模型误差闭环**：同块离线纯整数多 Tick 数学模型与真实主网 Osaka EVM 字节码执行净利吻合至 **`0.000001 ETH`（`< 0.002 bps`）**，微小差异完全来自 Wave 49 静态 Gas 与本块实测 Gas 的 `12k–49k` 差额；反事实 `1-tx` 省 Gas 上界在 `2.0 Gwei` 下至多 **`0.000306 ETH`**，实链坐实**无需新增 `1-tx` 合约入口**。

### C. Proof 3：Saturn-1 信标链 + 执行层六态解锁日历实测与真实 `710` Slot 迁移差分（`fd87546a…`，`4` 次免费请求 / `USD 0`）

- 基线日历 `t0`（`851e5071…`，slot `15,988,666`）→ 间隔 **2.37 小时（`710` slots / `8,520s`）**后的实时主网信标链复采 `t1`（`16ccfce5…`，slot `15,989,376` / epoch `499,668`，`4` 次免费请求 / `USD 0`）→ 迁移差分日历 `t1`（`fd87546a…`）：
  - 全 4 座观察 Megapool 处于稳定预期态（`exiting_scheduled = 3`、`slashed_long_delay = 1`，`countdown_drift_detected = false`，`state_changes = 0`，`newly_slashed = 0`），全局告警 `info`，自适应建议下次轮询 `6h`（`21,600s` -> `2026-12-31T11:55:35Z`）；
  - 首座解锁窗口 `0x3fe49eae…` 倒计时推进至 **`12d 17h 48m`**（`2027-01-12T23:44:23Z`，当前锁仓 `4.102327 ETH`、盈亏平衡 `136.178 Gwei`、`projection_only` 解锁预测封顶 `14.102327 ETH`），第二座 50 验证者集群 `0x39c3911c…` 推进至 **`14d 02h 27m`**（`2027-01-14T08:22:47Z`，当前 `6.947336 ETH`、盈亏平衡 `230.620 Gwei`）。

### D. Proof 4：Wave 51 21 产物 / 30 键雷达与 FastAPI 6/6 四组原始+语义篡改核验（`2ad28cf4…`，`0 RPC`）

- 雷达输出 `opportunity-radar-wave51-21artifacts-dual2tx-20261231`（`radar_report_sha256 = 2ad28cf4ea7a9326ca8593e8c966332be95891459a6da6815043e0fbb9a345ea`，清单扩展至 **`30` 项**，含第 20 项 `reth_dual_deep_whale_sha256 = b94e8155…` 与第 21 项 `reth_dual_deep_2tx_drill_sha256 = 3f11aef9…`）：
  - FastAPI 全部 **6/6** `/api/v1/radar/*` 路由返回 HTTP `200`，`/api/v1/radar/reth-burn` 完整透出第 20 与第 21 节；
  - 分别对第 20 与第 21 产物执行**未重签原始篡改**与**重签 `radar_report_sha256` 语义篡改**共 4 组测试，均触发全部 **6/6** 路由 fail-closed 返回 HTTP `503`。

## 3. 本地全量与安全验收结果（`83f0898`）

| 验收项目 | 结果 |
| --- | --- |
| `make check`（含 Release Rust 动态库 + Solidity + Ruff + Mypy + Pytest + 前端） | **通过**（Python **10,795** 通过 / 21 项沙箱 Unix 套接字跳过 / **138** 子测试、Foundry **286** 合约测试、Rust **141** 测试、前端 **12** 本地模块，仅保留 10 条既有 `os.fork()` 弃用提示） |
| Wave 51 核心 Python 文件 `mypy --strict --explicit-package-bases` | **0 错误** |
| `make contract-security-check`（Slither `--fail-pedantic`） | **0 告警**（115 合约 / 94 检测器） |
| `make security-check`（`pip-audit` + `bandit --ignore-nosec` + `check_secrets`） | **0 漏洞 / 0 问题**（**319,472 LOC**）/ 密钥门禁通过 |
| `make live-deployment-check profit-deployment-check` | **通过**（`execution_eligible: false`） |
| GitHub Actions CI ([`52913537045`](https://github.com/vimday/oasis-agent/actions/runs/52913537045)) | **4/4 全绿**（连续 **25 个 Wave 27–51** 全绿） |

## 4. 下一步安全推进建议（Wave 52 · `2-tx` 顺序捆绑决策接入联合仲裁器 & Rust 加速、双源主网多 Tick 快照互验与 22 产物日历雷达）

1. 待 PR #19 文档检查全绿后复核并合入 `main`。
2. **Wave 52 三线推进（严格保持 `execution_eligible: false`、`release_permitted: false` 及原直连 5 bps 门禁隔离）**：
   - **路线 1 — 将 `dual_deep_sequential_2tx`（Ekubo Direct + `wstETH` Two-Hop）正式接入联合路由仲裁器与编译态 Rust 核**：鉴于主网块 `26,748,313` 实链证明 `>= 24 ETH` 涌入块下 `2-tx` 顺序双深池即可单笔多赚 `+0.027–+0.156 ETH`，在 `reth_joint_block.rs` / `reth_route_arbiter.py` 中新增零共享池 `2-tx` 组合候选（附带严格总 Gas 扣减与 `0-wei` Python/Rust 逐比特对齐），使单块热路径可实时产出单笔最优或 `2-tx` 双深池最优方案；
   - **路线 2 — 将 `oasis.reth-saturn-unlock-calendar.v1` 与 `oasis.reth-wsteth-pools-snapshot.v1` 接入第 22 / 23 类封签雷达产物及只读控制台**：在控制台雷达页直接展示 4 座锁仓 Megapool 的实时状态机（倒计时 / 自适应轮询间隔 / 迁移差分）与三池多 Tick 深度快照健康度；
   - **路线 3 — 主网历史 20 笔真实 `24 ETH` 鲸鱼全额退出块多块 `2-tx` 实链回放样本扩展（`USD 0`）**：在 Aleph Docker Osaka Anvil 上对 Wave 47 捕获的多个真实 `minipool_full_exit` 历史块抽样执行 `2-tx` 实链回放，评估不同流动性与价差制度下 `2-tx` 相对单池的分布稳定性与尾部成本。
