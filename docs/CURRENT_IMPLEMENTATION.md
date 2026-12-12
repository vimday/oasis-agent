# 当前实现与验证边界

更新：2026-12-12。这里记录已实现能力、已验证结果和待解决问题。发布资格以具体代码、
配置、当前证据和授权为准。历史验收记录适用于其原始范围。

## 当前工作

| 路线 | 已实现 | 发布或研究边界 |
| --- | --- | --- |
| Base ETH/USDC v4 LP canary | 本机 Docker 一键有界入口，独立策略与签名服务，1–3 轮上限，完整配置范围内的 NAV、双源模拟、收据对账、双 STOP 恢复及只读仪表盘 | 已记录两轮真实持有验收。签名路径自 2026-11-29 起停用：owner 把钱包 `0xE653…e97d` 改为多用途，测试交易已把 Base nonce 推进到超出金丝雀结算日志，签名服务会拒绝启动。LP 头寸 3183370 仍在该钱包中。恢复需要先补登这些外部交易，并另行授权。 |
| Base 自主现货 | OKX 热榜、信号、风险与报价，GMGN 可选交叉检查，FOMO 提名接口，回调入场及止损、止盈、跟踪和时间退出的纸面账簿，输入回放及历史收据复核 | 影子模式。原 OKX 组单与广播路径已移除。FOMO 未接入已授权数据。独立 NAV 与风险、交易绑定、双源模拟和结算闭环仍是发布前置条件。 |
| Robinhood v4 LP | 固定区块头寸和报价验证、费用与库存特征、范围决策、现金归因、v4 合约生命周期与原子执行器 | Phase 1 经济研究基准。PONS/USDG 的外部 LP 权限、目标池真实路由与样本外净超额收益仍需证明。 |
| 证据、账本和控制台 | 区块绑定、原始 RPC 回放、SQLite 请求预算和持久风险状态、只读财务状态、研究台只读核验视图（`/api/v1/research/desk` 与评审包原文）和受鉴权的观察任务 | 控制台无法授权交易。日志匹配、显示估值、研究台哈希核验和链上资金对账分别呈现，缺失证据保持未知。 |
| 同链闭环套利 | 固定块末报价、真实收据与块末整笔调用离线复核、V4 新池发现与事件触发的定向报价回放 | Elysium 两块全部 50 笔交易与收据通过[根承诺核验](verification/ELYSIUM_NITRO_COMMITMENTS_20261114.md)，单源块末调用见[案例](verification/ELYSIUM_CYCLE_RESEARCH_20261111.md)。赢家精确 prestate、真实前瞻报价和结算仍缺。 |
| Metric 事件型套利研究 | 有界公开 metadata/depth 采集、哈希绑定的离线回放、整数深度与双池闭环筛选 | 单提供者估算，不是链上报价或执行准入。本轮真实两池六个候选因空深度全部拒绝；成本和资本保持未知。见[本轮验证](verification/METRIC_RESEARCH_20261114.md)和[下一阶段目标](strategies/METRIC_EVENT_RESEARCH.md)。 |
| 多链发现与借贷压力研究 | 按 chain ID 隔离的 Metric 目录；合成抵押/借款循环、HF、cap、深度、利息与先偿还再撤款核算 | Ethereum/Robinhood 目录有响应；Base/Elysium 公开 API 报未知 chain ID，各采集保留为失败。没有部署/收益证明；Binance 事件已纠错。见[后续验证](verification/MULTICHAIN_LENDING_20261114.md)。 |
| Metric / V3 跨 venue 报价 | 固定块、双起点与双顺序的离线报价组合；身份、实际输入、成本、资金和来源校验 | Ethereum 单源观察共 22 次免费读取，首笔 Metric quote 回滚后停止；选择器匹配 `FeedStalled()`，具体原因未证实。0/4 完整报价；无原子模拟或收益证明。见[报价验证](verification/METRIC_V3_QUOTES_20261114.md)。 |
| 公共链观察及 Metric oracle 诊断 | 四链固定来源、原预算、字节回放与 STOP；Base Denim 头部 `timestampMs` 严格校验；immutable provider/runtime/config 和 reference guards 的离线核验 | Ethereum/Base 五合约身份已观察，Robinhood 时间边界缺陷已修正并保留原失败，Elysium 固定哈希调用被拒。原块 15 秒配置已知，feed 仍缺；全为单运营商。见[验证记录](verification/PUBLIC_RPC_AND_METRIC_IDENTITY_20261114.md)与[Denim 观察](verification/BASE_DENIM_HEADER_20261115.md)。 |
| Titan 条件状态观察 | 复用有界公共采集，严格整数时间/序列、状态摘要与相邻快照比较 | 三次真实匿名读取覆盖目标 Metric oracle 和 ETH/USDC 池；属于构块者声明，未应用 override、未验证 canonical base 或可执行收益。见[首次观察](verification/TITAN_STATE_20261114.md)。 |
| Metric 构块 feed 解释 | 源码布局固定、目录字节绑定、17 槽解码、毫秒/秒转换与 feed 冲突检查；接入原离线命令 | 原三份快照的 ETH/USDC 声明在目标时刻均为 4 秒旧；仅声明诊断。源码执行代码排除 immutable/CBOR 后匹配，metadata 不同；未验证目标配置或两腿执行。见[feed 验证](verification/METRIC_BUILDER_FEEDS_20261114.md)。 |
| Metric 父块关联与整笔探针 | 原始 header/Titan 关联；始终回滚的两池完整 swap/回调/还款探针及合成余额验证 | 单源父子块已观察，第二来源传输失败后原范围 6/96 STOP；probe 本地 10 项测试、10,000 fuzz 通过，无真实 pinned fork 或可执行收益证明。见[探针验证](verification/METRIC_ATOMIC_PROBE_20261114.md)。 |
| Metric 探针调用与回滚解析 | 固定计划、完整 immutable runtime 重建、四项调用包、原始字节与 request hash/数量校验 | 四种路线与 Solidity 实际字节一致；67 项新增 Python 拒绝回归，RPC 包装和池仍为合成。无网络入口或真实历史状态证明。见[编解码验证](verification/METRIC_PROBE_CODEC_20261114.md)。 |
| Metric 自有本地节点执行 | 合成 genesis 全账户比对、空 probe 的单次受限 override、实际 IPC、前后 state dump 与子进程退出核对 | 四方向真实本地执行及负例通过，历史输入仍拒绝；另在原部署档案范围补得目标块五 runtime，原账本 18/32。见[本地状态验证](verification/METRIC_LOCAL_STATE_20261114.md)。 |
| Metric 历史状态证明 | Prague 块头哈希、账户/槽 MPT 路径与 runtime 核验，接入只读采集和离线回放 | 两个原块锚重算一致，Anvil 合成证明通过。早期两次公开尝试分别因 429 和证明窗口 STOP。新固定父块的空账户证明见下文。见[状态证明验证](verification/METRIC_STATE_PROOFS_20261114.md)。 |
| Metric 两腿有无 Titan 对照 | 固定真实父状态和目标块参数、探针地址的空账户证明、仅两槽 oracle 覆盖 | [真实模拟对照](verification/METRIC_TITAN_PAIRED_20261114.md) 0/8 完成；回读确认两 feed 从 42/48 秒变为 4 秒，池级两组仍报 `FeedStalled()`。[调用树验证](verification/ETHEREUM_AAVE_METRIC_TRACES_20261114.md)显示覆盖后卡在要求与区块同秒的压缩报价源。加第三槽后四种路径均到第二腿，返回均低于本金。 |
| Aave 历史事件与收据 | 历史索引候选、固定块/hash/交易位置、V3 角色解释、底层转账匹配及块末账户读数 | 62 笔实际收据，60 笔 Pool 事件都匹配底层转账；18 笔借款 11,701 WETH，12 笔还款；起止块末债务均为零。完整资金及收益继续对账。见[历史借还款](verification/AAVE_HISTORICAL_FLOWS_20261114.md)。 |
| Aave 缩放及钱包账本 | 固定指数逐步复核、余额/索引残差与收据转移匹配 | 62 步缩放轨迹期末残差为零，ETH 差额定位到四段。原钱包报告缺 131 笔候选的完整收据，最新缺口见下文。见[钱包对账](verification/AAVE_WALLET_LEDGER_20261114.md)。 |
| Aave Core 冻结与实际 oracle | 带交易位置的冻结收据、父块价格及轮次、两笔买回与解包收据 | USDC/WETH 在 26301183 同时冻结，买回与解包的 WETH 和原生余额差核对通过。净收益仍未知。见[冻结与价格验证](verification/AAVE_FREEZE_ORACLE_20261114.md)。 |
| Aave 借卖再抵押 | 固定交易 value、封闭的余额区段、费用与借贷收据 | 一次 500 ETH 卖出及同额 USDC 再抵押已复核，估值价差 19.11%，包含失败 gas。见[卖出回放](verification/AAVE_SALE_CYCLE_20261114.md)。 |
| Aave 五笔余额约束 | 五笔成功收据和十个固定块末余额、同源索引计数复核 | [五笔优先核验](verification/AAVE_FIVE_PRIORITY_TRACES_20261114.md)覆盖 422.0038 ETH 差额，逐块支持每组只计一次，[独立调用树](verification/ETHEREUM_AAVE_METRIC_TRACES_20261114.md)确认六组各有一条随祖先回滚，五块余额对平。该阶段剩 87.1996 ETH 差额和 126 笔收据。最新对账见下行。 |
| Ethereum 前瞻流与 Aave 钱包对账 | 公共 Titan 流首收、同秒槽与最终块证明、冻结候选收据回放 | [前瞻与对账](verification/METRIC_STREAM_AAVE_WALLET_20261114.md)六个预选 slot 有声明，最终区块同秒 0/6，24 条模拟本金不足。Aave 冻结候选收据 204/204，校正后原生差额为零，完整净 PnL 待归因。 |
| Titan 构块归因与 Aave 结项 | Relay 与官方公钥核对，固定规模双腿；可从仓库重放收据、余额与 trace | Titan 确认块 3，区块末同秒 0/3。18 条规模路线本金不足。Aave 原生余额对平，固定估值有数值，策略净 PnL 保留未知。见[构块归因与案例结项](verification/METRIC_TITAN_BUILDERS_AAVE_CLOSE_20261114.md)。 |
| 事件采集与逐过滤器覆盖 | 原始日志范围导入、持久空块/缺口、重组撤销、批次原子性；按所报高度及固定偏移选择未来块 | [Base 12 块](verification/PROSPECTIVE_EVENT_WINDOWS_20261114.md)三个过滤器观察到 1 Swap、0 Mint、0 Burn；Elysium 8 块六个过滤器为空，原 Base 14/32 停止记录保留。 |
| 持久事件 shadow 队列 | 冻结代码/窗口、覆盖与候选原子提交；租约重投、旧 worker 拒绝、正常 CLI 定向报价、重组同步失效 | [合成演练](verification/CYCLE_OUTBOX_20261114.md)覆盖定向报价和重组；Elysium 真实空窗已进入队列，覆盖完整、无报价任务。实时唤醒另见下一行。 |
| 实时 Swap 定向报价 | 冻结触发、费用模型、等预算轮询、原始证据与独立收据复核 | [双链实测](verification/EVENT_QUOTE_RESULTS_20261114.md)。Base 事件组 2/4 两腿在 750 ms 内，轮询 0/4，八条毛差全负，按门槛关闭固定路线。Elysium 改用匹配池的 Aero MetaQuoter，三腿报价两组各 4/4，均超时限且毛差全负，重复收尾块读取超时。 |
| Rust 快路径内核与增量同步/清算引擎 | `crates/oasis-core` 多 DEX 状态图（V2/V3/Slipstream/V4/AerodromeStable）经索引零分配热循环优化至 2-hop 6 池 `53 us/scan`、`max_rate_upper` Spot 上界预剪枝下 34 池 4-hop 1,868 条环路 **`2.37 ms/scan`**；Wave 32–33 合入 [链上多跳套利调研](strategies/MULTIHOP_ARBITRAGE_RESEARCH.md) 提出的 P0/P1 内核增强（`ScanCyclesOptions`：按跳与池类型累加 gas、`deduplicate_cycles` 跨基币与旋转规范去重、`changed_pools` 增量热循环过滤）、[incremental_scanner.py](../src/oasis_agent/fastpath/incremental_scanner.py)（`IncrementalCycleScanner` + `run_multihop_ab_experiment`）与 [run_multihop_ab_experiment.py](../scripts/run_multihop_ab_experiment.py)；[multicall_universe.py](../src/oasis_agent/fastpath/multicall_universe.py) 实现五资产 `Multicall3` 发现、ERC-20 余额防幻觉限制与 `QuoterV2` 复验；[state_sync.py](../src/oasis_agent/fastpath/state_sync.py) 实现日志增量同步与 64 块重组回滚；[liquidation.py](../src/oasis_agent/fastpath/liquidation.py) 实现 Morpho/Aave V3 闪电贷清算扫描；[OasisAtomicExecutor.sol](../contracts/src/OasisAtomicExecutor.sol) 与分级回滚风控 | 离线差分 0 误差、Foundry 早期中止 62.4k–64.6k gas、Rust 21 测全过；34 池 4 跳 120 个合成块的 A/B 扫描器对照达到 **`exact_bit_for_bit_blocks = 120/120`、相对全扫 `recall = 1.0`、进入评估的环路 `-88.23%`、扫描阶段 `p99 -52.99%`**。真实状态至整笔复核的延迟与经济召回待测。`Multicall3` 25 池 Discovery、增量同步与闪电贷清算已在主网只读 `public-shadow` 中验证；实盘链上广播仍无执行授权。见[升级核验](verification/AUTONOMOUS_OPPORTUNITY_ENGINE_20261118.md)、[CTO 全路线核验](verification/CTO_FULL_ROADMAP_COMPLETION_20261118.md)、[100-Tick 核验](verification/BASE_100TICK_MULTICALL_CAMPAIGN_20261118.md)与[多跳套利调研](strategies/MULTIHOP_ARBITRAGE_RESEARCH.md)。 |
| `eqn.news` 情报、发射台安全门与 `BaseTime` | 14 频道 `eqn.news` 只读客户端与事件冻结安全发现桥；Base Denim 毫秒级 `LaunchpadSafetyGate` 并直接接入 [spot_agent.py](../src/oasis_agent/launch/spot_agent.py) 入场前安全门；[base_time_probe.py](../src/oasis_agent/evidence/base_time_probe.py) 实现 `BaseTime` 预部署同块校验 | `public-shadow` 实测获取 20 条快讯（自动冻结 APT）并在 Base 块 `58978574` 完成 `BaseTime`（`0x4200...0030`）实读交叉核验（`1794986090400 ms` 一致，3/4 预算）。仅影子/只读证明，`execution_eligible=false`。见[CTO 全路线核验](verification/CTO_FULL_ROADMAP_COMPLETION_20261118.md)。 |
| 意图金库、`UniswapX`、跨市场与 Stage 7 组合分配 | [OasisIntentVault.sol](../contracts/src/OasisIntentVault.sol)（双平面托管 + 域隔离 ERC-1271 + `IReactorCallback` 结算）；`UniswapX` `Dutch_V3` 只读订单簿客户端；`ALEPHTX_SHM_V12` / 只读 `ssh aleph` / `HedgeGroup`；[Stage 7 组合分配器](../src/oasis_agent/portfolio/allocator.py)（独立储备隔离、失效立即归零、相关风险域上限）与只读控制台 `/api/v1/radar/*` | Foundry 3 套件 13 测全过（512 轮 65,536 次不变量 0 违例）、Slither `--fail-low` 0 告警；`UniswapX` Base `/v2/orders` 公开轮询返回 200（0 挂单快照）。尚未部署金库或批准实盘资金权重。见[CTO 全路线核验](verification/CTO_FULL_ROADMAP_COMPLETION_20261118.md)。 |
| 准实盘盈利闭环（Anvil 全结算 + Aero Slipstream 2 + Bybit Spot V5 + 双源预签名/主循环接线 + 防毒流冷却 + 审查加固） | [capital_policy.py](../src/oasis_agent/risk/capital_policy.py) 与 [profit-engine-risk.example.json](../configs/profit-engine-risk.example.json)（可配置本金/日亏/累积亏损预算与动态容量求解）；[multicall_universe.py](../src/oasis_agent/fastpath/multicall_universe.py)（可选 `--include-aero-cl2` 接入 Aero Slipstream 2 `CLFactory`，Base 活跃池扩至 56–57 池）；[bybit_spot_feed.py](../src/oasis_agent/cross_venue/bybit_spot_feed.py)（统一 `usdt_peg.mid` 折算、`max_reads=256`/`max_frames=1024` 无滞后 WS 与 REST 成交客户端）；[coinbase_trade_flow.py](../src/oasis_agent/cross_venue/coinbase_trade_flow.py)、[maker_hedge_shadow.py](../src/oasis_agent/cross_venue/maker_hedge_shadow.py)（按产品 lot 计时、未冲销部分成交保位、`strict_cross` 隔离、`t1` 无重复波动扣减、仅负收益触发冷却、两步严格同向动量抑制及 `cex_dust_unwind`）与 [oos_execution_tracker.py](../src/oasis_agent/cross_venue/oos_execution_tracker.py)；[profit_strategy_daemon.py](../src/oasis_agent/live/profit_strategy_daemon.py)（Wave 31 修复 P2.2：`DualRpcEnvelopeSimulator` 双源锁定区块/字节码/`GasPriceOracle` 预签名模拟与 `ProfitStrategyBridge.run_tick`/`run_loop` 挂起对账/候选提交接线）与 [run_profit_strategy.py](../scripts/run_profit_strategy.py)（`--candidate-proposal-json`）；[OasisIntentVault.sol](../contracts/src/OasisIntentVault.sol)（`IOasisSwapAdapter.swapExactInput` 绑定 `step.pool`、300s 报价上限）与零告警 `crates/oasis-core`；[run_multicall_100tick_campaign.py](../scripts/run_multicall_100tick_campaign.py)（`--cex-venue`、`--include-aero-cl2`、Keep-Alive `250` 请求轮换、`$20` 做市准入下限、9 并发预拉取、WS 尾帧排空与 `MulticallUniverseError` 兜底停机）；[DeployOasisProfitEngine.s.sol](../contracts/script/DeployOasisProfitEngine.s.sol)、[create_software_scope_signoff.py](../scripts/create_software_scope_signoff.py) 与 [check_profit_engine_readiness.py](../scripts/check_profit_engine_readiness.py) | **Wave 30 在 Base 主网 untouched `1,200`-Tick 实测实现 `100%` 胜率（`86 / 86` 笔）、`+$28.534535` 净利、`$0` 回撤与 `8 / 9` 技术门禁全面通关（仅余 Gate 9 人类范围授权），Wave 31 完成 P2.2 双源预签名模拟器与主循环接线闭环**：经 Wave 27–29 解锁 Bybit WS `256` 次全帧吸干、隔离 `strict_cross`、去除 `t1` 重复 `eff_adv_bps`、仅负收益触发冷却及两步累计动量过滤后，Wave 30（`--allowed-products AERO-USD,BTC-USD,DEGEN-USD,VVV-USD --maker-min-edge-bps 6.0`）完整跑完 **`1,200/1,200` tick / `1,199` 唯一 Base 区块（`60433927..60443884`、`2,405` RPC `0` 中断、`56` 池、`28,308` WS 成交 `0` 断流/重连）**；录得 **`oos_trades_count = 86`（`82` Taker IOC + `4` >= `$20` FIFO 做市）、`100.0%` 胜率、均净边缘 `+16.41 bps`、95% LCB `+13.59 bps`（`13 >= 5` 通关）、净总盈利 `+$28.534535`、最大回撤 `$0.000000`**，9 项门禁首次达成 **`8 / 9` 通过**（`report_sha256 = 4d9001aa...`，Gate 5 `positive_cost_adjusted_lcb_edge` 通关，仅 Gate 9 `--rehearsal` 保持 `release_permitted=false`、`execution_eligible=false`）；Wave 31 同步关闭复核项 P2.2，使四项复核项（P1/P2.1/P2.2/P3）全部完成回归核验。见[Wave 23–31 修复与实测核验](verification/WAVE23_REVIEW_FIXES_AND_ANTITOXICITY_20261121.md)、[2026-11-21 审查复核](verification/REVIEW_208E3E8_07AA611_20261121.md)与[Wave 21–22 600-Tick 核验](verification/BASE_AERO_CL2_BYBIT_600TICK_20261119.md)。 |
| 后续策略 | 对冲、做市、跨市场交易、Stage 7 组合分配器及全部工程基线 | 工程交付与只读影子闭环见[CTO 全路线核验](verification/CTO_FULL_ROADMAP_COMPLETION_20261118.md)；资本晋级与真实样本外净收益验收仍受[长期路线](strategies/LONG_TERM_PROFIT_ROADMAP.md)约束。 |

