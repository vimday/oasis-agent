# Wave 23 补充核验 · rETH 长窗口、三池成交与固定档命中

2026-12-27 UTC。**360 块观察中断，5 bps 未通过验收。** 第 818 次请求在轮询
新区块时收到 HTTP 408。按预设规则停止，没有重试、切换来源或重置预算。
销毁与自然成交两项检查均未计算实际误差。下列数据只用于定位中断与覆盖缺口。

## 现场记录

| 项目 | 观测结果 |
| --- | --- |
| 时间与区块 | 15:12:37–15:33:34，26,722,480–26,722,584 连续 105 块，完成 29.17%，缺 255 块 |
| 请求与账本 | 818/3,600 次。链 ID 1 次，轮询 286 次含末次失败，状态及深度调用 315 次，日志 210 次，成功收据 6 次 |
| 停止状态 | 采集退出 1，`poll_head / fault:HttpStatus / HTTP 408`。安全报告 `locked / observation_failure`，保留原锁及两份原始 SQLite 文件 |
| 完整块覆盖 | 105/105 块有两类日志查询。104 对相邻父子块全部提前报价，提前量 1,637–9,520 毫秒，中位数 6,337.5 毫秒 |
| 管理器活动 | 2,430 条管理器日志中有 2,027 个 Swap，Ekubo 80，v4 1,947。104 块有兑换，涉及 1,694 笔交易、280 个不同的管理器与池 ID 组合 |
| 目标三池 | Ekubo `0x964a1828`、v4 `0xc1acf514`、v4 `0xe8cd99d0` 各 0 笔，两个方向均未观测到。覆盖 0/3 池，目标交易收据覆盖率、固定档命中率和真实报价误差均未知 |
| 销毁配对 | 同步收据 6/6。5 笔 `inventory_only`，1 笔 `other_venue`，没有目标池直接配对。销毁数量不代替 Swap 输出量 |

已完成的 105 块比上次短窗多 9 块。增加档位改善了可报价范围，仍缺能检验这些档位的自然成交。
本次没有证据表明请求失败由限速、客户端或特定上游故障造成。

### 同一组已观察状态下的报价可用性

下表按“区块 × 池 × 固定输出数量”计数。单 tick 列与跨 tick 列使用相同的 32 档，
后者再拆为 19 个原档与 13 个新增档。及时列只计有相邻子块的 104 个父块。

| 目标池 | 单 tick 可报 | 跨 tick 可报 | 其中原档 | 其中新增档 | 跨越已初始化 tick | 及时可报 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Ekubo `964a1828` | 2,520 | 3,150 | 1,785 | 1,365 | 630 | 3,120 |
| v4 `c1acf514` | 2,940 | 2,940 | 1,575 | 1,365 | 0 | 2,912 |
| v4 `e8cd99d0` | 630 | 2,730 | 1,365 | 1,365 | 735 | 2,704 |
| 合计 | 6,090 | 8,820 | 4,725 | 4,095 | 1,365 | 8,736 |

共尝试 10,080 档次，跨 tick 模型可报 87.5%，新增档 4,095/4,095 可报。
相同数量在不同块可能对应同一状态，不能把这些计数当作独立成交。
两个 v4 池的 5,670 次报价去重后为 54 个向量，包含 7 个跨 tick 向量。
在临时 Forge 环境用锁定的 v4-core 1.0.2 和[合约夹具](../../tests/fixtures/RethDirectMultiTickQuote.t.sol)
重建等效流动性，成本最大差 0 wei，E8 的 0.06 rETH 报价偏移 1 wei 后被拒绝。
Ekubo 的 3,150 次报价对应 30 个不同输入，用 125 位十进制模型复算，
成本最大差 0 wei，最终价格与跨 tick 数一致，未做 Ekubo Core 合约差分。
两种对照都不能代替真实成交。

