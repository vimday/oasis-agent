# rETH Burn 实测贿赂曲线、Ekubo/UniV4 真实成交解码、主网分叉 Gas 压缩与实时影子核验（2026-12-23）

本记录核验 Wave 8 的四项工程交付及其在 Aleph 上的以太坊主网真实只读与分叉回放实证：（1）40 笔真实主网 `debug_traceTransaction` 出块贿赂曲线与调用树 gas 分解；（2）90 张留存回执的 Ekubo/UniV4/UniV3 真实成交解码与 40 块归档 `N-1` `UniV3 QuoterV2` 含冲击报价对照；（3）`OasisInventoryBurnExecutor.sol` 极速路径 `executeInventoryBurnExact` 并在 Aleph Docker Cancun Anvil 主网分叉（区块 `26,676,034`）对决 `0x3f64`；（4）实时主网 8 区块 rETH burn 影子运行及 Aleph 有界 7 天前向采集上线。全程零私钥、零签名、零主网广播、USD 0，全部产物标记 `execution_eligible: false`、`release_permitted: false`。

## 1. 提交与交付物

| 提交 | 内容 |
| --- | --- |
| `9131760` | `scripts/collect_reth_burn_bribe_traces.py`、`src/oasis_agent/fastpath/burn_bribe_model.py` 及 2 份单测（37 测）：账本限额分层 `debug_traceTransaction`（`callTracer`）采集器与纯整数经验贿赂模型（`cell -> class -> global` 层次分位查询，去重代理 `delegatecall` 后的真实 `0d/1d/2d/3d+` 调用树 gas）。 |
| `98061e2` | `src/oasis_agent/fastpath/reth_shadow_monitor.py`、`scripts/run_reth_burn_live_shadow.py` 及单测（15 测）：实时主网只读影子监控器与纯整数不可变两区虚拟库存账本（`1.077 rETH + 1 wei` 哨兵、`0.652 ETH`、`<= 0.10 Gwei` 虚拟补库、UniV4 方向校验与同块实盘反事实对照）。 |
| `ef8e267` | `scripts/reconstruct_reth_burn_executable_quotes.py` 及单测（23 测）：双模式可执行报价器——离线零 RPC 全量校验 `evidence` 哈希并解码 Ekubo 匿名日志 / UniV4 `Swap` / UniV3 `Swap` 真实成交，以及归档 `N-1` `Multicall3` 捆绑 `UniV3 QuoterV2` 多 tick 冲击报价与 `UniV4 StateView`。 |
| `e2f61e3` + `87b84c5` | `contracts/src/OasisInventoryBurnExecutor.sol`（位打包 `_hotConfig` 单槽 5 项守卫 + 零持久 `SSTORE` 极速入口 `executeInventoryBurnExact`，保留全部两区托管不变量与 0 Slither 告警含 INFO）、`contracts/test/OasisInventoryBurnExecutor.t.sol`（14/14）、`scripts/run_reth_burn_fork_replay.py` 与单测（9/9，含过期产物守卫）。 |

## 2. 40 笔真实主网调用树贿赂曲线（Aleph，免费 dRPC）

- 面板基底：合并两日面板 + Run 0001 + Run 0002（`26,675,912–26,691,353`，`15,442` 连续区块、`678` 笔 burn、`111` 张回执、`gaps: []`、`merged_panel_sha256 = b4e4d39a…`）。
- 产物：`reports/research/reth-burn-bribe-traces-20261223/bribe_traces.json`（`trace_sha256 = 8a971799a3f421c566ba085618e40550947e469554a0a1a636d953fb4b4ed086`）与 `bribe_model.json`（`report_sha256 = 2d99f0f0d3efc9ec386f43dcf53094cc0d68c71f8dc2db7fb18eae2a8f79fbd5`）。
- 预算：`40/40` 笔追踪 + `40/40` 权威块头，原账本消耗 `81 / 110` 次免费请求，USD 0，`fault: null`。

### 2.1 `inventory_like`（`0x3f64`）与 `atomic_like` 出块支付对比

| 类别 | baseFee 档 | n | 有 `coinbase` 贿赂 | 出块总支付占赎回 ETH p50 | `coinbase` 占出块支付 p50 | 出块总支付 p50 |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| `inventory_like` | 全部 | 20 | **20 / 20（100%）** | **`99 bps`**（p25 `79` / p75 `109` / p90 `127`） | **`100.0%`**（优先费全为 0） | `0.000082 ETH` |
| `inventory_like` | `0–0.05 Gwei` | 2 | 2 | `119 bps` | `100.0%` | `0.000085 ETH` |
| `inventory_like` | `0.05–0.1 Gwei` | 9 | 9 | `109 bps` | `100.0%` | `0.000085 ETH` |
| `inventory_like` | `0.1–0.2 Gwei` | 5 | 5 | `93 bps` | `100.0%` | `0.000071 ETH` |
| `inventory_like` | `0.2–0.4 Gwei` | 4 | 4 | **`55 bps`** | `100.0%` | `0.000043 ETH` |
| `atomic_like` | 全部 | 20 | 8 / 20（40%） | **`131 bps`**（p25 `45` / p75 `142`） | `0.0%`（多数走优先费） | `0.000488 ETH` |