## Base LP 验收记录

- 2026-11-29，owner 决定 `0xE653…e97d` 用于多个用途，并放弃 LP 金丝雀签名路径。Base nonce 由时延实验从 10 推进到 25，金丝雀结算日志只覆盖到 nonce 10，`rearm_history.py` 会以 `account nonce advanced without a reconciled settlement` 拒绝启动。LP NFT 3183370 未动。[进块时延](verification/BASE_INCLUSION_LATENCY_20261129.md)
- 2026-11-14，owner 要求暂停新 Base LP canary。保留既有 STOP、服务记录和原费用账本。
- 2026-11-07，公开 USD 数据策略解决了原 USDC 喂价更新周期与 1,800 秒上限不兼容的问题。新策略使用 Kraken 与 Bitstamp 的公开成交，
  与签名预言机证明分别记录。
  早期一次持有启动完成后，Docker 对签名服务升级为 KILL，退出码为 137。该记录保留。
  见[价格策略及早期验收](verification/BASE_PUBLIC_USD_PRICING_20261107.md)。
- 随后的 `73c2f50` 一轮及 `81bcaeb` 两轮记录均显示策略、签名服务退出码 0，双 STOP
  恢复，历史收据复核通过。两轮记录是持有，新增成交结算为 0。其本地终验文件为
  `reports/review-20261107/base-81bcaeb-two-ticks-terminal-verification.json`，自哈希为
  `76669eb30b296a42998cd7aec760ec94a404663bce64d4413442d093001c1958`。
