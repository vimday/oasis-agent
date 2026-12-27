# Wave 24 · rETH 长窗口前向采集与真实成交配对

2026-12-27 UTC。**长窗口未完成，三池固定档 5 bps 未通过验收。**
主网单源报告在高度 26,723,052 出现两个哈希，采集自动锁停。
336/360 个高度完成了首份观察，末高度有争议。其余 335 个高度内只有 Ekubo
出现两笔目标买入，都有同步收据，都未命中预发的固定数量。两个 v4 池没有样本。
固定档误差未知，无法据此判断是否超过 5 bps。

## 长窗口结果

- 16:00:14–17:07:52，区块 26,722,717–26,723,052。采集退出 1，
  `poll_head / ReorgDetected / locked`，安全原因 `reorg_detected`。
  主观察序列差 24 块，若剔除争议高度则差 25 块。保留两份原始 SQLite、原锁及两条块头响应。
- 采集预留 2,101/2,782 次，含链 ID 1 次、头查询 369 次、状态和深度查询 1,008 次、
  日志查询 672 次、收据 51 次。加上 Wave 23 共 2,919/3,600 次。冲突后未再发出链上请求。
- 两次头查询之间的最小预留间隔为 2,321 毫秒，最小新时隙偏移 3,202 毫秒。
  369 次头查询含 336 次新区块、32 次相同头、1 次冲突。每块重复数由上轮 180/105
  降至 32/336，下降 94.44%。两轮观察时段不同，无法单独归因于调度。
- 主观察序列的 335 对相邻块全部及时报价，提前量 2,200–18,927 毫秒，中位数 6,923 毫秒。
  去除末高度后为 334/334。达到及时性与重复轮询目标，完整 360 块条件未满足。

| 首次观察区间（含两端） | 块数 | 同头重复 | 管理器 Swap | 目标池买入 | 销毁收据 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 26,722,717–26,722,806 | 90 | 6 | 1,881 | 0 | 13 |
| 26,722,807–26,722,896 | 90 | 12 | 1,616 | 2 | 22 |
| 26,722,897–26,722,986 | 90 | 8 | 1,380 | 0 | 12 |
| 26,722,987–26,723,052 | 66 | 6 | 1,243 | 0 | 4 |

### 冲突如何核验

第 2,094 和 2,100 次请求认同第一份块头。第 2,101 次也返回 HTTP 200，
同高度、同父块，时间戳晚一个时隙。两份响应各自的 RLP 哈希均与声明一致。
第一个块头列出 194 笔交易，第二个列出 385 笔。仅据单源不能确定哪份最终在规范链上，
也没有验证交易树和收据树。冲突响应只留作核验，未替换先前状态或继续取数。

| 高度 26,723,052 | 块头哈希 | Unix 秒 |
| --- | --- | ---: |
| 首次观察 | `0x42e48ce757abfd9f23458f75e04ad7b4eea68ac26ee781cc810bffeaec467d2b` | 1798391255 |
| 冲突响应 | `0x217784e5797a946fc01d6d74fd55ff1b7a6f3c9c87522fa90011075f1bfd160c` | 1798391267 |

共同父块为 `0x376e3e07d1af08dd4bd8bc8cfa82eb36403670ae2bd85dbbf586388f389ae783`。
[正式回放](../../scripts/replay_reth_forward.py) 在增强中断审计前后均退出 2，
没有生成 `verified.json`。原中断审计仅支持 HTTP 错误，对这次 200 冲突也退出 2。
[更新后的中断审计](../../scripts/audit_reth_interrupted_forward.py) 要求强制主网块头核验、
同高同父异哈希、相符的故障和安全锁、全量原始字节与预留。冲突头与前序块流隔离核验。
主序列 368 次头查询和含重复的 7,570 条日志通过检查，冲突头单独核对。
输出 `canonical_hash=null`、`acceptance_evaluated=false`，没有正式验收字段。

## 自然成交与报价

336 个观察块都扫描了两管理器，共 7,019 条日志，在 327 块中解出 Ekubo 308 个、
v4 5,812 个 Swap，涉及 4,891 笔交易及 569 个管理器与池 ID 组合。
争议高度的第一份状态有 3 个非目标 Swap。剔除该高度，另外 6,117 个 Swap 中仍只有
两笔目标买入，覆盖 1/3 池。两笔均在同一交易内直接交付并销毁，收据 2/2 已在销毁采集中留存。
以下两个事件也出现在销毁样本内，不能重复计数。