> **核心经济实证**：随着 `baseFee` 从 `< 0.05 Gwei` 升至 `0.2–0.4 Gwei`，`0x3f64` 支付给构块者的费率反而从 **`119 bps` 单调降至 `55 bps`**（腰斩以上）。原因在于高 `baseFee` 率先压垮纯原子对手的边际出价能力（次高出价塌陷），轻库存机器人在提高胜率的同时显著扩大自身净留存。

### 2.2 调用树真实 `0d / 1d / 2d / 3d+` Gas 分解

- `inventory_like` `1d`（`n=16`）：总 gas min/p50/max = **`190,451 / 193,686 / 210,786`**，内部 `rETH.burn` p50 **`52,397`**、`distributeBalance(true)` p50 **`18,478`**。
- `inventory_like` `2d`（`n=1`）：总 gas **`234,128`**，`burn = 52,397`，`2 × distributeBalance = 36,956`（精确为 `2 × 18,478`）。
- `atomic_like`：`0d` p50 `430,135`（`n=10`），`1d` `235,007–1,288,009`（`n=2`），`2d` p50 `289,675`（`n=3`），`3d+` p50 `642,704`（`n=5`）。

## 3. Ekubo / UniV4 真实成交解码与 `UniV3 QuoterV2` 多 tick 冲击对照

- **离线 90 张回执全量解码（0 RPC）**：`reports/research/reth-burn-exec-quotes-offline-2d-20261223/executable_quotes.json`（`report_sha256 = e7c1dd94…`），场地分布：`ekubo_only = 27`、`multi_venue = 24`、`inventory_only = 21`、`univ3_only = 8`、`univ4_only = 5`、`other = 5`。
  - 在 `27` 笔精确匹配（0 误差）的单场原子成交中：真实成交价差 `realized_spread_bps` 中位数 **`136 bps`**（min `74` / p25 `129` / p75 `145` / max `149`，`0/27` 毛利非正）；**gas 占真实毛利比例中位数高达 `98.87%`（p75 `99.97%`）**，其中 `< 0.01 rETH`（`n=12`）gas 占比中位数 `98.79%`、p75 `99.90%`、中位毛利 `0.000101 ETH` 而税前净剩仅 `0.00000128 ETH`（0/12 亏损，实证纯原子 PGA 已卷至 `0.1%–1.2%` 残余毛利，无法承受高 `baseFee` 下额外 25k–35k gas 底噪）。
- **40 块归档 `N-1` `UniV3 QuoterV2` + `UniV4 StateView`（`41/55` 免费请求，USD 0，`fault: null`）**：`reports/research/reth-burn-exec-quotes-live-wave8-20261223/executable_quotes.json`（`report_sha256 = 215461bfdd46bf9db98fbeaa84fa59fd48f40e553fed2abc489a905ddcec63af`）。
  - `UniV3 QuoterV2` 相对 `spot_upper_bound` 的真实多 tick 冲击中位数 **`159 bps`**（p75 `182 bps`，max `239 bps`）：48 笔 burn 的现货上界毛利总和 `3.967 ETH` 经真实冲击折减至 **`1.160 ETH`（−70.8%）**。
  - 在 `9` 笔重叠的精确 Ekubo 成交中，Ekubo 在 **`6/9`（66.7%）** 上优于 `UniV3 QuoterV2`（中位省 `+3 bps`、p75 `+8 bps`、max `+21 bps`），且同时比 UniV3 节省约 `43k–59k` gas。
  - **诚实注记**：主网 UniV4 高频池 `0xf24af07c…4f4d` 实为 `wstETH/rETH`（汇率约 `1.078`）而非直接 `ETH/rETH`（直接 `ETH/rETH` 为 `0xc1acf514…` 与 `0xe8cd99d0…`），因此 `univ4_spot_gross_upper_wei` 仅作跨币种对照、不作直接 ETH 成本采纳（实时影子引擎的方向守卫已自动拒收该池并回落至 `univ3_500`）。

## 4. Aleph Docker Cancun Anvil 主网分叉 Gas 对决（真实 Rocket Pool 字节码）

