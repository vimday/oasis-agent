# Wave 20 · rETH 多档报价与成交配对覆盖率

2026-12-26。基于 `6fea107794f2f2d978c9e569cb705f4e87031a34` 和未提交的
[Wave 19](RETH_DIRECT_QUOTE_REPLAY_20261226.md)。本轮仍为本地修改。

**当前可验证的实时同池配对为 0 笔，真实成交误差中位数未知。**
新增功能解决同一池不同数量的报价记录与配对问题。下列压力测试使用历史数量和后期池状态，
不证明实时报价准确率、收益或[阶段晋升](../strategies/ETH_L1_MEV_INFRA_AND_NEXT_STEPS_20261223.md)。
本轮没有访问链上 RPC、Aleph 或钱包，没有使用原采集账本、签名、广播或部署。

## 事前记录

- 默认保留单档。开启 `--capture-direct-quotes` 后可另加 `--direct-quote-sizes-wei standard`
  或逗号分隔的十进制整数。每个数都是 rETH wei。标准档为 1、2、5 分别乘以
  10¹⁴ 至 10¹⁹，另加 10²⁰，共 19 档，覆盖 0.0001–100 rETH。
  自定义需要 2–32 个严格递增的正整数，单量低于 2¹²⁷。自动并入原探测量后总数上限 32。
  影子决策仍使用原探测量。直接池采集仍要求块末模式、ETH/rETH 方向和位图刷新间隔 0。
- 采集前将数量、原探测量、算法版本、边界规则和摘要写入 `direct_quote_plan.json`。
  每块重用按区块哈希固定的 Multicall3 响应。记录三个池的全档报价、失败原因、价格、
  流动性、费用和精度。取报价完成时间并在读取本块日志前写入
  `direct-quotes/<状态请求序号>.json`。使用临时文件、文件同步及独占硬链接，
  发生冲突时保留原件并停止。文件系统需要支持硬链接。
- 每池只在最后成功档上方全为 `active_tick_boundary` 时寻找额外端点。仅使用当时的
  同一池状态，最多二分 127 次。要求最后可报价量有明确成本，且再增加 1 wei 就触及边界。
  固定档位及其失败记录不变。不对缺池、缺费率或其他错误补值。
- 报告读取上限为 64 MiB。应在已授权预算内使用短窗口，保留原始监控和面板分片。
  本机文件时间及哈希支持一致性复查，无法提供独立时间见证或第二数据源。

## 三种结果如何区分

| 情况 | 计入配对覆盖率 | 计入原 5 bps 指标 |
| --- | --- | --- |
| `matched`，同池同量命中事前固定档 | 是 | 是 |
| `curve_paired`，成交后将数量代入事前冻结的公式 | 是，单列 | 否 |
| `resized_after_fill`，旧单档会话事后改量重算 | 否 | 否 |
| 未报价、过迟、收据缺失或转账流向未核实 | 否 | 否 |

回放重算原始池状态、各档及端点，逐字节核对计划和每块记录。只有通过相邻父子块、时间、
完整收据、直接池、成交数量、交易位置与 rETH 转账链核验的交易才进入配对。
档间计算使用该池的整数价格步长、输入和手续费，三步分别向上取整。普通相邻报价区间
为开区间，动态安全端点允许右端相等。结果必须落在两笔有效报价的成本之间，
不做线性插值、外推或跨 tick 估价。

- `direct_quote_validation.coverage` 按交易哈希去重。基准量命中包含在固定档命中内。
  `level_matches + curve_pairs = paired_transactions`，同一交易最多计一次。
  `depth_limit_pairs` 是曲线子集。按池、命中的固定量和实际使用的区间分别统计。
- `paired_share_of_known_direct_bps` 的分母是监控首末高度内、收据解码为目标池单次精确兑换的交易。
  即使进一步的流向核验失败或监控漏块，已知候选仍留在分母。
  `paired_share_of_session_bps` 以整个窗口的面板 burn 交易加上面板外的监控 burn 交易为分母，
  含未采到收据、其他路线和已知缺口。两边都没有观察到的事件无法统计。
  份额按整数 bps 向下取整，空分母为未知。
- 5 bps 仍要求三个池和合并的固定量误差中位数分别达标。按更保守的完整性规则，
  任何未匹配固定量的观察都会记录在 `fixed_size_blockers` 中，包括事后改量。
  因此即使已知直接池覆盖率为 100%，仍可能报告证据不足。曲线误差单列在
  `frozen_curve`，不会改变固定档中位数。报告的执行和发布标志始终关闭。

## 真实数量的覆盖压力测试

[Wave 8](RETH_BURN_BRIBE_EKUBO_FORK_GAS_AND_SHADOW_20261223.md) 的区块
26,675,912–26,690,311 涵盖 652 笔 burn、642 个交易、90 张收据。留存报告中，
直接池单次精确兑换有 22 笔，数量全异。0.1 rETH 单档和 19 个固定档均精确命中 **0/22**，
但 22 个数量均落在相邻档之间。没有按这些成交反向挑选报价量。
原始请求和响应共缺 1,036 份文件，无法复核完整转账和成交链。