另以同一 32 档计划单独检验判定逻辑。三池分别固定 0.1 和 0.03 rETH 的合成报价，
将模拟实付金额置于 5 bps 上、下边界内最接近的整数 wei，再各向外移动 1 wei。
共 24 组，12 组在界内，12 组超限。两套判定函数均与独立分数计算一致。
每次另外两池误差均为 0，合并中位数仍为 0，超限单池仍然阻断通过。
该测试只检验误差运算与逐池否决，不涉及现场收据。

### 中断核验和恢复边界

[中断审计](../../scripts/audit_reth_interrupted_forward.py) 与正式回放共用字节、报价、区块、
收据和原预算校验。只接收在完整区块后轮询下一头时留下的可核验 HTTP 错误，要求
失败请求也有原始字节与预留、末次请求与故障相符、安全报告锁定且对应末块。
重复轮询要与末块一致。中断审计不会发出验收字段，也不会从部分证据生成可续跑会话。

- 285 次成功轮询均重新计算区块头哈希，2,472 条日志记录（含重复）均与块头 Bloom 相容。
  其中 47 块可排除 C1 Swap，63 块可排除 E8 Swap，32 块可排除 Ekubo Core 发出日志。
- 本机模拟传输按原顺序逐字节核对 818 次请求与响应，复现全部 105 份报价、
  6 笔销毁收据统计及终态 HTTP 408。模拟传输未发送网络请求。
- 正式回放在中断审计功能加入前后均退出 2，未生成 `verified.json`。
  [上轮完整数据](RETH_NATURAL_SWAP_FORWARD_20261227.md) 回放仍退出 3，
  两项原验收字段和数值保持一致。两次启用附加核验的上轮报告逐字节相同。
- 保留失败现场。后续若有新授权的独立观察，应先查明来源稳定性和剩余累计额度，
  预先锁定观察计划、允许的中断处理与窗口长度。不得拼接本轮 105 块补足门槛。
  目前没有签名、广播、资本操作或执行授权，也没有净收益结论。

## 预先固定的观察设计

本轮延续 [Wave 22 的三池和两项独立检查](RETH_NATURAL_SWAP_FORWARD_20261227.md)。
UTC 15:12:23 记录 `design.txt`，15:12:37 开始，从首个区块起连续观察 360 块。
选择的是按块限定的约 72 分钟窗口。不得按成交时点重新选段，不合并上轮 96 块。
中断、漏块、重组、报错、429、预算耗尽或安全停止均终止当次观察，不得用部分窗口验收。