- 产物：`reports/research/reth-burn-fork-replay-26676034-20261223/replay.json`（`report_sha256 = 7f041c614ebc8dc61071ce4578d8a5db2046e7b2f1183d771ca6679734228847`）。
- 分叉锚点：Ethereum Mainnet 区块 `26,676,034`（`fork_block_hash = 0x51640ffe…e9b5`，真实 `rETH` `0xae78736c…` `reth_code_sha256 = 77d2fa69…`，真实 minipool `0x3c1441be…`，燃烧精确 `6,026,358,438,978,224 wei` rETH，支付精确 `91,675,000,000,000 wei` `coinbase` 贿赂）。

| 执行路径 | 实测 Gas | 相对 `0x3f64`（`193,686`） | 相对最快 Ekubo 原子（`227,000`） | 赎回 ETH / 残差 / 哨兵 |
| --- | ---: | ---: | ---: | --- |
| `0x3f64` 主网原交易 `0x5909c368…`（无托管守卫） | `193,686` | 基准 | `−33,314` | `7,099,985,205,000,018 wei` |
| **Path A：`OasisInventoryBurnExecutor.executeInventoryBurn`**（全量 nonce/事件/预查） | `253,516` | `+59,830` | `+26,516` | 精确一致 / `0 wei` 残差 / `1 wei` 哨兵保留 |
| **Path B：`OasisInventoryBurnExecutor.executeInventoryBurnExact`**（位打包 `_hotConfig` + EIP-2930 11 项/35 槽 AL + 白名单开启 + 全套两区托管） | **`201,968`** | **`+8,282`**（相对 Path A **省 `51,548` / −20.3%**） | **`−25,032`** | 精确一致 / `0 wei` 残差 / `1 wei` 哨兵保留 / `lastNonce = 0` |

## 5. Aleph 实时主网 8 区块影子运行与 7 天前向采集上线

- **实时主网影子**：`reports/research/reth-burn-live-shadow-20261223/shadow_report.json`（`report_sha256 = eeb8a1e6e1217f34d31294034e3a67c4749413281705be3187f3c16a534ee995`），连续跟踪实时主网 8 个区块（`26,691,690–26,691,697`，0 漏块），`baseFee = 0.151–0.185 Gwei`，自动拒收非 `ETH/rETH` 方向的 UniV4 池并采用 `univ3_500` 实时价差 `119 bps`，消耗 `29/45` 次免费请求，USD 0，`fault: null`，虚拟两区库存 `1.077 rETH + 1 wei` / `0.652 ETH` 零漂移。
- **Aleph 有界 7 天只读前向采集已启动**：PID `1833893`（`reports/research/reth-burn-campaign-7d-drpc-20261223/campaign.pid` 与 `campaign.log`），每 `7,200 s` 采集一次，硬上限 `--max-runs 84`、`--campaign-max-requests 3500`、USD 0、`execution_eligible: false`。启动后已立即完成 **Run 0003**（`runs/0003-26691354-26691687`，`334` 块、`8` 笔 burn、`8` 张回执、`14` 次免费请求、`cumulative_requests = 51 / 3,500`、`fault: null`），将主网无缝连续观测窗口推进至 **`15,776` 区块（`26,675,912–26,691,687`，`686` 笔 burn、`119` 张回执）**。
  - 随时干净停止命令：`ssh aleph 'touch ~/funspace/oasis-agent/reports/research/reth-burn-campaign-7d-drpc-20261223/STOP'`

## 6. 门禁复核与剩余边界

- **本机全量门禁**：`compileall`、`ruff check`、`ruff format --check`（1,076 文件）、`mypy src`（419 文件）、`pytest`（`7,448` 全仓 + `9` 修正后分叉回放 = **`7,457 passed, 138 subtests passed`**）、`make contract-check`（Foundry 全部套件含 `OasisInventoryBurnExecutor.t.sol` `14/14`、`forge fmt --check`、`forge lint` 0 告警）、`make security-check`（`pip_audit`、`bandit` `178,760` 行 0 Medium/High、`scripts.check_secrets`）、`make contract-security-check`（Slither 109 合约 / 94 检测器，**`OasisInventoryBurnExecutor.sol` 全级别 0 告警含 INFO**）、`git diff --check` 全退出 0。
- **Aleph 回归**：Wave 8 5 个单测文件 `83 passed, 1 skipped`（跳过仅因 Aleph 使用 Docker Foundry 而非本地 `anvil` 二进制，随后已用 Docker Foundry 完成真实主网分叉回放）。
- **剩余边界**：`executeInventoryBurnExact` 仍有约 `8.3k` gas 托管安全成本（权限/暂停/哨兵/白名单）高于无守卫的 `0x3f64`；UniV4 直接 `ETH/rETH` 池（`0xc1acf514…`、`0xe8cd99d0…`）与 Ekubo 链上实时 quote 尚未接入 `live-shadow-engine` 实时定价；主网任何真实资金或签名操作仍未授权。