| 池 | 买入 / 反向 | 同步收据 | 19 档命中 | 32 档命中 | 固定档误差 |
| --- | ---: | ---: | ---: | ---: | --- |
| Ekubo `964a1828` | 2 / 0 | 2/2 | 0/2 | 0/2 | 未知 |
| v4 `c1acf514` | 0 / 0 | 无样本 | 未知 | 未知 | 未知 |
| v4 `e8cd99d0` | 0 / 0 | 无样本 | 未知 | 未知 | 未知 |

### 两笔真实买入的独立诊断

按池内 ETH 输入计算，差额方向为曲线报价减实付。下表仅检查事前冻结曲线在实际数量处的值。
所购数量在成交后才确定，两个档间值都不属于固定预报。

| 区块 / 收据序号 | rETH 输出 wei | 父块提前量 | 相邻固定档 rETH | 曲线 ETH wei | 实付 ETH wei | 差额 wei |
| --- | ---: | ---: | --- | ---: | ---: | ---: |
| 26,722,816 / 625 | 38413411535439835 | 7,249 ms | 0.03–0.04 | 44988563921712333 | 44988563921712333 | 0 |
| 26,722,832 / 728 | 70764281490227677 | 7,068 ms | 0.06–0.08 | 82879014627944902 | 82879014627944904 | −2 |

两笔绝对误差分别为 0 和 `2500/10359876828493113` bps。原 19 档的最近数量都是
0.05 rETH，新增档将最近数量分别改为 0.04 和 0.08 rETH。相对数量距离中位数由
29.75% 降至 8.59%，新增精确配对为 0。距离变小不能当作价格误差或命中率改善。

### 数量与其他成交路径

- 51 个不同区块各有一笔销毁，取得 51/51 份成功收据。37 笔只看到 rETH 自身日志，
  另有 2 笔 Ekubo、5 笔 v4、4 笔多场所、3 笔其他。按直接成交证据核对，
  2 笔为上表的买入，其余 49 笔不符合直接成交条件。
- [按交易检查数量](../../scripts/reth_size_opportunities.py)。51 笔销毁中原 19 档、
  合并 32 档各命中 0 笔，最近数量相对距离中位数从 21.29% 降至 6.17%。
  已验证父块抵押 ETH wei 记为 C，汇率 WAD 记为 R。
  `floor(C × 10^18 / R)` 及按整数兑付倒推的上界 `floor(((C + 1) × 10^18 − 1) / R)`
  均精确命中 0/51。销毁量只能用于诊断，不能替代目标池输出量。
- [事后核对存入](../../scripts/reth_burn_funding.py)。51 笔销毁事件前共见 333 条
  同收据 rETH 存入日志。把存入额加入 C 后向下取整，可还原 37/51 笔的销毁量，
  其中目标交易 1/2。两笔目标交易各有 6 次存入，子块剩余抵押分别为 1 和
  7,042,990,247,636 ETH wei。51 笔均满足父块抵押加已见存入减兑付等于子块抵押。
  用 WAD 汇率反算兑付款，49 笔相等，2 笔比实际少 1 wei。观测等式无法证明调用次序、
  排除相互抵消的其他流量或替代独立余额对账。存入与子块余额不得用于父块报价。
