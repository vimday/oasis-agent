# Wave 41 · PR #8 主干合入、`264,170 gas` 全三路紧凑执行器、30 块主网 Hexa-Rust（`50.71×` 规模择优）与 84/84（7.07 天）终极结项及 7/7 雷达实证

- 日期：2026-12-30
- 主干合入记录：PR [#8](https://github.com/vimday/oasis-agent/pull/8)（Wave 40，CI [`52677225803`](https://github.com/vimday/oasis-agent/actions/runs/52677225803) 首次推送 4/4 全绿、PR 检查 8/8 全绿）已合入 `origin/main`（合并提交 `12ffe82`）。
- 本轮分支：`wave41/packed-2hop-live-size-sweep-and-7d-final`（基于合并后的 `origin/main` `12ffe82`；未改动本地主工作区并行未提交变更）
- 核心代码提交：
  - `af12651` — `feat(reth,shadow): wire opt-in single-FFI multi-size Rust sweep mode and replay (Hexa-Rust)`
  - `4c61475` — `feat(closeout,radar,console): wire 7/7 Rust size_sweep parity and 7.00-day (84/84) window certification`
  - `9b513b9` — `perf(contracts,pbs): add 164B packed wstETH 2-hop atomic burn and packed drill support`
- GitHub Actions CI：[`52686395945`](https://github.com/vimday/oasis-agent/actions/runs/52686395945)（`9b513b9`，**首次推送 4/4 全绿**，连续 **15 个 Wave 27–41 全绿通关**：`Rust fastpath kernel` `1m2s`、`Profit-engine deployment confinement` `2m21s`、`Solidity hook` `2m34s`、`Python safety and accounting` `17m49s`）
- 权限与资金边界：**`execution_eligible: false`、`release_permitted: false`、`promotion_evaluated: false`、`counts_toward_direct_5bps_gate: false`**。本轮未部署合约、未签名广播主网交易、未产生付费 RPC 支出（`rpc_cost_usd = 0`），原直连三池静态 **5 bps** 验收门禁严格未变。

## 1. 工程升级清单（三路零冲突并行交付）

### A. 164B 紧凑定宽原子 `wstETH` 两跳执行入口与全三路 Packed 演练器（`9b513b9`）

- [OasisAtomicRethBurnExecutor.sol](../../contracts/src/OasisAtomicRethBurnExecutor.sol) 与 [OasisAtomicRethBurnExecutor.t.sol](../../contracts/test/OasisAtomicRethBurnExecutor.t.sol)（**54/54** 通过，含 10,000 轮 fuzz；全套 Foundry **253/253** 通过；Slither `--fail-pedantic` **0 告警**）：
  - 在 100% 保持全部既有入口、回调、存储布局与安全守卫不变前提下，新增 0-minipool 无钩子定宽紧凑入口 `executeAtomicBurnWstethTwoHopPacked(bytes32 ekuboPoolConfig, uint256 word0, uint256 word1, uint256 word2, uint256 word3)`（**164 B** calldata，较 580 B 动态结构体减少 **`-71.7%`**），保留位（`word0[239..255]` / `word3[224..255]` -> `InvalidPackedParams()`）与 `uniV4TickSpacing`（`1..32767`）强校验、单次 `_hotConfig` SLOAD、EIP-1153 `nonReentrant` + `_CB_TWOHOP_EKUBO` -> `_CB_TWOHOP_UNIV4` 双回调闸门及 0 wei 中间残差守卫。
  - 抽取共用内部辅助函数后，合约运行字节码反较 Wave 40 **缩减 `-1,389 B`** 至 **`20,972 B`**（initcode `21,909 B`，EIP-170 裕度拓宽至 **`3,604 B`**）。Foundry 稳态 0d 实测 `WstethTwoHop` 省 **`-7,640 tx gas`**（`-8,299 call gas`），`Ekubo` 省 **`-2,488 tx gas`**（`-3,000 call gas`）。
- [run_reth_dynamic_pbs_drill.py](../../scripts/run_reth_dynamic_pbs_drill.py) 与 [test_reth_dynamic_pbs_drill.py](../../tests/unit/test_reth_dynamic_pbs_drill.py)（**25/25** 通过，含真实编译 Osaka Anvil 全三路 packed E2E）：
  - 新增 `pack_atomic_wsteth_two_hop_words` / `encode_atomic_wsteth_two_hop_packed_calldata`（164B 严格编解码、溢出/保留位/非空 minipool/hooks 拒绝），扩展 `--atomic-call-style packed` 使全部三条执行路径（`executeInventoryBurnPacked` `68 B`、`executeAtomicBurnEkuboPacked` `100 B`、`executeAtomicBurnWstethTwoHopPacked` `164 B`）同块全紧凑执行，缺省 `struct` 100% 兼容。

### B. 实时主网 Hexa-Rust 第 6 路单次 FFI 跨规模扫描与离线回放（`af12651`）

- [run_reth_joint_arbiter_shadow.py](../../scripts/run_reth_joint_arbiter_shadow.py)、[replay_reth_joint_arbiter.py](../../scripts/replay_reth_joint_arbiter.py) 与 [test_reth_joint_arbiter_shadow.py](../../tests/unit/test_reth_joint_arbiter_shadow.py)（**47/47** 通过）：
  - 接入 opt-in `--rust-size-sweep-mode {off,shadow}`（**Hexa-Rust 第 6 路**）与 `--sweep-sizes-reth`（默认 `0.05,0.1,0.25,0.5,1,2,5` rETH，当区块含 EIP-4895 父块预测规模时自动注入），在逐块影子采样及零 RPC 离线回放中将 `FastpathBridge.evaluate_reth_joint_block_size_sweep` 与 Python 纯整数参考逐档比对（含 `decision_sha256`、`best_size_reth_wei`、`best_route_family`、`optimal_beats_fixed_probe`、`optimal_net_gain_over_fixed_wei`）。

### C. 7.00 天窗口正式认证结项与 7/7 Rust Parity 全景雷达控制台（`4c61475`）

- [build_reth_campaign_closeout.py](../../scripts/build_reth_campaign_closeout.py)、[run_opportunity_radar.py](../../scripts/run_opportunity_radar.py)、[routers_radar.py](../../src/oasis_agent/server/routers_radar.py)、[radar.js](../../src/oasis_agent/server/static/radar.js) 及 4 套测试文件（**676/676** 通过，前端 12 本地模块 0 `innerHTML`）：
  - 结项生成器提取并封签 `forward_event_span_seconds` 与 `seven_day_window_satisfied`（严格要求 `runs_completed >= target_runs`、`zero_gap_verified == true` 且 `forward_event_span_seconds >= 604_800`），前后兼容 16/18 键 schema 并识别全三路 packed 演练路径与 `calldata_bytes`。
  - 机会雷达、6 条 `/api/v1/radar/*` FastAPI 接口与纯 DOM 控制台接入 `reth_route_arbiter.rust_parity.size_sweep`（**7/7 Rust Parity：Hexa 6 路 + Lifecycle 1 路**）与 `7.00-Day Window Certified` 认证徽章，任意篡改或浮点数注入均在全部 6 条接口 fail-closed 返回 HTTP `503` 并清空陈旧 DOM。

## 2. Aleph 三项真实以太坊主网与历史性 84/84（7.07 天）终极实证（全部 `rpc_cost_usd = 0`）

### A. 同块 Docker Osaka Anvil 全三路 Packed vs Struct 实链对照（块 `26,741,022`，`0x783909d6…`，`USD 0` PublicNode）

- 组 A（`struct + exact, s=1`，`report_sha256 = d1a43c76ffd3ca65bc1c94de727a28091b853c22cad6669536a7de3a0a21a4b0`）vs 组 B（**全三路 Packed, `s=0`**，`report_sha256 = e11f6e230aa7f2e1fcb12c0bdf60f8fc549fd7ccb1d64d2ffe726fac0d76f2d6`，`all_scenarios_passed = true`、`all_invariants_passed = true`、`all_three_paths_executed_onchain = true`、4/4 Rust 共识中位 `153 us`、`0` 自竞价冲突入账 / 拦截 `6` 次冲突、四账户 `0 wei` 残差）：

| 执行器路径 | Struct / Exact Gas | Wave 41 Packed (`s=0`) Gas | 同块净省 Gas (Calldata) | 7.07 天主网中位 (`n`) | 较主网中位节省 | 较主网最低实测 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `atomic_wsteth_two_hop` | `271,810` (`580 B`) | **`264,170`** (`164 B`) | **`-7,640`** (`-71.7%`, 与 Foundry 0 差) | `441,498` (`76`) | **`-177,328` (`-40.16%`)** | **`-21,221` (`-7.43%`, `beats_mainnet_min = true`)** |
| `atomic_ekubo` | `195,160` (`356 B`) | **`192,672`** (`100 B`) | **`-2,488`** (`-71.9%`, 与 Foundry 0 差) | `352,081` (`128`) | **`-159,409` (`-45.27%`)** | `+14,653`（vs `178,019`） |
| `inventory` | `150,095` (`260 B, s=1`) | **`147,395`** (`68 B, s=0`) | **`-2,700`** (`-73.8%`) | `275,012` (`620`) | **`-127,617` (`-46.40%`)** | `+10,246`（vs `137,149`，距裸对手 `144.5k` 仅 `+2.90k`） |

### B. 30 块真实以太坊主网 Hexa-Rust 实时采集与零 RPC 回放（块 `26,741,033..26,741,062`，`200` 次免费 RPC，`USD 0`）

- 实时采集 `reth-hexa-rust-size-sweep-wave41-30blk-20261230/shadow_report.json`（`plan_sha256 = 2dd49d52…`，`report_sha256 = 038b2060…`，`0` 故障，`0` 自竞价冲突）+ 零 RPC 离线回放 `verified.json`（`report_sha256 = 8d30bb9e…`，`zero_wei_replay_verified = true`）：
  - **6/6 仲裁 Rust 引擎 0 误差全通过**：`direct`（`90/90` 池 `0 wei`）、`two_hop`（`570/570` 档 `0 wei`，中位 `328 us`）、`arbiter`（`30` 主决策 / `120` 压力 / `30` 临界点 `0` 差，中位 `192 us`）、`joint_block` 完整 1-FFI（中位 `394 us` vs Python `7,975 us` = `20.24×`）、`joint_verdict` 精简 1-FFI（实时中位 **`170 us`** / 离线回放 **`150 us`** vs `7,910 us` = 累计 **`49.64×`**，实时累计 `48.86×`）、**`size_sweep` 7 档单次 FFI（`30/30` 块、`210/210` 档 0 误差，实时中位 `174 us` / 回放 `164 us` vs Python `1,735 / 1,637 us` = `9.89× / 9.88×`）**。
  - **实盘跨规模择优经济发现（仅影子理论评估，非可执行收益承诺）**：
    - 静态 `0.10 rETH` 探针下 `route_win_counts = {direct_single: 20, wsteth_two_hop: 10}`，影子预期净收益中位数为 `0.00182005 ETH`（`1,820,049,071,658,532 wei`）。
    - 动态 7 档扫核 `[0.05..5.0] rETH` 在 **30/30（100%）** 实时主网块上均超越静态 `0.10 rETH` 探针，最优解全部落在 `q* = 5.00 rETH`（`wsteth_two_hop`），影子预期净收益中位数达 **`0.09230164 ETH`**（`92,301,639,401,200,001 wei`，中位净增量 `+0.09039216 ETH`，理论放大 **`50.71×`**）。
    - 重要研究边界：当前 7 档扫描尚未把实时链上 Rocket Pool `RocketDepositPool.getBalance()` 与协议可赎回上限作为动态上界截断 `q*`，也不含竞争对手抢跑消耗；将链上可烧容量约束接入 `size_sweep` 上界是 Wave 42 的直接实证方向。

### C. 历史性 84/84 轮（7.07 天）零断点主网战役收官与 7/7 Rust Parity 雷达实测（`USD 0`）

- **原账本零断点收官记录（透明记账）**：持续运行 `6d 12h+` 的 `PID 17609` 于 `2026-12-30T05:26:22Z` 正常退出；因 Run 43 曾发生一次 `HTTP 429` 恢复重试同时计入 `runs_done`（`runs_done = 84` 而 `ok_runs = 83`、`forward_event_span_seconds = 603,900 s`，距 7.00 天仅差 15 分钟），在确认 `PID 17609` 已安全退出且原账本 `campaign.sqlite3` 仍余 `180 / 3,500` 免费配额后，严格沿用同一原账本、同一 `--campaign-max-requests 3500` 与同一 `https://eth.drpc.org` 执行最后一段连续采集 `runs/0084-26740413-26741031`（`148` 笔销毁、`15` 份收据、`24` 次免费请求、`panel_sha256 = 9134b2ce…`，原账本预留 `3,360 / 3,500`、累计实耗 `1,686`、**`USD 0`**），零断点收官。注：`refresh_reth_burn_campaign_analytics` 因 `campaign_state.json` 终止说明记录 `max runs 85 reached`（含 Run 43 1 次重试），在内部阶段检查中标注 `max_runs = 85 / ok_runs = 84`，而结项器按 `target_runs = 84` 正式认证全部 84 段连续 `ok_runs`（`0` 缺口、`611,520 s >= 604,800 s`）。
- **7.07 天完整主网终极结项**（零 RPC 生成，`reth-campaign-closeout-wave41-84runs-7day-final-20261230.{json,md}`，`report_sha256 = f4a86057a051594deb6696f9e198cff09307776711ac43055f0454b42221344c`；上游 `dashboard_sha256 = 47cf536e…`、`attribution_sha256 = 0ab698f2…`）：
  - **7.00 天窗口正式认证**：**`seven_day_window_satisfied = true`**，`runs_completed = 84 / 84`（`100.00%` / `10000` bps），`campaign_complete = true`，`zero_gap_verified = true`，连续覆盖 **`50,720` 个主网区块**（`26,690,312..26,741,031`），事件跨度 **`611,520 s`（7 天 1 小时 52 分 = 7.07 天）**。
  - **全 7.07 天主网实证样本**：`3,531` 笔销毁事件、`997` 笔唯一收据（`824` 笔守恒核验、`84/84` 原始日志核验、`0` 笔未知 `baseFee`）、累计销毁 **`2,007.3470 rETH`**、赎回 **`2,365.7077 ETH`**。
  - **真实 `baseFeePerGas` 区制与鲸鱼行为定律（997 笔完整收据）**：
    - `inventory_only` 随真实 `baseFeePerGas` 严格单调攀升：`<0.1 Gwei` `60.02%`（410/683）-> `0.1–0.3` `64.82%`（164/253）-> `0.3–0.6` `74.46%`（35/47）-> `0.6–1.5` **`78.57%`**（11/14，**`inventory_share_rises_with_base_fee = true`**）。
    - `wsteth_two_hop` 在 `>= 0.6 Gwei` 彻底归零（`0/14`，**`wsteth_eliminated_above_0_6_gwei = true`**）。
    - `>= 1.0 rETH` 鲸鱼销毁中直连 ETH/rETH 池占比 **`0.00%`（`0 / 66`）**；`wsteth_two_hop` 相对 `direct_eth_reth` 成交量比达 **`6.3963×`**。
    - 竞价通道分化：`inventory_only`（`n=620`）`47.41%` 走 `0 wei` priority fee（`coinbase.transfer` 代理，中位 `0.010 Gwei`），而 `direct_eth_reth`（`n=128`）与 `wsteth_two_hop`（`n=76`）分别仅 `7.81%` / `7.89%`（中位 `0.447` / `0.360 Gwei`）。
- **Wave 41 7/7 Rust Parity + 84/84 认证机会雷达**（零 RPC 生成，`opportunity-radar-wave41-7of7-84runs-7day-final-20261230`，`radar_report_sha256 = 6a854329c7c0773e8bc583fadbc9ce6b544f08a8d9dc5dcc974a974c6a047739`）：
  - 集成 9 类封签上游产物，FastAPI 全部 **6/6** `/api/v1/radar/*` 路由实测 HTTP `200`，**7/7 Rust 差分核**（`direct`、`two_hop`、`arbiter`、`joint_block`、`joint_verdict`、`size_sweep` + `opportunity_lifecycle`）`all_matched = true`、`total_mismatches = 0`，`seven_day_window_satisfied = true`。
  - 实测篡改 `closeout.seven_day_window_satisfied` 与 `arbiter.rust_parity.size_sweep.total_mismatches` 均在全部 **6/6** 路由 fail-closed 返回 HTTP `503`。

## 3. 本地全量与安全验收结果（`9b513b9`）

| 验收项目 | 结果 |
| --- | --- |
| `make check`（Foundry + Ruff + Mypy + Pytest + 前端） | **通过**（Foundry **253** 合约测试、Python **9,890** 测试 + **138** 子测试、前端 **12** 本地模块链接全通过，仅保留 10 条既有 `os.fork()` 弃用提示） |
| `FOUNDRY_PROFILE=ci forge test --match-path test/OasisAtomicRethBurnExecutor.t.sol`（10k fuzz） | **54/54 通过**（运行字节码 `20,972 B`，EIP-170 裕度 `3,604 B`） |
| Wave 41 6 核心 Python 文件 `mypy --strict --explicit-package-bases` | **0 错误** |
| `make contract-security-check`（Slither `--fail-pedantic`） | **0 告警**（115 合约 / 94 检测器） |
| `make security-check`（`pip-audit` + `bandit --ignore-nosec` + `check_secrets`） | **0 漏洞 / 0 问题**（**262,756 LOC**）/ 密钥门禁通过 |
| `make live-deployment-check profit-deployment-check` | **通过**（`execution_eligible: false`） |
| GitHub Actions CI ([`52686395945`](https://github.com/vimday/oasis-agent/actions/runs/52686395945)) | **首次推送 4/4 全绿**（连续 15 个 Wave 27–41 全绿，含完整编译 Rust 差分与 Anvil E2E） |

## 4. 下一步安全推进建议

1. 待 PR #9 文档 CI 全绿后合入 `main`。
2. **Wave 42 重点方向（继续严格保持 `execution_eligible: false`、`release_permitted: false` 及原直连 5 bps 门禁隔离）**：
   - **链上可烧容量截断 `size_sweep`**：把 Rocket Pool `RocketDepositPool.getBalance()` 与 `rETH.getTotalCollateral()` 实时只读查询接入 `evaluate_reth_joint_block_size_sweep` 上界（`q* <= min(available_burn_capacity, sweep_max)`），消除无界 `5.0 rETH` 理论放大偏差，得到受真实协议流动性约束的可达最优规模分布。
   - **生产级 `AtomicBurnWstethTwoHopPacked` / `AtomicBurnEkuboPacked` PBS 信封库化**：把 Wave 40–41 已在主网分叉实证的 100B / 164B 紧凑编码沉淀进 `src/oasis_agent/fastpath/pbs_bundle.py`，统一三大执行器（`68B` + `100B` + `164B`）的纯整数脱敏信封构建与 `verify_decision_with_rust_joint_verdict` 锁前双引擎校验。
   - **EIP-4895 真实父块预判 + 多块竞争存活实采**：结合实盘 `RocketDepositPool` 余额变化与父块 minipool 分账预测规模，实测动态 `q*` 跨区块衰减与竞争到达时间。
