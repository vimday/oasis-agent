# Wave 21 · rETH 前向报价、同步收据与三池误差验收

2026-12-26。**本机 96 个连续主网区块，21 笔 burn 交易全部取得收据，目标池直接成交 0 笔。
三池 5 bps 验收为 `insufficient_evidence`，中位数未知。** 事件与收据的配对率为 21/21。
报价与合格成交的覆盖率分母为空。以所有 burn 交易为分母，配对为 0/21。

## 本机前向结果

以太坊主网，链 ID 1。05:46:18–06:05:39 UTC，区块 26,712,528–26,712,623。
正常到达预设 96 块上限，退出 0。原账本使用 534/650 次，链 ID 1 次，轮询区块头 320 次，
按哈希读取池状态 96 次，按哈希读取日志 96 次，收据 21 次。0 次失败、0 次重试。
95 对相邻父子块的报价均早于子块时间戳，提前量最小 3,560 毫秒，中位 7,385 毫秒。
读取收据与对应日志的账本预留时间差为 355–925 毫秒，中位 360 毫秒。该差值不等同于网络往返时间。

- 收据中 12 笔归为 `inventory_only`，未解出兑换；另 9 笔为 `multi_venue`，
  均有 Ekubo `0xb89fdd4f…` 与 v4 `0xf24af07c…` 事件。两者都不在三个目标池内。
  21 笔均保留在 `not_exact_direct_swap`。