- [两跳收据](../../scripts/reth_wsteth_receipts.py) 中 4 笔符合 WETH → wstETH → rETH → 销毁，
  证据序号 434、677、735、749。逐项核对 WETH 包装及付款、wstETH 转账、两个 Swap、
  rETH 到账及转零销毁、销毁事件。按 [v3 工厂](https://docs.uniswap.org/contracts/v3/reference/deployments/ethereum-deployments)
  和 [PoolAddress](https://github.com/Uniswap/v3-periphery/blob/main/contracts/libraries/PoolAddress.sol)
  重算 100 pips 池为 `0x109830a1aaad605bbf02a9dfa7b0b92ec2fb7daa`，按
  [v3 事件定义](https://github.com/Uniswap/v3-core/blob/v1.0.0/contracts/interfaces/pool/IUniswapV3PoolEvents.sol)
  核对方向。第二跳为 v4 `f24af07c`，不在目标三池内。
  [管理器日志](../../scripts/reth_route_activity.py) 另见 25 个相关池 Swap，
  没有同交易 Ekubo ETH/wstETH 与 v4 wstETH/rETH 两跳候选。两处口径不同，不能相加。

## 报价深度与计算对照

下表使用首次观察的 336 份状态，包含有争议的末高度。及时列只计有相邻子块的 335 份。
单 tick 与跨 tick 对照使用相同的 32 档。重复状态按块统计，不等于独立成交样本。

| 池 | 单 tick 可报 | 跨 tick 可报 | 原 19 档可报 | 新 13 档可报 | 跨已初始化 tick | 提前可报 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Ekubo | 8,515 | 10,080 | 5,712 | 4,368 | 1,565 | 10,050 |
| v4 C1 | 9,408 | 9,408 | 5,040 | 4,368 | 0 | 9,380 |
| v4 E8 | 2,016 | 8,736 | 4,368 | 4,368 | 2,352 | 8,710 |
| 合计 | 19,939 | 28,224 | 15,120 | 13,104 | 3,917 | 28,140 |

共尝试 32,256 档次，87.5% 可报，新增档全部可报。用仓库锁定的 v4-core 与
[本地 Forge 夹具](../../tests/fixtures/RethDirectMultiTickQuote.t.sol) 检验两个 v4 池的
18,144 次可报结果，去重 54 个向量，其中 7 个跨 tick，最大成本差 0 wei。
E8 的 0.06 rETH 成本偏移 1 wei 时被拒绝。Ekubo 的 10,080 次可报结果去重后有 90 个向量，
用 125 位十进制模型复算，最大成本差 0 wei，两笔档间曲线数值也通过复算。
未做 Ekubo Core 合约差分。另以 22 个旧成交量逐块检查深度，
E8 单 tick 覆盖 0/7,392，跨 tick 覆盖 7,392/7,392。所有对照均排除在验收外。

## 试验设计与边界

本轮只在 Ethereum 主网做一次只读前向观察。开始前固定 360 个连续新区块，采用
[以太坊 12 秒时隙](https://ethereum.org/developers/docs/blocks/)。
每次获得新头后，等到该块时间戳加 15,200 毫秒再查下一头。只有成功返回相同区块时，
才在两秒后继续轮询。每次请求仍要先在原账本预留，最小间隔 350 毫秒。
等待时每 250 毫秒检查 STOP，预留前和发出请求前再检查。预留后取消仍占用额度。
首次请求错误、限流、重组、区块缺口或证据冲突即停止。没有补块、切源或错误重试。

唯一来源为 [dRPC 公开 Ethereum 接口](https://drpc.org/docs/ethereum-api)，
使用[免费入口](https://drpc.org/docs/howitworks/ratelimiting)，无认证、无付费额度，
第二来源 0 次。已核对 Wave 21、22 的原账 534/650、742/950。
[Wave 23](RETH_LONG_FORWARD_FIXED_HITS_20261227.md) 的 818 次含最后一次 HTTP 408，
原锁和账本保留。Wave 24 另设独立窗口，共用累计请求上限 3,600 次，最多再用 2,782 次。
基础请求为链 ID 一次加每块六次，另留 621 次给重复头和收据。请求计数不能作为账单。

- 稳定性要求完整回放 360 块，成功重复轮询次数与块数之比低于上次的 180/105，
  至少 95% 的相邻父块在子块时间戳之前发出报价。账本核验的是本机预留时间。
  单源 RLP 哈希与 Bloom 相容性检查不能证明网络端接收时间、全链规范性或日志无遗漏。
- 维持 [Wave 23 的原 19 档及新增 13 档](../../src/oasis_agent/fastpath/reth_quote_ladder.py)，
  探针为 0.1 rETH。三池逐块重读状态、4 个位图字和每池最多 16 个 tick，
  不复用旧位图。用同批全部 ETH 买入 rETH 事件比较 19 档和 32 档。
  新增档至少贡献一笔精确配对才算命中改善，无买入时比例未知。
- 自然成交按目标池事件计，销毁按交易计，两项各自判定，不合并计数。
  要求成功收据、直接交付、同池、父块提前发布且预报 rETH wei 与实得完全一致。
  误差为 `abs(报价 ETH wei − 实付 ETH wei) × 10,000 / 实付 ETH wei`，
  用精确分数求中位数。每池至少一笔，逐池及合并中位数都要 ≤ 5 bps，
  适用观察不能有未配对项。反向交易只计活动量。邻档、事后数量、曲线、其他池和合成数据均不计入通过样本。


## 复现依据

16:00:02 UTC 写入本机 `design.txt`，16:00:14 开始采集。以下摘要保存在
`reports/research/reth-natural-wave24-20261227`。文件 SHA-256 与报告内的自哈希分列标明。
现场文件不进 Git。多次离线校验只读原文件，不提供外部时间戳。与启动清单相比，
只有两个离线读取文件 `replay_reth_forward.py` 与 `replay_reth_direct_quotes.py` 发生变化。

| 内容 | SHA-256 |
| --- | --- |
| 观察计划 `design.txt` 文件 | `a3b4cbc34be69e8e24ddeef326f29698fab1725e66e758c9747d7b73d4f7d5d9` |
| 启动源码与输入清单 `start.sha256` 文件 | `d99acb89feb1b1d732546f9e4082776664296771e572c90b431b2c84480ee92c` |
| 固定档计划自哈希 | `363aba651b3c5f72111c37b58a45a313bc9870649024f80b773b6f40c6a29740` |
| 现场 `forward/shadow_report.json` 文件 | `8338b3de9234701dd94807fb660d7a9dcbd89eddefc30bceb3f8ea223163e176` |
| 现场报告自哈希 | `3aea15cb12507515c434e6c0f43e9637ab8fa2037e5eb328c28a7f598d94a1e2` |
| 原始预算账本尾摘要 | `170601be14b15b6240653b399c867f0e1ff6d1165b49efaa43be1ec42525aa05` |
| 原始安全日志尾摘要 | `be46ad600e857f5248e097fbd663a0a4a3c69eaabfb83466d2951012778311b3` |
| `interrupted.json` 自哈希 | `8a8e1d7121bc61dbf42aa63c0f09d34249be43a820104a88d16c0601833c0168` |
| `retained-window.json` 自哈希 | `7f6443a45a4e7c448d46c4a9e4f5d0e1d9beb7ec489082e393dd20244bac8b78` |
| `stability.json` 自哈希 | `ebddd7aa88b0074af17700214c0b3933f69223abf46e3667b64355f1f37f76ea` |
| `receipt-consistency.json` 自哈希 | `a1aceda49a539189b17e4b16f2e187f68f0c0a29bf2a183a970c7fd3f029d5c1` |
| `funding-check.json` 自哈希 | `759007be8a1de3f80903ba03eac6a728d22f0d9523acf526e587c9b04aec573a` |
| `safety-replay.json` 自哈希 | `94795b23d0ff3681aca3de492443f7ebb2d82eb9e11d207e0a9e1954ae4c7e97` |
| `multitick-evm.json` 自哈希 | `86713369ead294c4d790832d89fc0a729dbdddbfbaecc15db34ab9bf7b365f79` |
| `diagnostics-full.json` 自哈希 | `2dcc6028a46081610a90ed1aeb91f3d40f928c667e164ccaab6401c8c2fdc80d` |
| `synthetic-threshold.json` 自哈希 | `412235e8324fc54241fa080813dece720f0b8a333ff7b237ffd5ab3d0e4aba61` |
| 最终源码清单 `end.sha256` 文件 | `5d2cbdb827480418693c1ffab300828f105a0c6739854eda4e136b2b1faef854` |

现场原始 `rpc/625-eth_getTransactionReceipt.response` 对应
`0xaef55f5c95000d0fe823865a93bd32118d38904d5cea16a4dd00d740869661e7`，
`rpc/728-eth_getTransactionReceipt.response` 对应
`0x2316f038cbc31befcb57681216b2fc54bb2b9fdaff984df338d98a28cdf52aec`。
`verify_routes.py` 单独从原始 116 字节日志解码两个带符号的池内变化量，交叉核对销毁和
自然成交读数。该脚本的事后诊断没有调用正式验收，正式回放仍然拒绝这次中断。

## 工程变更与验证

基线 `d59d3c36356f13d2d08654941e2a2917af78b183`。Codex 在有其他并行改动的工作区完成本次实现与核验，
未提交、未推送。用基线加 47 个相关文件的隔离副本检查，保留前序尚未提交的必要改动，
按最终清单核对源文件，使用原项目锁定环境。未对其他并行开发内容作验收。

- [采集入口](../../scripts/run_reth_burn_live_shadow.py) 和
  [时隙等待](../../scripts/reth_slot_poll.py) 绑定 `--slot-poll-offset-ms` 与重复间隔，
  限定自然成交采集。时钟停滞、倒退和异常未来头均可触发拒绝。
- [原始报价读取](../../scripts/replay_reth_direct_quotes.py) 核对抵押、汇率、状态和日志。
  正式回放可固定 `--expected-slot-poll-ms 3200 2000` 和 `--minimum-timely-bps 9500`，
  检查原始预留、跨窗口边界及安全报告。中断审计只接受核实过的有限故障类型。
- 新测试在 `tests/unit/test_reth_{slot_poll,slot_replay,slot_acceptance,conflict_audit,route_activity,size_opportunities,burn_funding,wsteth_receipts}.py`，
  并更新 [前向夹具](../../tests/unit/test_reth_forward_replay.py)。
  [冲突用例](../../tests/unit/test_reth_conflict_audit.py) 使用合成 Prague 块头，验证两侧 RLP、
  重复轮询、错误锁因、未来时隙、篡改回拒和正式回放拒绝。
- 本机模拟传输与现场原始请求和响应逐条一致，重现全部 336 份报价和 51 笔收据结果，
  最后一步复现冲突锁停，未联网。`verify_guard.py` 从初始配置以只读方式复算原安全日志
  337 条记录，锁因、账本头、块序和报告一致，重放前后文件哈希未变。
- Wave 22 正式回放退出 3，Wave 23 中断核验退出 0，两个输出均与此前保留的同口径文件逐字节一致。
  合成 5 bps 上下界对照覆盖三池各两档共 24 组，包括边界外 1 wei。
  12 组界内、12 组超限，两项判定均与精确分数相符。
- 失败现场保留在 `capture.log`、`replay.log`、`original-audit.log`、`refused-final.log`。
  开发时的失败也保留，`slot-red.log` 退出 2，初次缺少新模块。
  `slot-lint.log`、`retention-red.log`、`timely-red.log`、`diagnostic-red.log`、
  `future-red.log` 各退出 1，覆盖初始风格、预定时序、安全及状态冲突、缺失诊断和未来冲突头。
  修复后 `conflict-final.log` 通过 73 项相关回归及 18 个文件的 Ruff 和 mypy。
- 最终聚焦回归 `focus-end.log` 退出 0，528 项通过。`make security-check` 退出 0，
  PyPI 锁定依赖、Bandit 和仓库密钥检查无发现（`security-conflict.log`）。
  `make contract-security-check` 退出 0，Slither 115 个合约、94 个检测器、0 项发现。
  文档示例实际重放结果与中断报告字节一致，三个入口的帮助文本和本地链接检查通过。
- 最终 `make check` 退出 0（`check-conflict.log`）。8,947 项 Python 测试和
  138 个子测试通过，Foundry 205 + 22 项通过，前端 12 个本地模块链接检查通过。
  另有 10 条既有的多线程 `fork()` 弃用警告，来自 `capture_live_recovery.py:997`。
  `git diff --check` 和新增文件空白检查均通过。

## 下一步

保留原锁。在新的观察范围和请求预算明确后，先用独立来源核对该高度和父块，保留原始两份响应。
以后应预先确定如何单列尚未确定的链头与已确认的样本，出现分歧仍需停止。
现有窗口和上一轮的中断块不能拼接，不能回填已经知道的成交量。
未来固定档试验需要有成交前可见的数量依据，并使用未观察过的完整窗口验证三池。

## 本机复核

原始请求、响应、逐块预报、状态与账本均保存在本机忽略目录，以下命令不访问网络。
在尚无同名输出的路径上执行。

```sh
D=reports/research/reth-natural-wave24-20261227
.venv/bin/python -m scripts.audit_reth_interrupted_forward \
  --shadow "$D/forward/shadow_report.json" \
  --expected-blocks 360 --verify-mainnet-headers \
  --expected-direct-plan-sha256 363aba651b3c5f72111c37b58a45a313bc9870649024f80b773b6f40c6a29740 \
  --out "$D/rechecked.json"
```

命令退出 0 仅表示中断证据核验成功。全程只读取公开数据，未签名、广播、动用资本或修改生产状态。本文不提供收益、晋级或执行结论。