- Ethereum chain ID 1，单一 [dRPC 公开端点](https://drpc.org/docs/ethereum-api)，
  [服务端限速说明](https://drpc.org/docs/howitworks/ratelimiting)。
  无认证，间隔至少 350 毫秒，启动命令轮询间隔 3 秒。仅使用免费公开读取，
  本轮从 0 起，单源 3,600 次、其余来源 0 次、合计 3,600 次，付费上限 USD 0。
  每次请求先在本轮原账本预留。此前独立观察的原账本分别为 534/650 和 742/950。
  首次链 ID 加 360 × 6 次最低读取合计 2,161 次，其余 1,439 次供重复轮询和收据使用。
- 每块读取状态、位图和 tick，三池统一探针 0.1 rETH。每池最多 16 个 tick，
  v4 每池 4 个位图字，Ekubo 向下连续读取 16 个槽位。逐块更新，无缓存跨块复用。
  按区块哈希查询销毁和两家管理器日志，目标交易逐笔同步取收据，已有销毁收据可复用。
- [固定计划](../../tests/fixtures/reth_natural32_plan.json) 的 `natural32` 选项与启动命令
  逐项传入的数量一致。保留 19 个标准档，增加
  `[6, 7, 8, 9, 12, 14, 16, 18, 30, 40, 60, 80, 750] × 10^15` rETH wei。
  单独使用 `--direct-quote-sizes-wei natural32` 时，应把探针设成其中一档，
  本轮为 `--probe-size-reth-wei 100000000000000000`。档位上限仍为 32。
- 历史校准只读取 Wave 8 旧汇总中的 22 笔单池等量成交数量，分布在 5 个原档间隙，
  各有 9、7、2、3、1 笔，分别补 4、4、2、2、1 个整档。22 个数量均不同。
  最近档相对数量差中位数由 23.97% 降至 5.62%，19 笔的距离缩小，
  新旧集合的精确数量命中均为 0/22。旧 v4 两行的已知池标记为假，完整池 ID 可核对，
  原始 RPC 字节缺失。该校准没有贡献任何验收样本。
- [命中率](../../scripts/reth_hit_coverage.py) 以同一窗口全部已识别的 ETH 买入 rETH
  事件为分母。先看数量是否命中，再检查父块是否及时给出有效报价，最后核对成功收据、
  池和等量交付。标准档与新增档在同一组已发报价中分开统计，属于描述性对照。
  反向交易只计流量，未知方向阻断验收。没有买入时分母为零，命中率为空。

## 验收规则与实现

1. 销毁按交易验收，自然成交按三池 Swap 事件验收。只有相邻父块在子块时间戳之前
   已发出的同池、同一 rETH 输出 wei 固定报价才可计入。
   用整数输入成本计算精确分数 `abs(报价 ETH wei − 实付 ETH wei) × 10000 / 实付 ETH wei`。
   各池至少一笔，逐池及合并中位数均 ≤5 bps，且没有未解决的应考样本，才通过对应检查。
   同笔销毁与兑换可分别出现在两项检查中，不能相加。曲线配对、最近档、路由单腿、
   合成成交和历史成交均不得补入。
2. [前向回放](../../scripts/replay_reth_forward.py) 可核对预定连续块数，拒绝截短或有缺口的
   长窗口。续采重复轮询末块时，校验哈希、父哈希、时间、基础费和有序交易清单。
   完整保留重复请求，窗口交界处只计算一次父子报价机会。跨空缺不得配对。
3. [区块头核验](../../scripts/reth_forward_headers.py) 对每次轮询重建 Prague RLP 哈希，
   用块内日志 Bloom 核查已观察日志的发出地址和索引主题。Bloom 可以排除候选，
   命中存在碰撞，且 Ekubo 匿名事件的池 ID 不在索引里。未重建收据树，
   缺少独立提供方和独立时间见证，无法据此断言单源没有漏报。
4. [管理器日志核对](../../scripts/reth_natural_receipts.py) 检查已取销毁收据中的全部管理器日志，
   包括非目标池交易，防止同一日志槽位冲突而虚增覆盖。
   [逐笔价格校验](../../scripts/reth_natural_gate.py) 从可用父状态按日志顺序检查方向和收盘价，
   v4 正输出要求价格严格沿方向移动，Ekubo 解压后允许因舍入而相等。
   另列收据可核对的多跳单腿，不能替代直接成交。
5. [v4 精确跨界](../../src/oasis_agent/fastpath/reth_direct_quotes.py) 对齐池间距且
   `sqrtPriceX96 == sqrt(tick + 1)` 时识别向左跨界。允许该位置的成交恰好耗尽活跃流动性。
   [跨 tick 曲线](../../src/oasis_agent/fastpath/reth_direct_multitick.py) 也按该边界检查下一笔的
   初始价格，避免重复越过已经应用的 tick。旧报价必须可逐字节重建，不追认漏报。

## 离线复核

原始数据与日志留在本机 `reports/research/reth-natural-wave23-20261227/`，未加入 Git。
在仓库根目录运行下列命令，只读取已留存的原始 RPC、报价和预算账本。
示例首次运行生成 `rechecked.json`，再次复核时更换未占用的输出文件名。
审计命令退出 0 仅说明中断证据可核对。

```sh
D=reports/research/reth-natural-wave23-20261227
.venv/bin/python -m scripts.audit_reth_interrupted_forward \
  --shadow "$D/forward/shadow_report.json" \
  --verify-mainnet-headers --expected-blocks 360 \
  --expected-direct-plan-sha256 363aba651b3c5f72111c37b58a45a313bc9870649024f80b773b6f40c6a29740 \
  --out "$D/rechecked.json"
```

下列是同一输入的正式验收负例，预期退出 2，且不写出验收结果。

```sh
D=reports/research/reth-natural-wave23-20261227
.venv/bin/python -m scripts.replay_reth_forward \
  --shadow "$D/forward/shadow_report.json" \
  --require-natural-swaps --verify-mainnet-headers --expected-contiguous-blocks 360 \
  --expected-direct-plan-sha256 363aba651b3c5f72111c37b58a45a313bc9870649024f80b773b6f40c6a29740 \
  --out "$D/refused.json"
```

## 证据定位

表中各报告取文件内的摘要字段，另列原始采集文件字节哈希。
`start.sha256` 在采集前记录代码版本。工作区同期包含其他开发中的安全日志和监控改动，
采集使用启动时加载的代码。验收与独立模拟只读原数据。

| 对象 | 哈希 |
| --- | --- |
| 预先记录 `design.txt` | `23f2c9e764a27a31612fb478d91d6f58e9102cbec3ecf11cd62aaf07d97f790d` |
| 启动代码清单 `start.sha256` | `7350f2011f389930e1fda8aff4fbf242134fba1289b4623b2f2a386cbfdfa5e2` |
| 预先固定的报价计划 | `363aba651b3c5f72111c37b58a45a313bc9870649024f80b773b6f40c6a29740` |
| 首块父哈希 | `0xab1b7c9051d3691fbad18dcabe96439295775056fd48ac0068f132cd5021649f` |
| 末块哈希 | `0xacf9de41ef1f6990f89d4936a35110a949a6efdd4093462d96034a5b4c8f1bcf` |
| 原请求账本末项 | `4b73505d082b701276a9354eafe3a282aa71da6bf883aa4b0f04147f25b821fa` |
| 第 818 次请求 | `6f996e7ec6379c64c90f8592dc334f173ba7bc9622036dc4cbef19cb7c1cb1c8` |
| 第 818 次响应 | `c6d2b3899e9b336ee8bbede6df4045cd80a4ef08aa0f815f888dba014213492b` |
| 采集报告原始字节 | `354df82ec7e5918cc6c73fbf7c3a89a9dd9ff3e46f55c912a826cead63eb0b1e` |
| 采集报告 | `4d23ed9f9c46e799bf53073ebd8df171119c9cf6cf83dd4c3e7b5164ea5186ce` |
| 锁定状态 `safety-report.json` | `031a5c256a8a57b86301324bb5b7510937193e1b4e23209661ecd4d1bb14df1a` |
| 中断审计 `interrupted.json` | `190b66bcc509795f4da9e1bd75693dec7e96dc633c1b1eca308f26710d2e450c` |
| 逐档复核 `retained-window.json` | `46d7304b9285a42cd14823f15fe54ddfc14fd56eb5ed2bbf2268d8f7c5ebe87f` |
| v4 差分 `multitick-evm.json` | `1cdce1350e38d43d59356ee076ee7749ad2b5c3e58bfbb756ef344d4c170b5bb` |
| Ekubo 及数量对照 `diagnostics-full.json` | `fd3368ae27fed027f6fc082481f224a6e728836537d4d3abcecd380ae0971bb3` |
| 历史校准 `sizes.json` | `4e07c2b7845e17feb392e2fe2a9bed38cc6d521b1537f4ebe27c989baad94651` |
| 合成边界 `threshold-controls.json` | `412235e8324fc54241fa080813dece720f0b8a333ff7b237ffd5ab3d0e4aba61` |

## 代码范围和验证记录

基线 `d59d3c36356f13d2d08654941e2a2917af78b183`，本轮工作区未提交。
由 Codex 在本机复核，未进行独立发布评审。最终源码清单 `final.sha256` 的 SHA-256 为
`65fea73febf058c1d9bc5c5fa5f04e8fd03d63f64cd336c882e6ad7d6c1e853f`。
在基线归档上覆盖清单中的 34 个相关源文件、测试和夹具，隔离其他并行改动，
使用同一锁定 Python 环境、合约依赖和离线锁定 Rust 构建执行仓库检查。
本轮在 [Wave 22](RETH_NATURAL_SWAP_FORWARD_20261227.md) 的未提交改动上继续开发。

- 采集与数学涉及 `scripts/run_reth_burn_live_shadow.py` 和
  `src/oasis_agent/fastpath/` 下的 `reth_quote_ladder.py`、`reth_direct_quotes.py`、
  `reth_direct_multitick.py`。工作区另有并行监控和安全日志改动。
- 回放与审计涉及 `scripts/` 下的 `replay_reth_direct_quotes.py`、`replay_reth_forward.py`、
  `reth_natural_receipts.py`、`reth_natural_gate.py`、`reth_hit_coverage.py`、
  `reth_forward_headers.py` 和 `audit_reth_interrupted_forward.py`。
- 相关测试位于 `tests/unit/test_reth_*.py`，包括
  [32 档和跨窗计数](../../tests/unit/test_reth_long_forward.py)、
  [续采核验](../../tests/unit/test_reth_forward_rollover.py)、
  [中断负例](../../tests/unit/test_reth_interrupted_audit.py)、
  [命中统计](../../tests/unit/test_reth_hit_coverage.py)、
  [头部校验](../../tests/unit/test_reth_forward_headers.py) 与三池收据、方向和跨 tick 回归。
  合成三池在新增 0.03 rETH 档精确配对时可通过自然成交检查，输出量多 1 wei 则仅有
  2 池精确配对，整体证据不足。该测试不计入现场记录。

### 检查日志

全部日志在上述本地目录，包含失败记录。采集 `capture.log` 退出 1，
正式回放 `replay.log` 与 `replay-after-audit.log` 退出 2。
中断审计、模拟传输、数学复算、合约差分和历史校准均退出 0；
上轮完整窗口重复回放 `w22-final.log` 与 `w22-rechecked.log` 均退出 3。

- 初始长窗口和管理器投影回归 `red.log`、`projection-red.log` 退出 1。
  `focus-1.log` 退出 1，同期监控接口变动导致 48 项失败和 8 项错误；
  `focus-2.log` 重跑 132 项通过。`focus-3.log` 退出 1，48 项因合成训练窗晚于
  观察窗而拒绝。仅调整合成训练时间和高度，`focus-4.log` 302 项通过。
  `mini-1.log` 退出 1，更新两项与成交后单 tick 深度相关的断言，`focus-5.log` 304 项通过。
- 首次类型检查 `lint-1.log` 退出 2，改用仓库的显式包根后通过。
  中断脚本 `lint-4.log` 和 `lint-5.log` 各退出 1，修正导入与格式后，
  `lint-6.log` 的 Ruff、格式和 13 个源码文件类型检查均退出 0。
  本地辅助核对脚本 `window-1.log` 退出 1，因采集配置未保存轮询间隔，
  改从启动命令核对该项，后续完整审计读取原始记录，不改写输入。
- `focus-6.log` 888 项通过，首次 `make check` 在加入独立中断审计前通过
  8,774 项 Python 测试。`refresh-final.log` 最终聚焦回归 183 项通过。
- `full-final.log` 中 `make contract-security-check` 和 `make check` 均退出 0。
  Slither 检查 115 份合约，94 个检测器无发现。合约测试 205 + 22 项通过，
  Python 8,787 项和 138 个子测试通过，前端 12 个模块链接成功。
  恢复测试报告 10 条来自 `scripts/capture_live_recovery.py` 的多线程 `fork()` 弃用警告。
- `security-post-audit.log` 的 `make security-check` 退出 0。锁定依赖审计未发现已知漏洞，
  Bandit 无发现，密钥检查通过。`docs-1.log`、`docs-final.log` 的本地链接、CLI 参数、
  审计与拒绝示例和摘要检查均退出 0。中断审计两次输出逐字节相同。
  `git diff --check`、新增路径空白检查与最终源码清单比对均通过。
