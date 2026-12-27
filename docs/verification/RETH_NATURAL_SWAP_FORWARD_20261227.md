# Wave 22 补充核验 · rETH 跨 tick 深度与三池自然成交

2026-12-27。**目标池自然成交 0 笔，直接 burn 成交 0 笔。两项 5 bps 验收均为
`insufficient_evidence`，三池实际误差中位数及固定档命中率均未知。**
主网同一组状态下，跨 tick 报价把可报价档次从 3,168 提高到 4,320，增加 36.4%。
报价数学、历史数量覆盖和真实成交验收分别报告。

## 单源主网前向结果

本机 14:37:41–14:56:40 UTC，连续区块 26,722,305–26,722,400。
采集退出 0，用量 742/950，零错误、零重试。链 ID 1 次，轮询区块头 260 次，
按哈希读取池状态、位图和 tick 各 96 次，burn 及管理器日志各 96 次，成功收据 1 次。
95 对相邻父子块全部在子块时间戳前报价，提前量 1,794–8,979 毫秒，中位 6,044 毫秒。

- 96/96 块均扫描两个管理器，从 2,526 条日志中解出 Ekubo 161 个、v4 2,048 个 Swap，
  合计 2,209 个事件，涉及 1,589 笔交易、361 个池。三个预定池两个方向均为 0。
  没有新增目标交易收据，也没有可复用的 burn 收据交集。统计范围仅限这两个管理器。
- 26,722,394 块有 1 笔 burn，数量 5,769,198,002,416,593 rETH wei。
  同步获得收据 1/1，未解出兑换，归入 `inventory_only`。
  原验收保留 `not_exact_direct_swap`，以全部 burn 交易为分母的配对数为 0/1。
  本轮两类验收均缺 3 池样本，回放退出 3。
- 每块每池检查 19 个固定数量，共 5,472 次。表中单 tick 是以同一块同一池原始状态
  重新计算的对照值。最高档仅指该计划下可报出的最大固定档。最后一个区块没有已观察子块，
  不计入及时报价。96 块均刷新位图，无缓存命中。

| 目标池 | 单 tick 每块档数 | 跨 tick 每块档数 | 最高固定档变化（rETH） | 新增档次 | 实际跨初始化 tick 的报价次数 | 及时可报档次 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Ekubo `0x964a1828…` | 12 | 17 | 0.5 → 20 | 480 | 480 | 1,615 |
| v4 `0xc1acf514…` | 15 | 15 | 5 → 5 | 0 | 0 | 1,425 |
| v4 `0xe8cd99d0…` | 6 | 13 | 0.005 → 1 | 672 | 384 | 1,235 |

E8 新增的 672 档次中，有 288 次只需越过没有初始化的价格刻度。
三池单次跨越已初始化 tick 的最高数分别为 3、0、2。其余 1,152 档次超出已证深度，
未进行外推。没有原本能报、跨 tick 后失去的档位。

### 数学复核和数量覆盖

1. `verify_multitick_evm.py` 在临时 Forge 项目使用锁定的 v4-core 1.0.2 和
   [跨 tick 夹具](../../tests/fixtures/RethDirectMultiTickQuote.t.sol)。
   根据观察到的活跃流动性及向下 tick 净变化重建等效头寸。C1、E8 各有一种不同状态，
   两池共 2,688 个已报档次，去重后实际检查 28 个向量，含 4 个不同的跨 tick 向量。
   PoolManager 与报价的 ETH 输入最大差 0 wei，E8 的 0.1 rETH 报价增加 1 wei 后被拒绝。
   此项检验给定状态下的报价算法，不证明原始链上头寸或成交。
2. `verify_depth.py` 使用 125 位十进制精度，按 tick 幂、分段倒数价差和费用向上取整独立复算
   Ekubo 模型。1,632 个已报档次（含 480 次跨初始化 tick，合计 34 个不同输入）
   的 ETH 输入、最终价格和跨 tick 数一致，最大差 0 wei。没有运行 Ekubo Core 合约差分。
