# Wave 19 · rETH 直接池报价与收据回放

2026-12-26，基于 `6fea107794f2f2d978c9e569cb705f4e87031a34` 和
[Wave 18](RETH_ROUTE_GAS_AND_CAMPAIGN_EVIDENCE_20261226.md) 的本地改动。本轮未提交。
对应[第一阶段实时报价验收](../strategies/ETH_L1_MEV_INFRA_AND_NEXT_STEPS_20261223.md)。

**本机历史材料中，可用的实时配对为 0，误差中位数未知。** 新增的是记录和核验能力。
本轮未连接链上 RPC、Aleph 或钱包，未改变原始采集账本，也未签名、广播或部署。
所有新增演练均为合成数据或离线重读。七天覆盖、5 bps 和样本外盈利均未据此通过。

## 记录与核验

1. 影子监控的 `--capture-direct-quotes` 默认关闭。开启时需使用 `--pricing-mode block`、
   `--v4-orientation eth_reth` 和 `--bitmap-refresh-blocks 0`。复用原来的 Multicall3，
   按头部哈希与 `requireCanonical=true` 读取。服务拒绝时停止，不降级到区块号。
   同一轮询序列不增加调用。记录头部、池状态、日志对应的请求序号和计算完成的 UTC 毫秒。
2. 对预先固定的 rETH 输出量，分别计算 Ekubo `0x964a1828…`、v4 `0xc1acf514…`
   和 `0xe8cd99d0…` 的 ETH 输入。两种资产均使用 18 位整数最小单位。v4 先按方向合成
   协议费与 LP 费，再按精确输出计算价格步长、向上取整的输入与手续费。Ekubo 沿用紧凑价格
   和单区间模型。缺状态、方向错误、费率异常或可能触及未验证的 tick 边界时保留原因和空价格。
3. 离线入口接受一份完整监控记录和一个原始面板分片。逐项重放原始请求与响应，校验
   链、摘要、请求序号、重轮询区块头、父子关系、交易位置、完整调用参数、原始池状态及报价。
   面板另核对原始事件扫描范围、费用历史、收据、已留存的区块头与适用的付款跟踪。
   监控窗口内漏采的面板 burn 单独计数。窗口外的面板事件不列为漏采。
4. 一笔合格配对需要相邻区块、同池、同量、报价时间早于子块时间戳、单次兑换、单次 burn、
   成功收据、连续日志及两笔相同数量的 rETH 转账。资金流依次为池管理合约到 burner，
   再由 burner 到零地址。核对调用方、符号和成交后的价格、tick、流动性与适用的费率。
   交易的 ETH 成本取自已解码的 swap 事件，不含 gas、构块者支付或补库成本。
5. 每笔误差为 `abs(报价 ETH wei − 成交 ETH wei) × 10,000 / 成交 ETH wei`。
   用精确分数求中位数，偶数样本取居中两项的均值，展示整数才向上取整。本轮加严为
   三个池分别有样本、各池和合并中位数均不超过 5 bps，且无未解决的覆盖问题。
   单池超限即报告 `outside_threshold`。无超限但覆盖不足时顶层值为 `null`。
   看到收据后改量复算仅进入 `retrospective_only`。合并中位数的判定单列在
   `pooled_within_threshold`。CLI 退出 0 表示已生成报告，验收结论需读取报告。

记录时间来自本机时钟，原始文件与报告哈希只能支持一致性复查。独立时间见证、
链上双源真值、池运行时代码和交易执行前状态均未由这个过程证明。
`promotion_evaluated`、`execution_eligible`、`release_permitted` 均为假。

### 离线用法

下例的两个输入文件需要各自同目录下完整的 `rpc/`。输出目录必须为空或尚未创建。

```sh
.venv/bin/python -m scripts.reconstruct_reth_burn_executable_quotes \
  --panel "$PANEL" --offline-receipts-only \
  --direct-quote-shadow "$SHADOW_REPORT" --out "$NEW_OUTPUT"
```

缺少监控输入时仍报告证据不足。提供监控输入却未启用离线模式时，在任何网络请求前拒绝。
保留从其他目录按脚本路径启动的用法。已有的合并摘要不能代替分片原始字节。

## 历史证据与样本局限

本地核验日志位于 `reports/research/reth-direct-wave19-20261226/`，未纳入 Git。
`inventory.py` 与 `inventory.log` 对下列留存报告重算摘要，未将摘要当作原始 RPC 证据。

- Wave 8 的 26,675,912–26,690,311 区块窗口含 652 笔 burn、90 张收据。旧报告按数量
  精确匹配的直接池成交共 22 笔，Ekubo 20 笔，两个 v4 池各 1 笔。22 个数量互不相同。
  40 个入选报价块中仅覆盖其中 9 笔 Ekubo，旧可执行报价来自 v3。原面板缺第一份
  `eth_getBlockByNumber` 请求字节。离线入口退出 2，未创建输出，见 `legacy-refusal.log`。
