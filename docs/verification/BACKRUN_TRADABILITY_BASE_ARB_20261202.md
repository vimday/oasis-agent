# Base 与 Arbitrum backrun 长尾复扫：Base 有真环但付不起 gas，Arbitrum 样本内无环（只读）

> 12 月 3 日晚的逐跳回放修正了本文的报价归因。[费率溯源与新证据](L2_BACKRUN_FEE_RECONCILIATION_20261203.md)

北京时间 2026-12-02。承接 [BSC/Ethereum 逐跳模拟](BACKRUN_TRADABILITY_BSC_ETH_20261202.md) 的结论：免费层在两条链上都没有可做的环。该文档建议测 gas 更低的 L2。本次把长尾扫描和逐跳模拟流水线搬到 Base（8453）和 Arbitrum One（42161）。只读，不签名、不广播、不发 bundle，USD 0。

**结论：**
- **Base：模型的正环经逐跳模拟后大部分消失，剩下的付不起 gas。** 100 个块（2 秒一块，约 8 分钟）、19 笔 router swap 中，零 gas 下 383 次正环、去重 15 个，其中 2 个按块 gas 价仍为正。逐跳模拟（钉在环最优的那个块）后 15 个里 13 个为亏，2 个纯 Uniswap V3 环为正，但毛利只有 0.000649 和 0.000414 USDC（6 位小数的 649 和 414 个单位），而 300k gas 在 Base 0.001 gwei 下约 0.001 USD——连 L2 的 gas 都盖不住。
- **Arbitrum：同窗口内没有任何正环。** 100 个块目标只观察到 2 笔 router swap（250ms 块，探针按 ws 头推进，公共端点掉块多），零 gas 正环 0 个。样本不足，不能下结论，但窗口内没有信号。
- **与 BSC/Ethereum 的差别在于量级：** BSC 的假环账面 10 USD（税币假象）、Ethereum 的真环 0.03-0.06 USD（gas 之下）。Base 的假环只有 0.17 USD、真环 0.0006 USD。四条链的免费层 backrun 全部不可执行。

## 链配置核实（2026-12-02，PublicNode 免费公共端点）

| 项 | Base | Arbitrum |
| --- | --- | --- |
| Uniswap V3 工厂（feeAmountTickSpacing(500)=10） | `0x33128a8f…f6fdfd` | `0x1f98431c…1f984` |
| Uniswap V2 工厂（allPairsLength） | `0x8909dc15…e18ec6`（3,087,980） | `0xf1d7cc64…0fbcf9`（8,901） |
| BaseSwap V2 | `0xfda619b6…faa8bb`（8,313） | — |
| SushiSwap V2 | `0x71524b4f…22859`（6,184） | `0xc35dadb6…bc74c4`（33,004） |
| Camelot V2 | — | `0x6eccab42…3a652`（4,460，30 bps 实测） |
| Aerodrome V2 | `0x420dd381…e40da`（getFee=30 bps volatile） | — |

Camelot 的 30 bps 由 `getAmountOut` 实测对账：WETH/USDC 池报价与 30 bps 恒积公式逐位一致（FEE_DENOMINATOR=100000，feePercent=300）。Aerodrome V2 的 volatile 池同样实测：`getAmountOut(0.1 WETH)` 与 30 bps 公式比值 1.000000。Aerodrome CL（SlipStream，`getPool(addr,addr,int24 tickSpacing)`，3,703 个池）接口与 V3 的 uint24 费率不同，本次未纳入，记为待办。

## 方法

1. `run_multichain_block_shadow.py` 的 `CHAINS` 加 `base` 和 `arbitrum`，`Chain` 增 `velo_v2` 字段（Velodrome 系工厂，`getPool(tokenA,tokenB,bool stable=false)`，费率发现时用 `getFee(pool,stable)` 解析）。`discover()` 支持 v2/v3/velo 三种工厂；velo 池的 `factory()` 返回 PoolFees 合约而非工厂本身，跳过该交叉核对，只核 token 身份。
2. `probe_bsc_backrun_longtail.py` 加两链的 router 表（地址均核实有部署代码），`SWAP_TOPICS` 加 Aerodrome V2 的 `Swap(address,address,int256,int256)`（`0xa4228e1e…`）。
3. 逐跳模拟与 BSC/Ethereum 同一套：`verify_cycle_tradability.py` 的 `V2_FEE_BPS` 加 `aerodrome_v2`/`baseswap_v2`/`camelot_v2`（均 30 bps），CycleSim 运行时代码不变（SHA `27006565e1e76296`）。
4. Base 探针 100 块目标，Arbitrum 同。Arbitrum 块 250ms 一块，公共 ws 头流跟不住时按观察到的头走。