3. `historical_census.py` 使用 12 月 23 日两天面板及 Wave 8 旧报告。652 个 burn 中仅 40 个
   区块有 90 笔收据摘要，原 RPC 文件缺失，不能核验完整成交。在旧报告标为单池精确成交的
   22 笔中，Ekubo 20、C1 和 E8 各 1。22 个数量均不同，标准 19 档命中 0，后半窗 10 笔
   无一重复前半窗的 12 个数量。保留 19 档后即使事后挑满共用的 13 个剩余档位，最多覆盖
   13/22。这只是样本内上限。
4. 将这 22 个数量逐块放入三池的报价范围，每池 2,112 次，未使用历史成交价格。
   单 tick 能计算的次数分别为 2,016、2,112、0。三条冻结曲线均能计算 2,112/2,112。
   这些是数量可覆盖性测试，未为两项 5 bps 验收增加任何样本。

### 证据校验

`verify_headers.py` 用仓库的 [Prague 区块头校验](../../src/oasis_agent/evidence/state_trie.py)
重算全部 260 次响应里的区块头哈希。96 个不同区块头的日志 Bloom 与已取日志相容，
其中 46 块可排除 C1 的 Swap、60 块可排除 E8 的 Swap、19 块可排除 Core 发出任何日志。
Core 匿名 Swap 的池 ID 在 data 中，Bloom 无法单独排除目标池。Bloom 命中可能来自碰撞，
没有重建收据树，也没有第二个独立提供方作证。

| 本地证据 | 摘要或区块哈希 |
| --- | --- |
| 首块父哈希 | `0x17f2203f8ab17bdf5e1e1bc21af40e8d564e5575f773205ffa9c8c6165832edb` |
| 末块哈希 | `0xde3ea2b07b21be4764c72ff69d74e5eeb04638804356a3380b287008cc383ea8` |
| 原账本末项 | `23df227d47283291d28e5a4c68205298b401e59a061519b8caab84ec18c5b38a` |
| 采集报告 | `fda3c4f15385fa9a4d72c209e19679d479d98207a12e466758cdc815c9c738a6` |
| 回放 `verified.json` | `b97f88d153d889a004fe1757a577c2484ae8e488f7012124f0ba0f82505ac398` |
| `multitick-evm.json` | `434c1bce7bc7fd21271e2669872c2845476c206f2f74d3541ee2caf1fdb51034` |
| `diagnostics-full.json` | `5245d53a4202c9f3fceb3a04f44b27dae71463e91dbbbc40741e6db8c63ffe61` |
| `rlp-bloom.json` | `15a572bb6b1c4931dcf0b4d8a53f9ea601bcc7603c06d5cf51f97fa17903fb28` |

## 成交识别和验收

[实时入口](../../scripts/run_reth_burn_live_shadow.py) 增加 `--capture-natural-swaps`，
需同步启用 `--capture-burn-receipts --capture-direct-quotes --pricing-mode block`、
`--direct-quote-mode multitick` 和预先固定的报价梯队。每个区块在 burn 查询与收据之后，
额外按区块哈希读取一次 Ekubo Core 和 Uniswap v4 PoolManager 的全部日志。
不限定 topic，以免漏掉 Core 的匿名事件。
[解码器](../../scripts/reth_natural_receipts.py) 保留全部目标池方向，按区块内首条日志顺序、
交易哈希去重，每笔目标交易有且只有一份收据。已取的 burn 收据直接复用。
对照区块头的交易顺序、两次日志查询、管理器事件和整份收据中的连续日志位置。
不同交易的收据不得重叠，相邻交易之间不能缺日志。预算不足或已知收据与查询相互漏报时停止。

[离线回放](../../scripts/replay_reth_forward.py) 校验原始 RPC 字节、请求顺序、预留账本、
逐块报价与外部计划摘要，按同一计划和来源合并不重叠的窗口。只有父哈希、序号、时序都连续的
窗口边界才可复用前一窗口末块的报价。禁止把漏扫窗口混入自然成交样本。
[自然成交检查](../../scripts/reth_natural_gate.py) 还核对每个池最后一次 Swap 的价格、tick
与区块末状态。没有该池 Swap 时，与已观察的相邻父块比较。此检查无法发现价格回到原点的漏报往返。