将这 22 个数量分别代入后续 10 份监控的 62 个块末状态，均按原池匹配。
后续区块范围为 26,691,690–26,708,765。只使用留存字段，缺状态不补造。
先检验相邻标准档，再检验增加安全端点后的结果。

| 原池 | 数量 × 区块 | 缺状态 | 标准档之间可求 | 增加安全端点后可求 | 仍触及边界 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Ekubo `0x964a1828…` | 1,240 | 520 | 690 | 696 | 24 |
| v4 `0xc1acf514…` | 62 | 56 | 6 | 6 | 0 |
| v4 `0xe8cd99d0…` | 62 | 56 | 0 | 0 | 6 |
| 合计 | 1,364 | 632 | 696 | 702 | 30 |

- 状态完整时，覆盖从 696/732（95.08%）升到 702/732（95.90%）。全量覆盖
  702/1,364（51.46%）。新增 6 个组合全部来自 26,708,760–26,708,765 的 Ekubo 状态。
  702 个结果与同状态逐量单独报价相差 0 wei，剩余 30 个数量均触及单区间边界。
- 62 个区块仅有 8 种阶梯摘要，其中 5 种能覆盖历史数量。组合高度重复，
  不能当作 702 个独立成交。单列的三份深度探针可求 58/66，缺状态 2、触及边界 6。
  其中一个区块与监控重复，未合并。所有结果仅描述模型可求范围。
- 历史资料清点和压力测试可查 `inventory.json`、`depth_stress.json`、
  `depth_with_limit.json`。前一版阶梯源码保存在 `ladder-before-depth-limit.py`。
  最终压力报告内嵌 SHA-256 为
  `2c4312f601440022dc2808a20e803a48ae35192d394594f62c9e865b62b9320e`。

## 离线复核

标准 19 档与原探测量 0.1 rETH 的 v2 计划摘要为
`e7401db4c8f7ae5229cc7e4047377159078d85d4b58f81b364f5d89ef4d0daf9`。
可在采集前离线生成并独立保留计划摘要。此例不启动监控。

```sh
.venv/bin/python - <<'PY'
from oasis_agent.fastpath.reth_quote_ladder import STANDARD_SIZES_WEI, ladder_plan
print(ladder_plan(10**17, STANDARD_SIZES_WEI)["plan_sha256"])
PY
```

对留存输入运行以下命令。`PANEL` 与 `SHADOW_REPORT` 各自需要完整的同目录证据。
`PLAN_SHA256` 应取自事前独立保留的值。未提供时，报告的 `plan_pin_matched` 为未知。
摘要匹配只证明计划内容一致，不能证明保留时间。输出目录须为空或尚未创建。

```sh
.venv/bin/python -m scripts.reconstruct_reth_burn_executable_quotes \
  --panel "$PANEL" --offline-receipts-only --direct-quote-shadow "$SHADOW_REPORT" \
  --expected-direct-plan-sha256 "$PLAN_SHA256" --out "$NEW_OUTPUT"
```

## 代码范围与验证

本机日志、可复核脚本和合成输入位于 `reports/research/reth-direct-wave20-20261226/`，
受 Git 忽略。源码清单 `task.sha256` 绑定以下 8 个文件，另有本记录和[当前实现](../CURRENT_IMPLEMENTATION.md)。

| 范围 | 文件 |
| --- | --- |
| 数量、价格曲线和端点 | `src/oasis_agent/fastpath/reth_quote_ladder.py` |
| 采集、回放和 CLI | `scripts/{run_reth_burn_live_shadow,replay_reth_direct_quotes,reconstruct_reth_burn_executable_quotes}.py` |
| 单元测试 | `tests/unit/test_{reth_quote_ladder,reth_direct_replay,reth_shadow_monitor}.py` |
| EVM 差分 | `tests/integration/test_reth_direct_quote_v4.py` |

### 合成端到端结果

- `smoke.py` 和 `synthetic/summary.json` 留存 8 次 CLI 复核。全部离线回放请求数为 0。
  三笔非基准量成交分别命中三个预设档。另三笔档间成交单档模式只能事后改量，多档模式可配对
  3 笔，固定量验收仍为证据不足。超界、恰好位于动态端点、单池超限和漏收据均分开测试。
  实际面板采集器配合模拟传输，收据上限从 3 降至 2 后，已知直接池的配对为 2/2，
  会话分母仍是 3，覆盖 2/3，报告明确缺 1 张收据。
- 单档、19 档和 32 档各 15 个模拟区块，均发出 46 个完全相同的模拟请求，逐帧核验通过。
  本次监控报告分别为 464,063、675,577 和 758,195 字节。后两者另有 222,819 和
  305,559 字节逐块记录。大小随数据变化。新增本地计算与磁盘成本，未增加请求。