## 结果

### 扫描

| 指标 | Base | Arbitrum |
| --- | ---: | ---: |
| 含 router swap 的块 | 17 | 2 |
| router swap | 19 | 2 |
| 长尾池进图 | 14 | 1 |
| 零 gas 正环（次数） | 383 | 0 |
| 去重后的环 | 15 | 0 |
| 按块 gas 价仍为正 | 2 | 0 |
| 模型最佳净利 | 0.1707 USD | 0 |
| 盈亏平衡 gas 价 p50/p90 | 0.0011/0.0443 gwei | — |
| 账本请求 | 197 | 115 |

Base 的 19 笔 router swap 里 11 笔无 Swap 事件（router 收款类操作），8 笔命中图中池。模型前 15 个环全部是锚币池（WETH/USDC/cbBTC/USDbC），不经过长尾池——与 BSC 不同，长尾没有制造假机会。

### Base 逐跳模拟（前 15 个环，钉在出现块）

| 组合 | 个数 | 模型净利 | 模拟结果 |
| --- | ---: | ---: | --- |
| USDC→(V3)→WETH→(Aerodrome V2)→USDC | 2 | 0.17 / 0.044 USD | 亏 0.50 / 0.31 USDC |
| 含 Aerodrome V2 跳的 3 跳环 | 7 | 0.0001–0.0024 USD | 全亏 |
| WETH 起点的 3 跳环 | 2 | 0.0023/0.0018 USD | 亏（WETH 计价，约 −0.10/−0.12 USD） |
| 纯 V3 三跳环 | 4 | 0.0001–0.0006 USD | 2 正（+649/+414 USDC 单位），2 亏 |

两个为正的环都是 USDC→WETH→中间锚→USDC 的纯 V3 环，毛利 0.000649 / 0.000414 USD，跳上 gas 299,765 / 299,780。Base 0.001 gwei 下 300k gas ≈ 0.001 USD，覆盖不了；要付 sequencer 优先费更差。

**模型与模拟的差距来源：** 最大环（模型 +0.17 USD）逐跳执行亏 0.50 USDC。第一跳 V3 出 0.1366 WETH、第二跳 Aerodrome V2 出 226.47 USDC，两跳都在真实池上成交。Aerodrome 池的 `getAmountOut` 与 30 bps 恒积公式逐位一致，排除费率问题；差距在扫描器的 V3 报价模型上（该数量级下比实际成交乐观约 0.5%），与 Ethereum 那次"模型为正、执行为亏"的模式一致。

## 限制

- Base 只观察 17 个含 swap 的块（约 8 分钟），未覆盖高波动。Arbitrum 样本（2 笔）不足以判断任何事。
- Aerodrome CL（SlipStream）未纳入图；Base 上它是主力 CL 场所之一，纳入后长尾覆盖会更好。
- 免费公共端点在 Arbitrum 的 250ms 块节奏下头流不稳，掉块未计数。
- 免费 pending 流两条 L2 都没有先看到任何 swap（`pending_seen=0`），本机观察，不作提前量结论。

## 证据与预算

归档 `reports/research/base-backrun-longtail-20261202/` 与 `reports/research/arbitrum-backrun-longtail-20261202/`（不进 Git）。SHA-256 前缀：Base 扫描 `9ec148e43018a998`，Base 出现块验证 `2dff360273b66c76`，Arbitrum 扫描 `91edd25a834249d6`，Base 探针源码 `a4653dd655c47fe0f90fe3f1bb3ea84c6b5ae225578903570245a3ee0d35ed7f`。模拟器运行时代码 SHA `27006565e1e76296`（未变）。全部免费公共端点只读请求，原账本预留，USD 0。

## 下一步（需 owner 决定）

1. **四条链（BSC、Ethereum、Base、Arbitrum）的免费层 backrun 均暂停。** 真环毛利从 Ethereum 的 0.03-0.06 USD 缩到 Base 的 0.0006 USD，趋势是 gas 越便宜价差被竞争吃得越干净。
2. 若继续收集数据：把 Aerodrome CL 工厂分支加进 `discover()`（`getPool(addr,addr,int24)`，tickSpacing→费率映射 1→100、50/100→500、200→3000、2000→10000），并在高波动时段重跑 Base。
3. Arbitrum 需要更长的窗口或付费头流才有统计意义；免费公共端点在 250ms 块下不适用。