- 另 10 份监控的 62 个区块位于 26,691,690–26,708,765，均晚于旧面板，未记录新字段。
  其中 6 份的探测量为 0.1 rETH，另 4 份无此字段。即使忽略时间，0.1 rETH 也未命中这 22 笔。
  三份后续 tick 探针最早为 26,701,700。
- 两次历史分叉重放与旧收据的池、数量和 ETH 输入吻合，但已使用已知成交参数。
  Ekubo 26,676,074 → 075 使用分叉原状态，输出 18,066,880,687,236,833 rETH wei，
  输入 20,970,089,299,116,378 ETH wei。v4 26,688,871 → 872 另用了合成抵押，
  输出 749,069,653,071,770,071 rETH wei，输入 871,200,000,000,000,000 ETH wei。
- 26,701,700 的同哈希三腿分叉记录含合成抵押。按留存 LP 和方向协议费重建 v4
  `0xc1acf514…`，输出 5,084,749,900,694,520,684 rETH wei 的报价与执行均为
  5,967,336,322,398,841,549 ETH wei。Ekubo 腿触及区间限制，模型返回
  `active_tick_boundary`，未给出数值。
- [历史事件取证](ETH_TRANSFER_FINGERPRINT_20261127.md)中区块 26,405,358 的同一
  Ekubo Core 日志 629 和 692 的后 64 字节与留存调用返回一致。它们来自其他池，
  仅用于交叉检查事件编码。未完成 Ekubo 模型的全路径 EVM 差分。

## 合成回放与合约差分

`synthetic/results.json` 汇总四次命令行回放。每例核对报告摘要，实际网络调用均为 0。
首例包含重复轮询，原始交换共 14 组，均由测试传输层生成。

| 夹具 | 计入笔数 | 结论 | 报告 SHA-256 前 16 位 |
| --- | ---: | --- | --- |
| 每池一笔相同成本 | 3 | 三池中位数均为 0 bps | `2fbe402e7329b625` |
| 仅一个池发生偏差 | 3 | 合并为 0 bps，分池超限 | `3c5ffd4e015d1a33` |
| 收据后改量 | 2 | 另 1 笔仅供回顾，证据不足 | `f449265dc021c650` |
| 监控中途跳过有 burn 的区块 | 3 | 缺 1 笔，证据不足 | `9ec7d1e2701790aa` |

另用 `collect_reth_burn_panel.collect` 和合成传输层生成原始面板，按两个区块分段扫描。
采集器模拟调用 7 次时取得 3 张收据，离线配对 3 笔。收据上限设为 2 时模拟调用
6 次，离线配对 2 笔，另 1 笔标为 `missing_receipt`，顶层判定未知。
两次回放的 `requests_used` 均为 0，见 `collector-smoke.log`。

两个 v4 池各构造 256 种状态，每种 8 笔区间内订单。使用锁定的 `@uniswap/v4-core`
1.0.2 中的 `ProtocolFeeLibrary`、`TickMath` 和 `SwapMath.computeSwapStep` 直接核验。
4,096 组精确输出和含费输入逐笔相符，差异 0 wei。另按每种状态测试第一个不可安全报价的
数量、名义容量和容量加一。部分状态的三个边界输入重复。覆盖正负 tick、非对称方向费率、
极小数量与大于 Q96 的流动性。向量确定性生成，ABI 编码 SHA-256 为
`a6749e68872e1baf77e8478f39d22418f442e116cf99c862a568f21609610549`。
Forge 1.10.1 本地离线运行，Solc 0.8.26，Cancun，优化器 200 次。该演练仅核验单区间计算。

## 改动和复核

| 范围 | 路径 |
| --- | --- |
| 池报价与状态 | `src/oasis_agent/fastpath/reth_direct_quotes.py` |
| 影子采集与离线核验 | `scripts/{run_reth_burn_live_shadow,reconstruct_reth_burn_executable_quotes,replay_reth_direct_quotes}.py` |
| 单元测试 | `tests/unit/test_{reth_direct_quotes,reth_direct_replay,reth_shadow_monitor,reconstruct_reth_burn_executable_quotes}.py` |
| EVM 差分 | `tests/integration/test_reth_direct_quote_v4.py`、`tests/fixtures/RethDirectQuote.t.sol` |
| 交接 | 本记录及[当前实现](../CURRENT_IMPLEMENTATION.md) |

Python 3.15.2，仓库锁定环境。工作区有并行修改。隔离副本从上述提交导出，
按 Wave 18 的 SHA-256 清单恢复未变的 14 个文件以及两个 Rust 发布构建产物，
再覆盖本轮 10 个代码与测试路径。监控脚本同文件的并行空值检查保留。
`task.sha256` 记录本轮文件，`release.sha256` 记录组合验收范围。
这些结果只适用于该组合，不代表并行修改整体通过。