- `81bcaeb` 三轮请求首次因策略 RPC 子限额在离线阶段拒绝。`1bb8fe0` 调整了完整流程的
  预算校验，随后在线的无签名模拟仍因 dRPC HTTP 429 停止，未启动生产服务。后续
  `9288432` 将限流原因纳入有界入口和前端诊断。本地终验文件为
  `reports/review-20261107/base-rpc-budget-three-ticks-terminal-verification.json`，自哈希为
  `34117149744497db4a2b6d6c1e652818bdcd71e10354cc3b38438559d7d76152`。
- 较早的[付费只读复核](verification/LIVE_PAID_EVIDENCE_20261107.md)确认五笔原有收据和
  一次无签名全封装退出模拟。历史持有、收据和退出模拟支持各自的验收范围。新的成交后
  双账本结算和更长的自主运行仍需独立的真实验收。

当前操作流程、原账本限额和 STOP 事故处理统一见 [Base LP 运行手册](operations/BASE_BOUNDED_RUN.md)。
价格见证、RPC 账单与风险准入是三类不同证据。保守费用估计需与账单核验区分。

## Base 现货下一阶段

1. 用完整影子会话冻结输入、策略和对照。比较 OKX 信号与 GMGN 交叉验证的增量价值，
   记录不可用数据、净交易成本、样本外表现和尾部损失。FOMO 需先有明确接入权限和数据契约。
2. 构造仅允许的 Base 现货交易，固定路由、代码、账户、授权额度、最小到账和过期时间。
   用独立账户风控和同区块双源模拟验收同一份交易，再由独立签名服务执行。
3. 在原累计 RPC 预算下关联发送结果、双源收据、事件、余额和费用。结果不明时冻结新单，
   验证人工接管与恢复，再为单独授权的 canary 提交证据。

[现货运行与回放](operations/BASE_SPOT_SHADOW.md)记录命令、证据范围与拒绝语义。
影子研究运行可以在第一次提供者调用前把冻结计划绑定到采集会话，离线验收只按该计划的窗口
判断观察覆盖。目前只有合成样本，见[预注册验收记录](verification/SPOT_PREREGISTERED_ACCEPTANCE_20261110.md)；
真实影子采集、独立时间证明和可执行退出仍缺。
没有已验证的持续净盈利。合成测试、冻结文件回放和真实签名或广播属于不同验收层次。

## 证据导航