- 对 512 个合成 v4 池状态，分别提供一个低档和一个不可报价的高档。对照独立边界公式和
  本地锁定的 `@uniswap/v4-core` 1.0.2 的 `SwapMath.computeSwapStep`。
  512 个低档、3,072 个内部数量、512 个动态端点共 4,096 组，含费输入和精确输出
  逐 wei 相符。额外确认每个端点加 1 wei 时被拒绝。ABI 向量摘要仍与 Wave 19 一致，
  见 `v4-boundary.log`。Ekubo 未进行全路径 EVM 等价证明。
- 固定合成状态下预热 10 次、各测 200 次。单量报价中位数 0.031 ms，构造标准阶梯及
  动态端点中位数 2.804 ms、p95 为 3.330 ms，单次档间求价中位数 0.119 ms。
  见 `latency.py` 与 `latency.log`。这是并行跑测试时的本机 Python 计算耗时，
  不含读写、网络或整个决策过程。多档采集默认关闭。

### 可复核的检查

本机 Python 3.15.2，使用锁定的环境。为保留并行工作，以开头的提交导出临时副本，
同步公开源码、测试和配置改动、删除项、锁定的合约依赖及原构建的两个 Rust 产物。
完整检查的覆盖清单见 `release.sha256` 和 `deleted.txt`。清单文件的 SHA-256 为
`195d1dccddcd1c734d4818a610d125638d9729686050be52aa78d4678131637d`。
检查启动后四份合约测试及 `scripts/verify_profit_authority_rehearsal.py` 有并行变化。
本轮 8 个代码和测试文件与验收副本逐项相符，结论限于核对过的版本。

- 隔离副本的 `make check` 退出 0，见 `check.log`。Foundry 182 项常规和 22 项部署
  测试通过。Python 8,158 项及 138 项子测试通过，恢复采集测试仍有 10 条多线程
  `os.fork()` 警告。前端 12 个本地模块链接通过。
- `focused-final.log` 中 286 项通过。运行 Ruff、显式包路径 mypy 及以下测试，退出 0。

```sh
.venv/bin/python -m pytest --tb=short --show-capture=no \
  tests/unit/test_reth_quote_ladder.py tests/unit/test_reth_direct_replay.py \
  tests/unit/test_reth_shadow_monitor.py tests/integration/test_reth_direct_quote_v4.py \
  tests/unit/test_reconstruct_reth_burn_executable_quotes.py tests/unit/test_reth_direct_quotes.py
```

- `make security-check` 退出 0，锁定依赖无已知漏洞、Bandit 各级别均为 0，密钥扫描
  无新增未审候选，见 `security-check.log`。`make contract-security-check` 退出 0，
  Slither 使用 94 个检测器检查 115 个合约，结果为 0，见 `contract-security-check.log`。
- 当前工作区 `make lint format typecheck frontend-check` 退出 0，见 `workspace.log`。
  文档本地链接、CLI 选项、合成输入下的两段离线示例、源码摘要和 `git diff --check`
  均通过，见 `docs-interface.log`、`docs-example.log` 和 `final-check.log`。

### 失败记录与修复

- 缺少多档 API 时回放新增两例和采集端首批三例失败，见 `red-ladder-replay.log`、
  `producer-red.log`。加入写入故障和冲突测试后，另一次 5 项失败，见
  `producer-red-io.log`。以上 pytest 均退出 1。实现独占留存后通过。
- 阶梯模块尚未实现时，测试收集退出 2。初次 mypy 因报价行类型和仍在接入的参数退出 1。
  重算摘要后篡改费用或区间的两例先失败，修复后通过，见 `quote-ladder.log`、
  `producer-unit.log` 及 `producer-unit-final.log`。
- 三池各一笔精确命中，另有一笔事后改量时，旧逻辑仍可能报告达标。
  `red-additional.log` 中 1 项失败、20 项通过，退出 1。现将所有非固定量观察
  显式列为阻断项。增加动态端点前的聚焦回归共 277 项通过，见 `focused.log`。
- 首次动态端点单测 10 项失败，端到端两项失败，均退出 1。加入边界证明后，
  对应的 48 项单测和 7 项回放抽查均通过，见 `quote-depth-limit.log`、
  `red-depth-limit.log` 和 `depth-focused.log`。
- 使用历史原面板和旧监控试跑时缺少第一份原始区块头请求，程序按预期退出 2，
  未创建输出，见 `historical-refusal.log`。没有用衍生摘要代替原始响应。

### 下一步

在下一次获准的只读窗口开始之前独立保留计划和时间范围。对同一时段完整保留
监控、原始区块头、池调用、日志和收据，重点核对 `0xe8cd99d0…` 的实际可用深度。
分别报告三池固定量样本数、曲线配对数、总体分母和失败原因。缺少交易级证据或
三池精确样本时继续标记证据不足，不据此提高资金权限。