### 通过的检查

- 最终副本串行运行 `make contract-security-check && make check`，退出 0，
  见 `release-check.log`。Foundry 173 项常规、22 项部署测试通过。Python 7,916 项、
  138 项子测试通过。10 条警告来自恢复采集测试中的多线程 `os.fork()` 调用。
  编译、Ruff、mypy 和前端模块检查通过。组合清单 `release.sha256` 的文件摘要为
  `20eac3ac44e698799abf37de48d1faa93cbd08d9c8cd2971f23b4711db30fe89`。
- 影子监控、收据重建、报价和回放 4 个单元测试文件共 207 项通过，见
  `focused.log`、`focused-final.log`。新增的 v4 合约差分集成测试单独通过。
- 隔离基线的 `make security-check` 退出 0，见 `release-security-check.log`。
  锁定依赖无已知漏洞，密钥扫描无新增未审候选。基线 Bandit 有 256 个低级别项，
  中高级别为 0。基线 `make contract-security-check` 退出 0，Slither 扫描 114 个合约，
  保留了 11 条提示，见 `contract-security-check.log`。基线门槛不等同于工作区的新门槛。
- 并行的[安全加固](SECURITY_HARDENING_20261226.md)提高了检查级别。工作区执行
  `make security-check` 退出 0，Bandit 开启 `--ignore-nosec` 后各级均为 0，
  见 `workspace-security.log`。按工作区源码另建副本运行 `make contract-security-check`，
  `--fail-pedantic` 退出 0，115 个合约、94 个检测器、0 条结果，见
  `workspace-contract-security.log`。源码与检查命令已复核，见 `verification.log`。
- 工作区 `make lint format typecheck frontend-check` 退出 0，见 `workspace-checks.log`。
  类型检查范围扩展后再跑 `make typecheck`，439 个源文件通过，见
  `workspace-typecheck.log`。另查本轮 9 个 Python 文件的 Ruff 和显式包路径 mypy、
  4 个运行文件的 Bandit、Solidity 夹具格式及 `git diff --check`，见 `workspace-focused.log`。

### 失败和修正记录

- 新增参数和中位数入口尚未实现时各有一项失败，见 `red-entry.log` 和 `red-median.log`。
  重封报告、缺口和分池判定等回归初跑 23 失败、15 通过，见 `red-reseal.log`。
  三次均退出 1。修正后 38 项通过，见 `replay-regression.log`。随后增加 CLI 回归。
- 初次 mypy 因可选区块头类型退出 1，见 `types-initial.log`。修正后八文件通过。
  按文件启动曾因包路径退出 1，见 `cli-path.log`。首次验证命令误用了 zsh 的
  `path` 变量，退出 127，见 `cli-path-fixed.log`。更名后从仓库外复跑成功，
  见 `cli-path-retest.log`，与模块方式的核验结果相同。
- 初次差分生成器把名义容量减一视作总能报价，退出 1，见 `evm-oracle.log`。
  大流动性下价格步长可能取整到边界。修正生成器以同时满足容量和价格两项限制。
  第二次误编译上游无关测试，缺依赖退出 1，见 `evm-oracle-2.log`。限定导入后通过，
  见 `evm-oracle-3.log`。将演练纳入测试后，首次附加 mypy 检查因导入位置退出 1，
  见 `evm-integrated.log`，改从 `eth_abi.abi` 导入后通过，见 `evm-integrated-final.log`。
- 首次链接检查误把现有 `verification/` 目录链接当作缺失文件，退出 1，见
  `docs-initial.log`。改为接受存在的文件和目录后通过，见 `docs-recheck.log`。
- 首次隔离 `make check` 在 Python 测试阶段退出 2，7,914 项通过、1 项失败。
  `test_base_head_compare.py:122` 的模拟 HTTP 轮询与 WebSocket 通知到达次序不符合
  测试预期，第二对时间差为 −56,086,375 ns，见 `check.log`。该文件单独重跑
  4 项均通过，见 `head-retest.log`。未修改该测试或相关实现。该轮还未纳入新增
  EVM 集成测试，按脚本路径启动的兼容修复在 Python 测试开始前同步，随后复查格式与类型。

## 下一步

下一次获准的只读观察需要同时保留完整影子会话和覆盖其成交区块的原始面板分片。
评估之前固定数量和观察窗口，保留未成交、错过窗口、无法报价与缺失收据的计数。
历史成交量分散，固定单一数量可能长期无法形成三池样本。若采用多档数量或预先记录
一条报价曲线，应在采集前确定算法、范围与判定口径，并用未参与设定的窗口验证。
目前的改量回算仍只供诊断。未满足这些条件时维持证据不足，不为凑样本调整 5 bps 阈值。