- 12 月 12 日，完成研究台端到端升级与三项后续升级闭环：（1）新增策略无关只读研究台与原子记账层（`research/desk.py`、`bind_research_plan.py`、`record_trial.py`），将 `quote_error.screen_route` 与 `block_snapshot.SnapshotChain` 接入 `multichain_shadow.py`，将预注册现货采集（`spot_research_package.py`）与 Base 保留报价审计（`shadow_review_package.py`、`run_research_desk_iteration1.py`）接入评审包、计划注册与试验账本，并在控制台新增只读 `/api/v1/research/desk` 与 `research-desk.js` 视图；（2）完成 Base 块 `69254495` 双源免费只读精确度标定（43 次免费 HTTP 200，USD 0，离线 wire 复算：`aerodrome_cl` 12/12 双源 `fee()` 核实、覆盖内 35/35 逐 wei 零误差含 27 笔跨 tick，`uniswap_v3` 45/45 零误差，`aerodrome_v2` 24/24 零误差；16 笔浅池受有界窗口 `truncated_ticks` 限制诚实报 `model_failed`，`error_bound_pips` 保持 `OWNER DECISION`）；（3）升级 `spot_experiment.py` 增加可执行入/退报价账本、缺失退出归零压力情景与 GMGN 分歧消融对照并接入现货评审包；（4）新增 `research/statistics.py` 实现全整数确定性 `paired_cluster_ci`、Deflated Sharpe Ratio（DSR）与精确 CSCV 回测过拟合概率（PBO）并接入 `multiple_testing_gate`、`check_trial_ledger.py --stats-input`、`desk.py` 与控制台（低报 `n_trials` 或未注册门槛均 fail-closed）。全量门禁通过（`pytest` 7,126 passed + 138 subtests、10 前端模块、132 合约、32 Rust、`security-check`、`contract-security-check`、`profit-deployment-check` 全退出 0）。USD 0，`execution_eligible: false`。[研究台与全链升级核验](verification/RESEARCH_DESK_ITERATION1_20261212.md)
- 12 月 9 日，按 owner 批准把 Python 依赖升到最新稳定版本：`filelock 4.2.12 → 4.4.1` 消除 `pip_audit` 报的 30 个漏洞，安全下限同步提到 `>=4.3.0`；`pip_audit` 改为按锁文件解析所用的索引审计，避免本机镜像滞后造成的误报。`make security-check` 退出 0。全程离线，USD 0。[依赖升级](verification/DEPENDENCY_UPGRADE_20261209.md)
- 12 月 9 日，把多链块级 shadow 的费率来源、候选漏斗与拓扑/经济分离迁入受门禁的 `src` 模块，并建立研究台可复算层（试验账本、类型化输入清单、评审包与校验）。费率来源改为显式声明，声明了动态来源却缺调用结果即失败；每类模型误差界留为 `OWNER DECISION`，未注册时筛选返回 `not_estimable`。金额求解器门槛漏报经四项差分测试证明为零（Rust 未改动）。全程离线，未发 RPC、未触碰账本，USD 0。[报价模型与研究台](verification/QUOTE_MODEL_AND_RESEARCH_DESK_20261209.md)
- 12 月 3 日，修复 Aerodrome V2 的费率单位和 Slipstream 的同块动态费率读取。Base 历史的 Uniswap V3 39 跳原本就精确一致。新样本 4 条路线、12 跳与独立 Quoter 精确一致，最佳整环模拟毛利 0.000947 USDC，低于当时的 L2 gas。Arbitrum 免费历史状态读取受限。全程只读，USD 0。[L2 费率溯源与免费复核](verification/L2_BACKRUN_FEE_RECONCILIATION_20261203.md)
- 11 月 29 日，Base 候选在出现的同一块哈希上用真实池 `swap` 只读复核：12 次中 11 次逐跳一致，扣掉实测 gas 后为正，下一块全部为负。吃掉价差的交易手续费占毛利 64–95%，其中九成以上是优先费。增量扫描让 856/887 块的首扫先于子头，53 次对账零差异。[同块探针与竞争交易](verification/BASE_SAME_BLOCK_PROBE_20261129.md)
- 11 月 29 日，修正 V3/Slipstream 报价：池的 `swap` 会在每个 `TickBitmap` 字边界停一步，本地模型原来不停，结果偏高 1 个最小单位。34 个保留探测高度、73 跳在块哈希固定的状态上全部与链上一致，原算法为 32/34。[bitmap 分步](verification/BASE_SLIPSTREAM_BITMAP_STEPS_20261129.md)
- 11 月 29 日，离线分析 34 个保留子块：小额套利赢家把毛利的中位数 60% 作为优先费付出，第二名出价中位数是赢家的 81%，同一子块内没有追加出价。修正模型重跑 1,500 头只读窗口，78 次对账零差异，唯一一次 H 探测逐跳一致，样本不足以说明一致率。[出价规律与影子重跑](verification/BASE_BID_LADDERS_AND_BITMAP_SHADOW_20261129.md)
- 11 月 29 日，owner 授权后从 `0xE653…e97d` 发出 5 笔 0 ETH 自转账（nonce 10–14），全部成功，花费约 0.001 USD。无论看到新块后等多久再发，交易都在约 610 ms 后进入 H+3，套利赢家在 H+1。本机到 Base 端点往返 250–300 ms。LP 金丝雀签名路径因此不再可用（owner 选择）。[进块时延](verification/BASE_INCLUSION_LATENCY_20261129.md)
- 11 月 29 日，从东京 GCP 实例 `oasis-tokyo` 在四条链各发 0 值自转账，共 20 笔，全部成功，约 0.017 USD。Base 10 笔都在 H+2 或更晚，比本机早一个块，仍晚于赢家的 H+1；BSC 4 笔中 3 笔进 H+1；Robinhood 在 H+2–H+4；Ethereum 一笔块后 11.2 秒发出仍进 H+1。东京到 Base 和 Robinhood 官方端点往返约 150 ms，到 BSC、Ethereum 7–14 ms。Aleph WSL 公网往返 300–400 ms，不适合放执行节点。[四链进块时延](verification/MULTICHAIN_INCLUSION_LATENCY_TOKYO_20261129.md)
- 11 月 29–30 日，在东京 GCP 实例上为 BSC、Base、Robinhood、Ethereum 同时跑只读影子，全部放在内存盘，未写硬盘。BSC 3,500 块中 16 个高度出现小额正候选，下一个块常被 `0xb585639f` 以 0 gas 价格吃掉；读状态 669–806 ms，慢于 0.45 秒出块。Robinhood 2,000 块零候选。Ethereum 150 块中 4 个高度有候选，链上 QuoterV2 逐跳与本地一致，但直接子块全部变负。RPC 全部免费，USD 0。[四链影子](verification/MULTICHAIN_BLOCK_SHADOW_TOKYO_20261129.md)
- 11 月 30 日，用免费数据源测 BSC 的收块速度。拆开量后纠正了上一条的归因：BSC 那 669–806 ms 几乎全是"收到块头的延迟"，不是读取往返——东京到 PublicNode 往返只有 17.8 ms，按哈希单读整块 22.3 ms，而块头比块时间戳晚到中位数 640 ms。6 个免费端点里能订阅 `newHeads` 的只有 PublicNode（640 ms）和 dRPC（806 ms，WS 会断），其余要注册、要 key 或被路由远区。换免费源追不回这段延迟；要早看到块只能自建 P2P peer 或接低延迟/私有通道，均需 owner 决定。RPC 全部免费，USD 0。[BSC 免费源对比](verification/BSC_FREE_SOURCE_PROBE_20261130.md)
- 11 月 30 日，只读评估 BSC 三家免费私有打包通道（48 Club Puissant、BlockRazor、bloXroute），不发 bundle。三家在 BSC 上都有真正免费的 bundle 接入（48 Club Unsigned Guest 免注册，另两家需注册拿 Authorization token 但 bundle 本身免费）。从东京到各 builder 端点往返仅 3.8–6.9 ms，比公共节点还快。bloXroute 文档明确 0 gwei（含低于 0.05 gwei）的 bundle 只有 Enterprise 付费套餐可提交——这回答了 BSC 那个 0 gas 对手如何进块的悬案：它走的是付费/高级私有通道。免费层给"发"的能力，但"0 gas 特权"和"提前看块"都要付费。全程只读 `eth_chainId`，未发交易、未用 auth，USD 0。[BSC 私有通道评估](verification/BSC_PRIVATE_RELAY_EVALUATION_20261130.md)
- 11 月 30 日，只读测试免费端点能否订阅 BSC 待打包交易流，修正了"提前看块必须付费"的判断。PublicNode 的公共 WebSocket 免费接受 `newPendingTransactions`，20 个块窗口里进块交易有 52% 是我们在进块前先看到的，领先中位数 162.6 ms、p90 486.9 ms——把"看到行情"的时点从块后（晚 640 ms）提前到了块前。48 Club 和 BlockRazor 的免费 WS 都拒绝 pending 订阅（只开放给 bundle 提交）。付费内存池流的价值因此是把覆盖率（52%→近 100%）和延迟做得更好，而非从无到有。下一步可用这条免费提前量做只读 backrun 经济性验证。全程只读 `eth_subscribe`，未发交易、未带 auth，USD 0。[BSC pending 流探针](verification/BSC_PENDING_STREAM_PROBE_20261130.md)
- 11 月 30 日，用目标 swap 进块后的真实状态验证 BSC backrun 经济性。130 个块、404 笔 PancakeSwap router swap，在 79 个锚币池上扫了约 162 万个环，扣 gas 后为正的 0 个，0.05 gwei 免费层地板价下也是 0 个。404 笔里只有 19 笔（4.7%）碰到可路由的锚币池，其余走长尾代币池。结论：锚币池上免费层没有 backrun 机会，暂不值得为 BSC 买数据流或接 bundle 通道；机会若有，在长尾池，尚未测。东京实例缺 C 链接器、装 gcc 要写根盘，所以这次在本机跑；经济性结果与运行地点无关。只读，未发交易或 bundle，USD 0。[BSC backrun 经济性](verification/BSC_BACKRUN_ECONOMICS_20261130.md)
- 12 月 2 日，把长尾代币池纳入 BSC backrun 扫描并用零 gas 复扫量毛利上限。185 个含 swap 的块、700 笔 swap，93.6% 碰到长尾池；零 gas 下有 4,558 次正环（去重后 57 种池组合），0.05 gwei 地板价下仍有 10 种组合为正，最佳估算净利 1.13 USD。但最佳几名状态几乎不变却连续 100+ 块为正（像死池或陈旧报价），部分最优输入量卡在搜索下界，转账税和蜜罐未建模也未做链上验证——这些正环是模型层面的候选，不是已确认的机会。锚币池本身仍是 0 机会，结论不变：暂不为 BSC 买数据流或接 bundle 通道。只读，未发交易或 bundle，USD 0。[BSC backrun 长尾池](verification/BSC_BACKRUN_LONGTAIL_20261202.md)
- 12 月 2 日，对 BSC 与 Ethereum 长尾扫描排名靠前的环，用 `eth_call` 状态覆盖逐跳在真实池子上执行。BSC 前 15 个全部不能做：账面 0.11–10.30 USD 的 8 个实际每个都亏（W5TH 转出只到账 90.4%），另 7 个第一跳回退（BTCΞ 导致 `Pancake: K`）。Ethereum 前 10 个在出现块上毛利为正（0.03–0.06 USD），但实测 33–39 万 gas，按当时 base fee、零小费合计 −0.12 USD，到最新块全部亏损。结论：两条链的免费层都没有可做的 backrun，不买数据流、不注册 bundle 通道；若继续，下一个值得测的是低 gas 的 L2。只读，模拟合约从未部署，USD 0。[逐跳模拟](verification/BACKRUN_TRADABILITY_BSC_ETH_20261202.md)
- 12 月 3 日，把 Aerodrome CL（SlipStream）工厂加入 Base 管道（`getPool(addr,addr,int24 tickSpacing)`，5 个 tickSpacing 档位，链上验证；`ticks()` 返回 10 个 word，在 `feeGrowthOutside1X128` 后插两个 staking 字段，解码已修复）。重扫 Base 100 块：53 个 anchor 池（上次 36），零 gas 正环 833（上次 383），去重 58（上次 15），模型按气仍为正 26（上次 2），最高盈亏平衡 gas 价 0.329 gwei。逐跳模拟前 15 个环全亏或 revert（最大模型 +0.197 USD 实际亏 −5 USD），后续逐跳归因发现，Aerodrome V2 基点和 Slipstream 实际费率的输入错误解释了主要偏差。Base 免费层 backrun 维持暂停。只读，USD 0。[Base CL 复扫](verification/BACKRUN_TRADABILITY_BASE_CL_20261203.md)
- 12 月 2 日，把同一套长尾扫描和逐跳模拟流水线搬到 Base（8453）和 Arbitrum One（42161）。`CHAINS` 加两链，`Chain` 增 `velo_v2` 字段（Velodrome/Aerodrome 系 `getPool(tokenA,tokenB,bool)` 工厂，费率发现时 `getFee(pool,stable)` 解析，Aerodrome V2 volatile 30 bps 与 Camelot V2 30 bps 均经 `getAmountOut` 实测对账）；`discover()` 支持 v2/v3/velo 三种工厂。Base 100 块、19 笔 router swap，零 gas 383 次正环、去重 15 个，逐跳模拟后 13 亏 2 正：两个纯 V3 环毛利仅 0.000649/0.000414 USDC，低于 300k gas 在 0.001 gwei 下的约 0.001 USD；模型最大环（+0.17 USD，USDC→V3→WETH→Aerodrome V2→USDC）实际亏 0.50 USDC，修正 Aerodrome V2 的基点换算后，旧样本 15 条路线都与逐跳模拟一致。Arbitrum 100 块目标只观察到 2 笔 swap，零正环，样本不足。四条链免费层 backrun 全部不可执行，暂停；待办为 Aerodrome CL（SlipStream，`getPool(addr,addr,int24)`）工厂分支。只读，USD 0。[Base/Arbitrum 逐跳模拟](verification/BACKRUN_TRADABILITY_BASE_ARB_20261202.md)
- 11 月 29 日，精简执行合约在 34 个保留探测高度上用 `eth_simulateV1` 整笔模拟，两个来源每次一致。两跳 CL 中位数 425,190 gas，比探针包络少 154,241。18 个套利高度上 gas 是当时赢家的 0.967–0.990 倍，按“高 1 wei”出价全部为正，合计 +0.105 USD，只比赢家自己多 0.016 USD。合约仅用于测量，未部署。[整笔 gas](verification/BASE_LEAN_CYCLE_GAS_20261129.md)
- 11 月 29 日，3,000 头只读窗口确认 Base 子块按每单位 gas 的优先费严格排序。按“比第一笔触碰交易高 1 wei”出价，现有 gas 包络下 18 个套利高度合计 −0.084 USD；gas 降到 370,000 时 18 个全为正，合计 +0.273 USD。决定成败的是单笔 gas，而不是能否预估 gas。[竞价经济学](verification/BASE_BID_ECONOMICS_20261129.md)
- 11 月 29 日，经工厂 `getPool` 反查核验了 286 个有成交的 Base 池，把日志状态扩到 201 池。300 头窗口 18 次对账零差异，首扫 260/281 先于子头。本地首次出现 53 个正候选，在新的固定块上用真实池 `swap` 复核，逐跳输出一致，两个方向毛差均为负，没有可执行机会。[扩池与复核](verification/BASE_LOG_STATE_EXPANDED_20261129.md)
- 11 月 29 日，Base 改用一次按块哈希固定的种子读取，之后靠 WebSocket 日志推进 58 池状态，47 个 CL 池的 1,385 个已初始化 tick 也由日志维护。稳态 294 块中 292 块的首次本地扫描先于直接子头完成，p50 34.8 ms。18 次官方节点独立对账，价格和深度零差异。自然正候选为零。[日志推进与直接子头前发现](verification/BASE_LOG_STATE_SHADOW_20261129.md)
- 11 月 28 日，Base 复现两池在有限 gas 的回滚，并在协议全价域补齐原 936 个缺报价，均无正毛差。三个币对的两轮新窗完成 1,464/2,196 点，零自然正例。公共 Base Reth 和 dRPC 的两个近期父子块对照匹配真实 gas 和到账，Aleph 上的近期规范状态仍缺。[缺报价恢复](verification/BASE_CL_TAIL_DEPTH_20261128.md) · [三个币对](verification/BASE_CL_EXPANDED_20261128.md) · [Reth 响应](verification/BASE_RETH_DENIM_RECENT_20261128.md)
- 11 月 28 日，BSC 十二环的付款核至 48 Club Puissant 收款账户。Era 补八笔成本与两个池的变现报价，七个区块 28 项账户资产差精确匹配。Robinhood 和 Gnosis 新筛 1,000 块、510 笔候选，重建 12 个样本收据根。[BSC／Era 成本](verification/Y2026_BSC_ERA_COSTS_20261128.md) · [新成交](verification/Y2026_MULTIHOP_LATE_20261128.md)
- 11 月 28 日，Base 两段报价和费用合并成一次只读请求，四组同状态对照到账及费用一致，省 479–534 ms。六池新窗有 58/68 个采样头及时取得报价及费用，1,104 个完整报价零毛差正例。Aleph 上 Base Reth 创世响应已核父哈希，近期规范状态仍缺。[合并与新窗](verification/BASE_BATCHED_NATURAL_20261128.md) · [Reth 响应](verification/BASE_RETH_PARENT_20261128.md)
- 11 月 28 日，BSC 十二环补扣最终原生付款，条件净额为 52,205,937,381,133 wei。Era 27 份缺失收据已全部双源补齐。另筛 Ethereum、Optimism、Arbitrum 1,296 块并核对 Arbitrum 类型 4 收据根。[BSC／Era](verification/Y2026_BSC_ERA_FOLLOWUP_20261128.md) · [新样本与类型支持](verification/Y2026_MULTIHOP_NEXT_20261128.md)
- 11 月 28 日，在 Aleph 复核 Base Denim 同秒及跨秒父子块。EVM 探针读到规范父哈希，两组实际到账和 gas 与公开源一致，Base Anvil 的外层响应父哈希仍为零。[原生执行两组对照](verification/BASE_DENIM_NATIVE_ALEPH_20261128.md)
- 11 月 28 日，Base 固定 WETH 本金的新窗覆盖 62 个连续头，五组 H／K／C 的 15 次双源整笔逐项一致，每笔 310,551 gas，均为费后负值。五次发现和整笔均迟于直接子头。六条其他链再筛 895 笔多事件候选，并核出 BSC 36 事件的 12 个独立环。[Base 三阶段](verification/BASE_FIXED_HKC_DENIM_20261128.md) · [Ethereum／BSC](verification/Y2026_ETH_BSC_FRESH_20261128.md) · [四条 L2](verification/Y2026_L2_FRESH_20261128.md)
- 11 月 28 日，Base 官方与 dRPC 的固定本金整笔配对 4/4 一致，及时率均为 0/4。临时历史 fork 热态 24 次中位 1.429 ms，冷态 25.853 秒。通用 Anvil 拒绝 Denim 同秒时间戳。Base 发行版复现 293,025 gas 和整笔资金流，返回的子块上下文仍有差异。近端实时覆盖及自然正例存续率待测。[同头、冷／热与时间戳对照](verification/BASE_SIMULATOR_LATENCY_20261128.md)
- 11 月 28 日，Base 上一块缓存与最新头单槽调度已进入新窗口的只读测量。原混合池微利的 WETH 整笔在 H 费后余 1,682,277,530,217 wei，P、C 均负；同一固定本金的新 15 头有 10 次在子头前发出，零次模拟和费用都按时齐备。诊断在实时线程退出后运行。另核六链新成交。[历史 P/H/C](verification/BASE_MIXED_WHOLE_20261128.md) · [同头优先实测](verification/BASE_MIXED_HEAD_PRIORITY_20261128.md) · [六链扩样](verification/Y2026_MULTICHAIN_EXPANDED_20261128.md)
- 11 月 28 日，Base 新增只读策略对照复算，使用同一交易摘要、父子哈希和子头到达时限衡量上一块和同头决策。六组固定本金对照均无正例。自然八头两笔逐腿报价费后为正，属于同一池环且均过了直接子头，整笔状态未知。Morpho 只读回放补上了新 Ethereum 成交所示的单个冗余零字 ABI 布局。[Base 策略对照](verification/BASE_PRIOR_HEAD_POLICY_20261128.md) · [自然机会](verification/BASE_PRIOR_HEAD_POLICY_NATURAL_20261128.md) · [Ethereum 与 BSC 新样本](verification/Y2026_ETH_BSC_UNTOUCHED_20261128.md)
- 11 月 28 日，Robinhood／Arbitrum／Era／Optimism 的 5,696 块新窗口筛查 1,522 笔多事件并深核 23 笔，核实两轮 WETH 全额复投、分流和四市场费用负例。[四链留出结果](verification/Y2026_L2_FUNDING_HOLDOUT_20261128.md)
- 11 月 28 日，真实 Anvil 演练显式固定签名域 8453 下的 Ethereum/Cancun 模式，核对父块与第一笔交易的结算位置，原生费用按 wei 精确对账。真实 Base 独立补查三个执行器在 12 个整块中的 13 笔调用，观察到四次实际扣费回滚和四次已证的只读空跑。[Linux 复现与修复](verification/ANVIL_CI_PRESTATE_20261128.md) · [完整尝试与微利费用](verification/BASE_EXECUTOR_ATTEMPTS_20261128.md)
- 11 月 28 日上海时间，新增 Base、Elysium 各 12 个整块的成交背景。Base 验出一笔三池 cbBTC 毛差向第三方全额付款、三笔 USDC 两池路径；Elysium 唯一两事件样本最终持有另一资产。[整块覆盖和各笔成本](verification/Y2026_BASE_ELYSIUM_BLOCKS_20261128.md)
- 11 月 27 日 UTC，多跳只读回放能验证 Ethereum Morpho 回调借还与持有人的实际本金。7 月四池路径及同一执行器三笔 11 月成交已核到最终发送人，另有一笔 OP 四池加变现经状态差分证实发送人亏损。Base 可选单次静态 V4 读取在四个同头对照中节省 164–319 ms，正常新窗的四头均晚于直接子头。独立三跳控制 H／K／C 各实付 0.001 ETH，三个费用情景均为负。[各链黄金样本](strategies/MULTIHOP_GOLDEN_CASEBOOK.md#2026-年-11-月的回调还本与最终收款) · [Base 逐头及逐态测量](verification/BASE_STATIC_STATE_AND_FIXED_PRINCIPAL_20261127.md)
- 11 月 27 日，旧八链目录中已定位 83,080 笔 2026 年交易，655 笔有逐笔登记。新增 Ethereum 四季度 24 个整块、6,351 笔交易，核出 7 月一笔四池闭环加变现，发送人扣收据 gas 和直接区块付款后实增 223,460,848,653,133 wei。原块末回滚，直接子块末同 calldata 内部改用另一笔本金。11 月百事件样本的 167 对可比较相邻闭环中，全额续投为零。四链新影子窗自然费后短名单均为空。[2026 年八链测量与样本登记](verification/Y2026_MULTICHAIN_MEASUREMENTS_20261127.md)
- 11 月 27 日，黄金样本册扩至八链 118,083 个哈希、705 笔逐笔案例。Optimism 的一笔 109 次兑换核出 37 个短环，另四笔经逐轮实转与包装、解包核对，确认 100／102／100／136 次市场兑换的复投结构。BSC 新四池闭环按首池偿付重排了日志。离线入口可比较持有、固定本金、全额复投及逐轮换池，最多 200 轮。BSC 的换池赢家经首次访问费用核算后净额上界为负。Ethereum 的独立订阅见证一次整笔负控在直接子头前 8.617 秒完成；Robinhood 捕获一条通过基础费用筛选、双源整笔估算后为负的自然候选。自然全成本正例及其存续率仍待验证。[黄金样本册](strategies/MULTIHOP_GOLDEN_CASEBOOK.md) · [四链窗口与回归](verification/MULTIHOP_GOLD_RESEARCH_20261127.md)

- 11 月 27 日，八链已落块候选统一按链、哈希、资金依赖及费用分项归档。收据核对 Optimism 71 个两跳环、Arbitrum 24 个三跳环以及 zkSync 三个共享 vault 四跳环。Ethereum 两个新增 H/K/C 窗口的自然正候选均为零，缺独立 C 时钟的及时性留空。[八链逐笔总览](strategies/MULTICHAIN_MULTIHOP_SAMPLE_ATLAS.md) · [范围和复算](verification/MULTICHAIN_SAMPLE_CATALOG_20261127.md)

- 11 月 27 日，Ethereum 整批短名单接入双源整笔 H/K/C。新窗口的 45 池 79,760 个整数报价点中有 22 个毛差为正，零个过基础 gas。仅两段预注册负控完成双源整笔及独立 trace 费用诊断，三时点均负。Base 同头把官方 HTTP 每头 3 次减至 2 次，两臂及时率均为 0/2。自然正例及存续率仍待证据。 [整批双源窗口与 Base 往返](verification/ETH_BATCH_HKC_AND_BASE_RPC_20261127.md)

- 11 月 27 日新增离线 V2 组合净额排序和删组复算、Base 同哈希 V4 取数重叠对照、BSC 跨协议税后资金连边、Robinhood 失败腿诊断以及独立的多跳影子验收。Base 新路径完成两个头，状态 0/2 赶上直接子头，4/58/66 池组仍为零模型正例。当前验收缺少冻结范围的自然前瞻正例，实盘资格仍关闭。 [整批搜索与准实盘工程核验](verification/MULTIHOP_PRELIVE_ENGINEERING_20261127.md)

- 11 月 27 日，Ethereum 历史回放入口新增逐自调用 WETH 对账，验证两条六池环均增加整批净额。Base 增加三份同头 Bloom 见证的复核入口，实测减少地址池读取但完整状态仍晚到。BSC 从 115 扩至 138 个登记池；Robinhood 双源三态独立退款及第四池单腿拒绝已核。[四链总结和工程决策](strategies/MULTICHAIN_MULTIHOP_ARBITRAGE_SUMMARY.md)

- 11 月 27 日，四链新窗口实际费用合格正候选为零。固定负控的整笔回报时 Ethereum、BSC 仍在 H，Base 在 H+11，Robinhood 在 H+27。新增 Base 最新头调度及跳帧复核、Robinhood 部署 ABI 编码和 BSC 逐币储备验证的税后资金边。同期 BSC 两个实际批次的 31 腿全部位于登记池外。Ethereum 在一日 18 笔百事件交易中逐笔核查，153/138 事件两笔极值分别核出 72 组两池资金桥接及 29 个同币短环，另有两笔六池 WETH 闭环。[四链三时点](verification/FOUR_CHAIN_FROZEN_SHADOW_20261127.md) · [百事件资金与费用](verification/BATCH_HUNDRED_HOLDOUT_20261127.md) · [全组普查](verification/BATCH_HUNDRED_CENSUS_20261127.md)

- 11 月 27 日核实 109 事件候选四段 WETH 本金和收款。固定历史交易模拟表明，前一笔公开价格更新使条件差额增加约 0.000027653 ETH，更新前已为正。成交块末同一批次第一组无法归还全部本金，直接子块末提前回滚。新增按日分层筛选器、审计去重与 v4 解锁内本金核对入口；三日 23,285 笔候选中，去重队列 40 笔均核过整块收据。另补 BSC 25 事件样本及 Base 两例资金证据。[策略与数据核验](verification/MULTIHOP_FAMILY_SCREEN_20261127.md)
- 11 月 27 日，离线搜索可带着新的整数余额重访资产，恢复 54 腿历史路径。新核实一个 12 跳 WETH 闭环和一个涉及回调垫资的 12 腿依赖。前者成交毛差 +0.001116873773588330 WETH，同包络块末毛差 −0.001006174381000672 WETH 后整笔回滚，直接子块费率拒绝。BSC 568 池等预算模型净正为零；Base 4/58/66 池四块模型毛正为零。[样本、资金归因及三链对照](verification/FUNDED_WALK_STRATEGY_20261127.md)
- 11 月 27 日在 Aleph 扫描 Ethereum 两日全部 12,912,914 条归档日志，逐腿确认一次 54 项连续资产变换的 USDC 闭环，后接 ETH 结算，[同包络块末回滚、直接子块因费用被拒](verification/ETH_SERIAL_LIFETIME_20261127.md)；另定位与业界 109/272 描述相符的四批次候选。BSC 长环离线搜索支持输出多个见证并逐条核算。Base 首个 Slipstream 池真实跨 tick 回放将原网格完整报价从 236 提升至 2,436，模型净正仍为零。[Ethereum 搜索与费用](verification/ETH_ARCHIVE_SERIAL_SEARCH_20261127.md) · [指纹候选](verification/ETH_TRANSFER_FINGERPRINT_20261127.md) · [Base](verification/BASE_SLIPSTREAM_DEPTH_20261127.md) · [BSC 搜索](verification/LONG_SEARCH_FRONTIER_20261127.md) · [BSC／Robinhood 收据](verification/BSC_ROBINHOOD_SERIAL_SEARCH_20261127.md)
- 11 月 27 日重放 Base 4,752 个金额，三个 Slipstream 池占 97.17% 首失败。同块两源对首池的一个原始第三腿输入均成功报价，跨五个初始化 tick。已更新真实 tick 覆盖、每头读取预算、扩大池组的整笔验证及四链长尾取样顺序。[归因与实查](verification/MULTIHOP_PRIORITY_DIAGNOSIS_20261127.md) · [实验顺序](strategies/MULTIHOP_ARBITRAGE_TODO.md)

- [链上多跳套利技术调研与 P0/P1 内核升级规范](strategies/MULTIHOP_ARBITRAGE_RESEARCH.md)
- Base 常规入口可并发读取两源块头。两个固定块状态逐字节一致，交付分别快 715 和 130 ms。四块连续发现零模型正候选，最后一块取数前等待 2.475 秒。固定三跳负控在一个已核父子状态各完成一次同包络整笔模拟，两次扣费均亏。[并行取数](verification/BASE_DUAL_HEADER_OVERLAP_20261124.md) · [三阶段净额](verification/BASE_WHOLE_SURVIVAL_20261124.md)
- Ethereum 可按调用树复算包含 Bancor 的资金链，新增七池串行实际交易扣可见成本余 3,650,823,715,852 wei。BSC 89 条经济腿样本确认为 23 个独立循环。Robinhood 512 块筛选的最高交易完成收据根校验，调用树超时，整笔净额未知。[Ethereum](verification/ETH_BANCOR_CONVERSION_REPLAY_20261124.md) · [BSC](verification/BSC_PAGED_LONG_TAIL_20261124.md) · [Robinhood](verification/ROBINHOOD_512_BLOCK_TAIL_20261124.md)
- [Base 常规新头入口](verification/BASE_HEAD_DELIVERY_20261124.md) · [Robinhood 整路径报价](verification/ROBINHOOD_QUOTE_DELIVERY_20261124.md)。Base `--base-newheads` 已用两个直接父子块验证常规 4/58/66 池入口与固定哈希回放，第二块状态就绪耗时 2,427 ms，其中约 1,447 ms 在取数前等待。Robinhood 两个独立父子块范围用双源验证状态和 Quoter，20 跳有限金额毛差为负，24/37 跳均因第 4 腿流动性不足回滚。
- [Ethereum 九池留出样本](verification/ETH_FUNDED_HOLDOUT_20261124.md) · [BSC 192 块四池样本](verification/BSC_FOUR_POOL_TAIL_20261124.md)。Ethereum 九池闭环扣实际 gas 后可见净额 76,553,183,579,326 wei，原 calldata 在成交块末和直接子块均回滚。BSC 33 个逻辑池的借款批次扣费后有四种代币残留与两个实际原生币付款，整体可兑现净额待核。
- [同本金有序批次与 100 跳整笔对照](verification/V2_ORDERED_ROUTE_ANVIL_20261124.md)。回环 EVM 逐笔核对付款、余额和退款后的收据 gas。共享池重置高估最佳批次毛差 44.2%。直接子块同包络全回滚，百跳成本 4,877,917 gas。公链机会频率尚无对应证据。
- [Base 新头与轮询](verification/BASE_HEAD_DELIVERY_20261124.md) · [Robinhood 双流到达顺序](verification/ROBINHOOD_NITRO_ARRIVAL_REPLAY_20261124.md) · [BSC 80 Swap 多资产长尾](verification/BSC_ALTERNATE_LONG_TAIL_20261124.md)。Base 同源免费样本新头覆盖 12/12 个直接子块，轮询为 0/12。Robinhood 离线注入缺口后 411.928 ms 回补，两个已释放区块绑定 45 份收据。另一次主动关闭本地主连接后，真实备用流在 515.102 ms 后补上首个连续高度，累计 102 个。BSC 的 80 条事件拆成 20 条四跳，扣 gas 和直接付款后为负 BNB 余额与正 USDT 余额，实际变现待核。
- [Base 已推送块的 4/58/66 池复核](verification/BASE_HEAD_DELIVERY_20261124.md) · [BSC 48 块定向长尾](verification/BSC_ALTERNATE_LONG_TAIL_20261124.md)。Base 的一次免费前瞻采集从新头接收到固定哈希 66 池状态就绪耗时 1,188.130 ms，完成三组双图对照耗时 1,199.246 ms，零模型正候选。BSC 用三次免费读固定池地址并核对目标块收据和调用树，52 条 Swap 样本的可证最长资金分支为五跳，结算包含 LP NFT。
- [Ethereum 同块四跳费用余量](verification/ETH_ORDERED_FOUR_HOP_MARGIN_20261124.md)。两笔新核实的 WETH 闭环各走四个独立池。复算区块哈希及 210 份收据根，独立调用树与收据一致。扣实际 gas 后分别剩 7,145,491,293,251 和 1,288,115,539,886 wei。较薄样本的原始调用在成交块末和直接子块均回滚。
- [Base 盈利筛选和热路径](verification/MULTIHOP_PROFIT_PIPELINE_20261124.md)。官方头和运行码验证期间先发固定哈希地址池读，完整一致后发布。三个真实样本重叠 220–445 ms，状态就绪 0.94–2.04 秒。V4 跨 bitmap 字的同哈希双源真实报价与新模型逐整数一致，旧模型高报 3 个 USDbC 最小单位。本轮零模型正候选。
- [Ethereum 十池与长路径分析](verification/ETH_LONG_SERIAL_EVIDENCE_20261124.md) · [BSC 有序批次边际成本](verification/BSC_ORDERED_BATCH_MARGINALS_20261124.md) · [Robinhood 两腿结算](verification/ROBINHOOD_FEED_PAIR_20261124.md)。Ethereum 十池样本最长四跳，实际 gas 后仅余 3.22% 毛差。BSC 35 条闭环分别归因路径 gas 和整笔公共费用。4+3 跳样本补核唯一原生币付款，扣 gas 和付款后可见净额 5,964,823,211,929 BNB 等值 wei。Robinhood 两个无 hook V4 池的中间资产在同次 unlock 精确抵消，首尾为不同资产。
- [Base 58+8 池常规影子](verification/BASE_MIXED_FORWARD_CLI_20261124.md) · [Robinhood 双 feed](verification/ROBINHOOD_FEED_PAIR_20261124.md)。Base 双源固定哈希入口完成三个完整混池状态，4/58/66 池扣模型成本后均无正候选。状态就绪 1.93–2.26 秒，采样间跳过 26 个高度。Robinhood 主、备用配对 132 个同哈希块，备用到达中位晚 505 ms，另有两个块的独立区块与收据根复核。
- [BSC 60/80 条 Swap 批次完整对账](verification/BSC_BATCHED_CLOSURES_20261124.md) · [Ethereum 执行器两周跟进](verification/ETH_BATCH_COHORT_FOLLOWUP_20261124.md)。BSC 新核实 35 个四跳闭环，两笔扣 gas 和直接付款后保留约 5% 毛差。Ethereum 本轮新增 29 个两至三跳闭环，固定 11 笔已落块调用均已对账，计三笔失败及直接付款后剩约 0.000842 ETH 等值和单列的 DAI 余额。
- [Base 并行状态 A/B](verification/BASE_STATE_DELIVERY_AB_20261123.md) · [含费截止时间](verification/MULTIHOP_DEADLINE_ENGINEERING_20261123.md) · [多链盈亏线与时点](verification/MULTIHOP_EXECUTABLE_EDGE_20261123.md)。固定哈希下的 66 池状态交付中位从 725.7 ms 降至 445.5 ms。Base 新事件影子的固定路线 4/4 在 750 ms 内完成含费模型，四例均负。Ethereum 两笔已落块批次付完可见成本后保留 9.77% 和 11.67% 毛差；BSC 精确交易前有毛差、同块末已转负。
- [Robinhood 和 BSC 长交易的资金路径](verification/MULTICHAIN_LONG_ROUTE_SAMPLES_20261123.md)。Robinhood 的三个收据根重建一致，一笔 22 条 Swap 分出 5 条用户路径和 8 次 hook 交换。BSC 的 56 条 Swap 分出 14 条资金路径，最长 5 跳。两个完整对账的样本均为跨资产兑换。
- [Base 常驻图前瞻对照](verification/BASE_RESIDENT_FORWARD_20261123.md) · [BSC 568 池长环筛选](verification/BSC_LONG_FORWARD_20261123.md) · [Ethereum 批次费用异常值](verification/ETH_BATCH_GAS_OUTLIER_20261123.md)。常规影子支持可选常驻对照。Base 八块 48 个扣费报告一致。BSC 两块的 5/11/13 跳样本全金额净额上界均为负。Ethereum 最高 gas 样本的 16 个闭环付完可见费用后仍为正。
- [Rust 常驻池图与多锚离线对照](verification/MULTIHOP_RESIDENT_GRAPH_20261123.md)。块绑定会话支持原子增量与显式完整替换，Base 58 池双锚后续本地扫描 p99 从 0.722 ms 降到 0.200 ms。实池候选和未决报告一致，合成正例的逐腿整数一致。前瞻整笔经济召回待测。
- [多跳 Rust/Python 决策与分段测量](verification/MULTIHOP_RUST_BOUNDARY_20261123.md) · [Base 四池/58 池/66 池 V4 混图](verification/BASE_V4_MIXED_GRAPH_20261123.md)。现有 Rust 短图与 Python 批次、长路定量继续各作参考，长 V2 整数上界的分段合成已接入。Base 新增 8 个无 hook V4 池，同块模型正例为 0，保留未决区间和负报价。
- [BSC 同本金批次回放](verification/BSC_V2_BATCH_COMPARISON_20261123.md) · [Ethereum 执行器两周成本](verification/ETH_BATCH_SELECTOR_COHORT_20261123.md) · [Base V4 池双源核验](verification/BASE_V4_FORWARD_DISCOVERY_20261123.md)。BSC 顺序更新排除了重置储备产生的正净额；Ethereum 三笔回滚经独立收据根确认；Base 12 个 V4 PoolKey 重算一致，六个无 hook 池有双源有限金额报价。
- [前瞻机会筛选与 119 条经济腿批次](verification/MULTIHOP_FORWARD_OPPORTUNITY_20261123.md)。支持按改变的池搜索长环，Base 常规 Multicall 影子保留阶段时钟与原报价。Base 六块和 BSC 一块均无已证实的可执行正净额。Ethereum 历史批次中，117 条 DEX Swap 与两次直接兑换来自 40 个短闭环，共用一笔贷款，计直接付款和 gas 后有可见正净额。
- [BSC 和 Base 多跳交易前状态回放](verification/MULTIHOP_PRETRADE_REPLAY_20261123.md)。BSC 已完整复现 5+1 跳所在交易，五跳毛差从精确前置报价的 0.01580 USDT 降至支路实得的 0.01339 USDT，下一块复报价转负。Base 的 35 条 V4 交换与回执一致，后续同一 UserOperation 因 nonce 拒绝，四池有限金额对照亏损。扩扫仍未证实几十跳的纯串行资金路径。
- [多链长交易尾部与资金深度](verification/LONG_SWAP_TAIL_20261123.md)。Base 回执出现 35 条 Swap 和 2 个 V4 池，BSC 的 80 条样本由 20 个四次交换的调用组构成，另有 5 跳闭环及一跳利润兑换的资金证据。新增只读回放分别统计事件、池、调用分组与有凭证的资金路径。
- [中小池闭环增量与整数金额认证](verification/MULTICHAIN_CLOSURE_SIZING_20261123.md)。在 retained Ethereum/BSC 快照中比较新池组成的回路，对最多 400 个不同池执行保守上界与精确整数寻优，明确未决区间。Robinhood 已有可持久化游标的离线影子提示回放，实时缺口回补和真值定价仍待在前瞻窗口完成。
- [中小池扩样与百跳闭环](verification/MULTICHAIN_TAIL_DEPTH_20261123.md)。Ethereum 与 BSC 分别核验 798、568 个双边非零 V2 池，Robinhood 严格身份核验 214 池。BSC 在 100/101 个不同池上完成整数报价，手续费后毛差为负；Robinhood 找到 100/109 池的拓扑闭环，其长环有限金额和整笔价值仍待验证。100–400 跳的研究对照见核验记录。
- [Ethereum、BSC 实时影子扫描与 Robinhood sequencer 接入](verification/MULTICHAIN_FORWARD_20261123.md)。Ethereum 的双 DEX 搜索发现四跳正毛差，十档资金均未覆盖基础 gas；BSC 20 个块的 12 池图均取得无正边际环证书，另有 3/30/102 串行跳的整笔余额复核。Robinhood 已解码 136 个连续有序消息并用官方 RPC 锚定两个块。目前是已结束的有界观测，稳定净利和持续运行可靠性待验证。
- [四链多跳机会的免费数据实证](strategies/MULTICHAIN_MULTIHOP_DISCOVERY.md) · [可复核数据](verification/MULTICHAIN_DISCOVERY_20261122.json)。Ethereum、BSC 和 Robinhood 已复核历史成交或固定块状态；四链仍缺同窗、含完整成本和排序约束的前瞻经济证据。
- [多跳套利实施 TODO](strategies/MULTIHOP_ARBITRAGE_TODO.md) · [2026-11-22 离线复核](verification/MULTIHOP_RESEARCH_20261122.md)：两池 V2 门槛漏报已修；同哈希离线回放、逐候选归因、Anvil 整笔复核及 Aleph RTX 4070 Ti 对照见[第一批实现验证](verification/MULTIHOP_IMPLEMENTATION_20261122.md)。真实 Base 窗口的整笔净额与召回仍待测。
- [Wave 23–31 `208e3e8..07aa611` 复核全量修复（P1/P2.1/P2.2/P3）与波次实测核验](verification/WAVE23_REVIEW_FIXES_AND_ANTITOXICITY_20261121.md)
- [2026-11-21 `208e3e8..07aa611` 审查结论复核](verification/REVIEW_208E3E8_07AA611_20261121.md)
- [2026-11-21 工具链与依赖升级核验](verification/TOOLCHAIN_UPGRADE_20261121.md)
- [2026-11-20 利润引擎安全复核修复记录](verification/SECURITY_REVIEW_FIXES_20261120.md)
- [Wave 21–22 Aero Slipstream 2、Bybit Spot V5 与 600-Tick 样本外实测核验](verification/BASE_AERO_CL2_BYBIT_600TICK_20261119.md)
- [Wave 19–20 做市生命周期、`TickMath` 闭上界、Keep-Alive 轮换与 2,942 块长窗口综合核验](verification/BASE_1000TICK_LONG_WINDOW_READINESS_20261119.md)
- [Wave 17–18 Coinbase Limit IOC 优先、并发亚块采集与 300-Tick 复测核验](verification/LIMIT_IOC_CONCURRENT_FASTPOLL_20261119.md)
- [Wave 15–16 双平面软件 EOA 托管、WSL Docker 隔离与 300-Tick 样本外核验](verification/SOLO_EOA_CUSTODY_AND_WSL_DOCKER_20261118.md)
- [Wave 13–14 自适应做市、样本外持久化执行、策略-权威桥接与容量雷达核验](verification/ADAPTIVE_OOS_STRATEGY_AND_AUTHORITY_BRIDGE_20261118.md)
- [Wave 11–12 可配置本金风控、动态容量与 Coinbase WS FIFO 做市核验](verification/DYNAMIC_CAPACITY_RISK_AND_WS_MAKER_20261118.md)
- [Wave 9–10 扩展生态、Maker-Hedge、借贷清算与隔离签名仓核验](verification/ECOSYSTEM_MAKER_LIQUIDATION_AND_AUTHORITY_20261118.md)
- [Base 100-Tick Multicall3 多资产与双源 RPC 实测核验](verification/BASE_100TICK_MULTICALL_CAMPAIGN_20261118.md)与[早期 3-Tick 核验](verification/PRELIVE_PROFIT_BRIDGE_20261118.md)
- [准实盘盈利操作手册](operations/PROFIT_ENGINE_PRELIVE_RUNBOOK.md)
- [CTO 全路线推进与 P1–P4 终验记录](verification/CTO_FULL_ROADMAP_COMPLETION_20261118.md)
- [自主机会引擎与四路并行升级核验](verification/AUTONOMOUS_OPPORTUNITY_ENGINE_20261118.md)
- [外部审计报告原文](references/EXTERNAL_OASIS_AUDIT_20261115.md)与[逐项复核](verification/EXTERNAL_OASIS_AUDIT_REVIEW_20261115.md)
- [Base Denim 头部时间戳观察](verification/BASE_DENIM_HEADER_20261115.md)
- [Wintermute 对手方观察：归档读取被拒绝](verification/WINTERMUTE_COUNTERPARTY_20261115.md)
- [持续执行及未完成项](strategies/NEXT_STAGE_EXECUTION.md)与[公共只读采集](strategies/PUBLIC_RPC_OBSERVATION.md)
- [Base 发布和恢复边界](operations/LIVE_RELEASE.md)
- [Phase 1 实验锁](strategies/PHASE1_LP_EXPERIMENT_LOCK.md)和[生产准备记录](operations/PREPRODUCTION_COMPLETION.md)
- [RPC 与证据管线](architecture/LP_MARKET_FEATURE_PIPELINE.md)和[控制台读模型](architecture/CONSOLE_READ_MODEL.md)
- [历史证据报告](verification/)及本机 `reports/evidence/`。已提交的原始证据和失败记录应保留。
  历史实现索引可通过 `git show 5cea5f7:AGENTS.md` 查询。