| 检查对象 | 计数及判定 |
| --- | --- |
| `direct_quote_validation` | 沿用 [Wave 21](RETH_SYNCHRONOUS_FORWARD_20261226.md) 按 burn 交易验收。普通兑换不能填补 burn 分母。 |
| `natural_quote_validation` | 按目标池 Swap 事件统计，展示交易数、销毁交集、方向和同池在先交易数。只考核 ETH 买 rETH，一笔直接兑换须有成功收据、合法池状态、唯一可核对的等量 rETH 交付。反向流量仅统计，方向异常或买入未配对均阻断通过。 |
| `combined_diagnostic` | 额外统计在预先冻结的分段曲线范围内、按成交数量求值的样本。固定档门槛不接受曲线或事后改量。 |

申报固定档必须来自相邻父块，在子块时间戳前生成，池 ID 和 rETH 输出 wei 均完全一致。
误差用 `abs(报价 ETH 输入 wei − 实际 ETH 输入 wei) × 10000 / 实际 ETH 输入 wei`
的精确分数计算。三池分别有样本，三池各自及汇总中位数均不超过 5 bps，
且没有未核对的应考观察，才通过对应检查。空分母的命中率和误差为未知。
单笔合格兑换若同时有销毁，会出现在两项检查中，两者不能相加。
第三方收款不属于 Swap 调用方、交易发起方或交易目标时，普通兑换标为
`unverified_recipient`，因此可能排除合法路由。价格误差未计 gas 或库存等交易成本。

### 跨 tick 深度的失效条件

[回放解码](../../scripts/replay_reth_direct_quotes.py) 从实际请求重建是否重新发现初始化 tick。
在 v4 位图缓存命中时，旧坐标仍然有效也可能漏掉新开的区间。只有同一状态单 tick
可独立报出且输入成本完全相同的档位可采信。其余缓存报价标记为 `bitmap_not_revalidated`，
在两类验收和可用深度统计中均不计为有效报价。Ekubo 使用连续槽位读取。
[合成反例](../../tests/unit/test_reth_natural_gate.py) 在 E8 当前价下方增加区间后，
0.02 rETH 旧报价为 23,350,696,197,533,405 wei，显示跨越 0 个 tick，
刷新后为 23,320,306,360,339,010 wei，按后者计算相差约 13.03 bps。
每块刷新需要更多请求，且不能代替独立来源核验。

## 采集边界与复现

- 基线 `d59d3c36356f13d2d08654941e2a2917af78b183` 已包含
  [Wave 22 跨 tick 引擎](WAVE22_MULTITICK_DIRECT_WSTETH_HOP_RUST_PERF_AND_ALEPH_SYNC_20261226.md)
  和 [Wave 23 实时接线](WAVE23_MULTITICK_LIVE_WSTETH_QUOTER_AND_271K_GAS_EXECUTOR_20261226.md)。
  本记录补充 Wave 22 的三池验证，不合并此前 Aleph 和本机窗口。