- 对 9 笔多场所收据逐一检查中间转账。Ekubo Core 向 PoolManager 转出的资产地址与
  [Lido 公布的以太坊主网 wstETH 地址](https://docs.lido.fi/deployed-contracts/) 相同。
  每笔金额都与 Ekubo 输出及 v4 输入的绝对值一致，随后 PoolManager 转出的 rETH、
  销毁转账和 burn 事件数量也逐笔一致。这里的 v4 输入单位是 wstETH，把该数值当成 ETH
  会造成跨资产误配。未推断首腿原生币净支出或多跳收益。复核脚本为 `verify_intermediate.py`，
  输出 `intermediate.json` 的 SHA-256 为
  `21ff67e997f78ac0f8d625d19b88a106e0080fdf8c52c1de88537c3f4dc79ef3`。
- 三池每块 19 档，共 5,472 个固定量判断。下表仅将 21 个实际 burn 数量分别放入各自父块的
  三池预设报价范围，检查该数量是否可求。此项不生成虚拟成交或误差样本。

| 池 | 可报价固定档次数 / 1,824 | 触及边界次数 | 单 tick 安全输出上限范围，rETH wei | 21 个数量中可求值 | 同池固定档成交 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Ekubo `0x964a1828…` | 1,440 | 384 | 5,528,867,328,615,579,772–5,587,605,329,901,745,654 | 21 | 0 |
| v4 `0xc1acf514…` | 1,440 | 384 | 5,478,961,322,915,391,320 | 21 | 0 |
| v4 `0xe8cd99d0…` | 480 | 1,344 | 2,515,809,146,609,445 | 0 | 0 |

最小一笔为 5,696,619,679,963,430 rETH wei，已超过 `0xe8cd99d0…` 的单 tick 安全上限。
增加相同区间的档位无法覆盖这些数量。下一轮应在另行确认的只读预算内，事前固定目标池和样本规则，
补齐该池相邻初始化 tick 及流动性变化的证据，独立核对跨 tick 报价。应继续跟踪目标池直接成交，
另外统计非 burn 兑换与多跳路线，保持原验收分母不变。

### 复现及独立计算对照

- `capture.log`、`forward/` 与 `verified.json` 分别保留采集日志、原始记录和离线结论。
  `replay.log` 记录回放退出 3。首块父哈希为
  `0xd087524e533f13d0cc90f47b8d603dcdd2fe114d6f5b7b757009ac829e504d4d`，
  末块哈希为 `0xbb460df215c405c0923a06e4b18f49a671e50386ccaca1da9672dbe498f9bc2d`。
  账本末项摘要为 `693142346cbc5f08c666e995459a630e25ce6831e1e8e5115f23341891b31120`。
  监控报告摘要为 `497f652c0c9e8d945e8cfc706b3d845eed5b158ada4c08e8d86c545a2a2c2465`，
  回放摘要为 `dac42b8e8bb93caeed57e7dd9dc05418c123a01918ef531aa90ab483fd31230e`。
- `inspect_window.py` 重放后逐字节核对报告，输出 `diagnostics.json`。
  `verify_producer.py` 用模拟传输将全部原始响应输入最终版采集器，重现 534 组相同请求及响应、
  96 份报价和 21 笔收据的配对判定。排除测试传输自身的报告标识后，验收对象一致。
  该测试仅在临时目录运行，未新增网络调用，见 `double-check.log`。
- `verify_forward_v4.py` 用本地 Forge 离线运行锁定的 `@uniswap/v4-core` 1.0.2、
  Solc 0.8.26 和 Cancun。临时副本仅调整[测试夹具](../../tests/fixtures/RethDirectQuote.t.sol)
  的批量大小约束，保留费用、精确输出和成本判定。输入包括全部已报价固定档和每块一个安全端点。
  `0xc1acf514…` 的 1,536 个向量和 `0xe8cd99d0…` 的 576 个向量均相差 0 wei，
  增加 1 wei 的负控被拒绝。两池各只有一种报价状态，分别有 16 和 6 个不同向量。
  这项复核不覆盖 Ekubo 全路径或真实成交。结果见 `forward-v4-math.json`，
  摘要为 `0b43eef9e7b3d9b6ae45da96a4318276c96cd64e974daf9b2f73abaca3a95096`。
- 用 `scripts.run_opportunity_radar --mode synthetic --reth-direct-replay-json` 将真实回放结果
  嵌入本地合成雷达。FastAPI 测试客户端读取 `/api/v1/radar/reth-burn` 返回 HTTP 200，
  保留缺失中位数、空分母和阻断原因。三项授权标志均关闭。测试客户端发出 httpx 适配弃用警告。
  见 `radar-receipts.log`。未启用任何线上服务。

## 事前约定与证据边界

- 本次是 Wave 21 的本机独立只读窗口。基线 `779813b7bbe4f848e55a477762c0ed2c0d69ec3f`。
  期间另一项文档提交 `211247365290f12a034c61778afb2253bc382f2f` 记录了
  [Aleph 的另一个 80 块窗口](WAVE21_CONSOLE_RETH_RADAR_V4V3_UNIFIED_RUST_AND_LIVE_LADDER_20261226.md)。
  其中 3 笔 Ekubo 配对属于冻结曲线。本轮没有读取该窗口的原件，未合并其样本或沿用其预算。
- 2026-12-26 05:44:39 UTC 在本地保存 `design.txt`，SHA-256 为
  `edd9385388db801212c87bc65a57cf242d4cf8d69e1281b83c8b4dbf3c205d2a`。
  目标为首次启动后的 96 个连续以太坊主网区块。仅使用 [dRPC 公共入口](https://drpc.org/docs/ethereum-api)
  `https://eth.drpc.org`，本窗口此前用量为 0，最多 650 次，最小间隔 350 毫秒，
  每 3 秒轮询一次。其他源上限为 0。费用上限与最坏费用均为 USD 0，记账值不代表账单。
  运行前检查输出不存在。每次调用前在原账本 `forward/original.sqlite3` 预留，失败也计数。
  首次拒绝、429、跳块、父哈希冲突或额度不足即停，不重试。
- 19 档计划及原探测量 0.1 rETH 的外部固定摘要为
  `e7401db4c8f7ae5229cc7e4047377159078d85d4b58f81b364f5d89ef4d0daf9`。
  12 月 23 日历史面板只用于影子决策的校准。验收使用本窗口的原始报价与收据，
  不使用模拟收益、历史估值、后期池状态或事后挑选的数量。
- 沿用 [Wave 20 的固定档标准](RETH_QUOTE_LADDER_COVERAGE_20261226.md)。
  父块已发布的同池同量报价必须早于下一块时间戳，且成功收据含单次直接兑换、单次 burn 和
  相符的 rETH 转账。以成交的 ETH 输入 wei 为分母，逐笔计算绝对差乘 10,000 后的精确分数。
  各池分别有样本、各池及汇总中位数均不超过 5 bps，所有观察都命中固定档，方可通过。
  未覆盖交易仍阻断通过。任一中位数超限优先报告超限，空样本的误差保留为未知。
  `combined_diagnostic` 额外纳入成交后按事前固定曲线求值的结果，不改变正式判定。
  价格误差不含 gas、构块者支付或补库成本。
- 单一公共源与本机时钟只能核对记录内部的一致性。不能独立证明规范链、时间、全网事件完整性、
  实际交易前状态或获利能力。未使用 Aleph、付费额度、密钥或钱包，未签名、广播、部署或调整资金权限。
  [第一阶段](../strategies/ETH_L1_MEV_INFRA_AND_NEXT_STEPS_20261223.md) 暂不晋升。

## 运行方式

历史命令留在本地 `design.txt`。采集入口为 `python -m scripts.run_reth_burn_live_shadow`，
增加 `--capture-burn-receipts`，需同时指定 `--pricing-mode block --capture-direct-quotes`、
`--direct-quote-sizes-wei standard` 或已批准的自定义档位、`--bitmap-refresh-blocks 0`。
本轮还使用 `--no-read-adjacent-ticks --no-split-routing`。默认关闭同步收据。
一次采集的请求总数等于 1 次链 ID、全部头部轮询、每个新高度的状态及日志两次调用，
再加每笔唯一 burn 交易一次收据调用。预算不足时不能只取部分收据。
新一轮采集需要其自身的只读范围和累计预算，本记录未授权复用任何原账本额度。

本轮本地材料位于 Git 忽略目录 `reports/research/reth-direct-wave21-20261226/`。
只读复核需原账本、原始 `rpc/`、`direct_quote_plan.json`、`direct-quotes/` 和完整报告。
下例不访问网络。输出文件必须尚不存在。

```sh
D=reports/research/reth-direct-wave21-20261226
.venv/bin/python -m scripts.replay_reth_forward \
  --shadow "$D/forward/shadow_report.json" \
  --expected-direct-plan-sha256 e7401db4c8f7ae5229cc7e4047377159078d85d4b58f81b364f5d89ef4d0daf9 \
  --out "$D/rechecked.json"
```

- 回放返回 0 表示当前样本通过，3 表示证据不足或超限且已写出报告，2 表示输入错误或无法发布。
  `direct_quote_validation` 含交易级原始证据序号、SHA-256、各池样本及阻断原因。
  `windows[].availability` 统计下一块到来前的各档可报价次数。最后一块无窗口内子块。
- 按时间顺序重复 `--shadow` 可以复核同源同计划的多个完整窗口。拒绝重叠、倒序、矛盾父块、
  重复交易和冲突时钟。相邻窗口的首块可使用前一窗口的末块报价，每笔标明报价与收据各自的报告摘要。
  非相邻窗口之间未观察的高度单列，不能跨缺口配对。只汇总已列窗口，不能证明连续覆盖缺口。
  汇总中位数从唯一交易重算，不对各窗口中位数取平均。
- 采集器先按区块哈希读取池状态并留存计划内报价，再按同一哈希查日志，按首个日志序号读取收据。
  原始收据、区块头、交易位置、日志集合、费用和事件金额须一致。回放只接受完整结束的窗口，
  只读复核原账本预约链及报价所处的预约区间，拒绝额外原始文件，并重算全部报价和收据判定。
  旧的独立面板模式继续使用 `scripts.reconstruct_reth_burn_executable_quotes`。

## 工程核验

本轮未提交。变更涉及 `scripts/run_reth_burn_live_shadow.py`、`scripts/replay_reth_direct_quotes.py`、
`scripts/replay_reth_forward.py`、`scripts/reth_forward_receipts.py` 和
`scripts/reth_forward_gate.py`。另涉及 `tests/unit/test_reth_shadow_monitor.py`、
`tests/unit/test_reth_forward_{receipts,gate,replay}.py`、本记录与[状态索引](../CURRENT_IMPLEMENTATION.md)。
9 个代码及测试文件的清单 `code.sha256` 的 SHA-256 为
`e331f7ed26d3e674baff23ef705bc9f28181c789df9031727a62813a8dab4021`。
网络采集启动时监控脚本的 SHA-256 为
`b7f97fa0c8f1af41a72666389e4b4d3a4590a1eda0c309e9d45f4272b7665a41`。
期间加严了跨块重复、布尔请求编号和收据一致性校验，没有重启采集或修改原始证据。

- 新入口实现前，`red-forward.log` 的模块加载失败，退出 2。
  `red-boundary.log` 中 3 项失败、16 项通过，退出 1。修正跨窗口首块漏配、
  额外原始文件和重算摘要后仍与原始金额矛盾的问题后，19 项通过，见 `green-boundary.log`。
  另有门槛和收据模块红绿记录 `forward-gate.log`、`forward-receipts.log`。
- 合成传输下，`competing.py` 的 12 轮并发演练均只有一个写入者。竞争者和重启调用均在 I/O 前拒绝，
  3 个逆序事件对应 2 张收据，10 次模拟调用，回放前后文件摘要一致。合成三池命中案例、单池超限、
  曲线诊断、空窗、缺失转账、篡改和限流均单独测试。通过案例不计入主网样本。
- `.venv/bin/python -m pytest tests/unit/test_reth_{forward*,direct*,quote_ladder,shadow_monitor}.py tests/unit/test_reconstruct_reth_burn_executable_quotes.py --tb=short`
  396 项通过，退出 0。按 `code.sha256` 清单对 9 个文件运行 mypy、Ruff 检查及格式检查，
  均退出 0，见 `focused.log`、`strict.log`。
- `CARGO_NET_OFFLINE=true cargo build --release --locked --manifest-path crates/Cargo.toml` 退出 0。
  `make contract-security-check` 退出 0，Slither 对 115 份合约运行 94 个检测器，0 项发现。
  `make security-check` 退出 0，依赖审计、Bandit、秘密扫描通过，见 `rust-build.log`、
  `contract-security-check.log` 和 `security-check.log`。
- 首次 `make check` 退出 2，见 `check.log`。Solidity 198 项常规与 22 项部署测试通过。
  Python 8,339 项和 138 个子测试通过，1 项失败，10 条多线程 `fork()` 弃用警告。
  `test_unified_reth_block_release_latency_under_5ms` 的 p50 为 5.491 毫秒，
  p95 为 11.632 毫秒。另行执行 `make frontend-check` 退出 0，12 个本地模块链接通过。
- 在首次全量检查仍在运行时，单文件与单例复核均退出 1，p50 分别为 7.960 与
  5.158 毫秒，见 `rust-parity-recheck.log`、`rust-latency-alone.log`。
  `load-check.log` 记录本机 10 个逻辑处理器，当时一分钟平均负载为 142.30。
  首轮结束后单独执行 `.venv/bin/python -m pytest -s tests/unit/test_rust_reth_block_parity.py --tb=short`，
  5 项通过，退出 0，p50 为 4.229 毫秒，p95 为 4.421 毫秒，见 `rust-isolated.log`。
  未改 Rust 代码、构建参数或测试阈值。不同负载下的实测有波动，不能据此保证持续低于 5 毫秒。
- `docs_check.py` 核对本记录及状态索引中的本地链接、三个 CLI 的帮助与参数，
  并实际执行上述离线示例。示例按预期返回 3，报告与原件逐字节相同。检查退出 0，
  见 `docs-interface.log`。
- 原 9 个文件的清单复核一致后，第二次完整 `make check` 退出 0，见 `check-2.log`。
  Solidity 198 项常规、22 项部署测试通过。Python 8,340 项和 138 个子测试通过，
  保留相同的 10 条弃用警告。编译、Ruff、mypy 与前端 12 个模块检查通过。
  `git diff --check` 及最终文件和报告摘要核对退出 0，见 `final-check.log`。
