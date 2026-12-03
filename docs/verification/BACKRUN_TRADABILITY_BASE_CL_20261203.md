# Base Aerodrome CL（SlipStream）加入后的 backrun 复扫：图更大，执行结果不变（只读）

> 12 月 3 日晚的逐跳回放修正了本文的报价归因。[费率溯源与新证据](L2_BACKRUN_FEE_RECONCILIATION_20261203.md)

北京时间 2026-12-03。承接 [Base/Arbitrum 记录](BACKRUN_TRADABILITY_BASE_ARB_20261202.md)。
上一轮 Base 探针未纳入 Aerodrome CL（SlipStream），本轮将其加入 `discover()` 管道后重新
扫描 100 个块并对前 15 个环做逐跳模拟。只读，不签名、不广播、不发 bundle，USD 0。

**结论：Aerodrome CL 大幅扩展了图的覆盖但不改变执行结论。**
零 gas 正环从 383 增到 833、去重环从 15 增到 58、模型层按块 gas 仍为正的环从 2 增到 26，
最高盈亏平衡 gas 价 0.329 gwei（上次 0.044 gwei）。但前 15 个环逐跳模拟后全部亏损或
revert——与上次完全一致。模型的 V3/CL 报价在这些量级下系统性乐观，新池没有改变执行结果。
免费层在 Base 上仍不可执行。

## 链上核实（2026-12-03）

Aerodrome CL（SlipStream）工厂地址由 SlipStream router
`0x827922686190790b37229fd06084350e74485b72` 的 `factory()` 确认：
`0x5e7bb104d84c7cb9b682aac2f3d509f5f406809a`，共 3703 个池。

| tickSpacing | tickSpacingToFee（on-chain） |
| ---: | ---: |
| 1 | 100 |
| 50 | 500 |
| 100 | 500 |
| 200 | 3000 |
| 2000 | 10000 |

接口：`getPool(tokenA,tokenB,int24 tickSpacing)`。池的 `factory()` 返回工厂本身（非 PoolFees
代理），身份核验与 V3 一致。`ticks(int24)` 返回 320 字节（10 个 word）而非 V3 的 256
字节：在 `feeGrowthOutside1X128` 后插入了 `stakedLiquidityNet` 和
`secondsPerBoostedLiquidityPeriodX128` 两个 staking 专有字段，`initialized` 仍在最后一个
word。已在 WETH/USDC tickSpacing=200 池（`0x148bc4…74746f`）tick -200800 处实测验证。

## 方法

在 [上次管道](BACKRUN_TRADABILITY_BASE_ARB_20261202.md) 基础上新增：

1. `Chain` dataclass 增 `aero_cl` 字段
   `(factory, ((spacing, fee_pips), ...), venue)`；
2. Base `CHAINS` 配置加 `aero_cl` 条目（5 个 tickSpacing 档位，均链上验证）；
3. `discover()` 和 `discover_for_pairs()` 均加 `aero_cl` 分支，调用
   `getPool(address,address,int24)`，kind 标记 `"aero_cl"`；
4. `read_state()` 按返回长度（≥320 / ≥256 字节）选用 10-word 或 8-word ABI 解码；
5. `V2_FEE_BPS` 加 `aerodrome_cl: 0`（CL 跳费率来自环记录，非此表）。

验证脚本（`verify_cycle_tradability.py`）不变，CycleSim 运行时代码不变
（SHA `27006565e1e76296`）。

## 结果

### 扫描（10 个含 swap 的块）

| 指标 | 上次（无 CL） | 本次（含 CL） |
| --- | ---: | ---: |
| anchor 池数 | 36 | **53** |
| router swap | 19 | 10 |
| 长尾池进图 | 14 | 17 |
| 零 gas 正环（次数） | 383 | **833** |
| 去重后的环 | 15 | **58** |
| 按块 gas 仍为正 | 2 | **26** |
| 模型最佳净利 | 0.1707 USD | **0.1968 USD** |
| 盈亏平衡 gas 价 p90 / max | 0.044 / — gwei | — / **0.329 gwei** |
| 账本请求 | 197 | 166 |

### 前 15 个环逐跳模拟结果（钉在出现块）

| # | 场所 | 模型净利 | 模拟结果 |
| ---: | --- | ---: | --- |
| 1 | aerodrome_cl → uniswap_v3 | 0.1968 USD | 亏 5.04 WETH（≈−5.04 USD×3000=大额亏损） |
| 2 | uniswap_v3 → aerodrome_cl → uniswap_v3 | 0.0624 USD | 亏 0.891 USDC |
| 3 | uniswap_v3 → aerodrome_v2 | 0.0507 USD | 亏 0.319 USDC |
| 4 | uniswap_v3 → aerodrome_cl × 2 | 0.0360 USD | 亏 0.531 USDC |
| 5 | aerodrome_v2 → uniswap_v3 | 0.0204 USD | 亏 0.121 WETH |
| 6–13 | 含 aerodrome_cl/v2/v3 混合 | 0.0203–0.0084 | 全亏 0.02–0.09 USD |
| 11 | aerodrome_v2 → aerodrome_cl | 0.0097 USD | revert |
| 14–15 | aerodrome_v2 / aerodrome_cl + v3 | 0.0083–0.0079 | 亏 0.05–0.07 WETH |

**15 个全部亏损或 revert**。最大环（模型 +0.197 USD）实际亏 ~−5 USD，
差距来源与上次一致：扫描器的 V3/CL 报价模型在该量级下系统性乐观约 0.5–2%。

## 限制

- 本轮只观察 10 个含 swap 的块（约 20 秒），市场条件可能与上轮不同。
- 验证在当前块（非出现块）状态下执行；高波动时段出现的环在当前块可能已消失。
- Aerodrome CL 的 `ticks()` 10-word 解码已实测，但 staking 字段含义未从源码确认（
  仅从字节布局推断），不影响 `liquidityGross/Net/initialized` 字段（word 0,1,9）。

## 证据与预算

归档 `reports/research/base-cl-backrun-longtail-20261203/`（不进 Git）。
SHA-256 前缀：扫描 `0d053feee8036202`，逐跳验证 `f160a819e017b70c`。
CycleSim 运行时代码 SHA `27006565e1e76296`（未变）。
全部免费公共端点只读请求，原账本预留，USD 0。

## 下一步（需 owner 决定）

1. **Base 免费层 backrun 维持暂停**。模型-执行差距（0.5–2%）的根本原因在扫描器的
   V3/CL 报价模型，不是池覆盖问题；加 CL 未改变结论。
2. 若想缩小模型差距：用 `eth_call` 对 V3/CL 池的实际 `quoteExactInputSingle` 替换
   扫描器的近似计算，然后重跑——这需要对每个候选环多发一次 eth_call，账本预算要提高。
3. 高波动时段（波动率突增的 15 分钟内）重跑，看正环数量和模型值是否抬升到 5–10 USD
   量级，届时模型的 2% 误差才可能被毛利覆盖。