- 2026-12-27 14:35:09 UTC 在本机固定 `design.txt`，SHA-256 为
  `613c5e4a6b15700f5b9fef6d91d8c3bc21ce70080ef176e8866fd9d68ad4c512`。
  一次以太坊主网只读窗口，链 ID 1，首个观测头起连续 96 块。
  仅 [dRPC 公共入口](https://drpc.org/docs/ethereum-api) `https://eth.drpc.org`，
  本窗口先前用量为 0，单源和合计上限均 950 次，其余源为 0，最短间隔 350 毫秒，
  轮询 3 秒。原账本 `forward/original.sqlite3` 逐次在 I/O 前预留，首次错误、429、
  缺块、预算不足或 STOP 即停。免费请求，最坏费用 USD 0，记录不代表账单。
- 外部固定计划采用标准 19 档，探测量 0.1 rETH，每池至多 16 个 tick，
  位图每块重读，每场所 4 个字，Ekubo 16 个槽位。历史面板仅用于校准。
  单一提供方和本机时钟不独立证明规范链、交易前状态、事件完整性或收益。
  未操作钱包、密钥、签名、广播、付费 RPC、生产部署或资金权限。
- 原始资料在忽略目录 `reports/research/reth-natural-wave22-20261227/`。
  `capture.log` 记录启动时采集器和解码器的哈希。启动后增加的跨收据区间复核和池末价复核
  在最终离线回放中执行。完整窗口可用下列命令重新计算，输出必须是新路径。

```sh
D=reports/research/reth-natural-wave22-20261227
.venv/bin/python -m scripts.replay_reth_forward \
  --shadow "$D/forward/shadow_report.json" --require-natural-swaps \
  --expected-direct-plan-sha256 62ddb8dcaf0f4781740bfa83396dfccce052341aa8dd5e2f73e9e2c622c9844b \
  --out "$D/rechecked.json"
```

退出 2 表示证据或输出路径无效，退出 3 表示报告已生成但有验收未通过。
只有所有已启用的验收均通过才返回 0。任何结果均不授权执行、发布或策略晋升。

## 工程交接

- 本次变更包含采集入口、[共享事件解码器](../../scripts/reth_swap_logs.py)、
  [历史重建入口](../../scripts/reconstruct_reth_burn_executable_quotes.py) 的兼容导出、
  两个回放模块、自然成交收据和验收模块及五个单测文件。合成测试覆盖独立兑换、
  burn 复用、同池多笔、收据重叠、迟到、跨窗口、篡改、曲线与固定档隔离、
  单池超限及无样本。合成三池通过仅用于回归。
- `verify_producer.py` 在临时目录用模拟传输向最终采集器输入原响应，逐字节重现 742 组
  请求和响应、96 份报价及两组验收结果，未发生新网络调用。雷达原有 burn 入口仍返回
  `insufficient_evidence` 和未知中位数。自然成交详表在独立回放报告中。
- Wave 21 的原始窗口在当前代码与 `d59d3c3` 下回放逐字节一致。首次与 12 月 26 日
  当时的存档比较发现摘要不同，原因是 Wave 23 增加了两项嵌套的禁止执行和发布标志。
  其余字段完全相同，见 `legacy.log` 及 `legacy-confirm.log`。
- 初始检查发现函数内延迟导入不符合仓库规范。保留并行工作中提取的共享解码器，
  补齐旧接口显式导出。原先的失败记录见 `check.log`、`final-check.log`、
  `imports-and-replay.log`。包含并行开发的影子风控和雷达变更的工作区另做聚焦回归。
  完整检查在基线加本任务相关改动的隔离源码副本中运行，使用同一锁定环境和本地合约依赖。
  检查范围见 `reviewed.sha256`，隔离源码差异 `reviewed-code.diff` 可在上述基线通过
  `git apply --check --whitespace=error`。工作区与隔离版回放逐字节一致。
- 工作区 443 项聚焦测试通过（`workspace-final.log`），相关 12 文件 Ruff 检查、格式和
  mypy 均退出 0（`workspace-types.log`）。隔离版导入与解码回归 166 项通过
  （`reviewed-focused.log`）。`make security-check` 退出 0，锁定依赖无已知漏洞，
  Bandit 与密钥扫描无发现（`validated-security.log`）。补齐显式导出后再次单独运行
  Bandit 和密钥扫描，退出 0（`export-check.log`）。
  `make contract-security-check` 退出 0，Slither 扫描 115 个合约、94 个检测器，零发现。
- 最终隔离运行 `make check` 退出 0（`validated-check.log`）。Foundry 205 + 22 项通过，
  Python 8,622 项及 138 项子测试通过，另有 10 条恢复测试中多线程进程调用
  `fork()` 的弃用警告。前端 12 个本地模块链接通过。工作区与隔离版共享两个并行编辑的
  采集及测试文件，已比对收据和自然成交函数，其余 10 个任务源码文件逐字节相同
  （`scope-final.log`）。未提交或推送源码。
- 文档相对链接、两个 CLI 的参数、回放示例和输出逐字节比对通过
  （`docs-interface.log`）。原始命令与复核脚本仅保存在本地证据目录，未将 RPC 原件加入 Git。

## 下一步

已有数据支持继续采用逐块刷新和双向扫描。下个独立观察窗口应事前固定更长的时段、
原账本及累计预算，按完整窗口复核，保留没有成交的块和所有未配对买入。没有依据
通过追填离散档位解决历史上大量不重复的数量。冻结曲线继续独立统计。
本轮没有续跑、启动定时任务、变更 5 bps 口径或申请交易权限。
