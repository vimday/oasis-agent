# Wave 18 · rETH 拆单成本、报价身份与七天采集证据

2026-12-26，基线 `6fea107794f2f2d978c9e569cb705f4e87031a34`，本地未提交。
按 [ETH L1 计划 Phase 1](../strategies/ETH_L1_MEV_INFRA_AND_NEXT_STEPS_20261223.md)
推进离线核验。**维持影子研究，暂不晋级。** 当前可逐笔重放 652 个事件，固定盘口下
正净额决策为 0。七天完整证据、同池报价精度和未参与校准的样本外结果均待核验。

[Wave 17](RUST_SUB2MS_GATE1_PASS_AND_PROTOFEE_BACKTEST_20261226.md)
记录的 30/84 轮、1,581 次 burn 和 68 条合并 trace 属于当次 Aleph 快照。本机只有该批次的汇总，
无法用新规则重验全部原始字节或更新采集进度。本轮没有连接 Aleph、发起链上 RPC、
改变采集进程或预算、接触钱包、签名或广播生产交易。测试中的 Anvil 仅使用本地夹具。

## 选路与记账

旧实现用每增加一腿 48,500 gas 选择候选，再用单独的执行器气耗计算净额。
三腿候选比较时按 312,320 gas 计价，结算估算却可使用 406,678 gas。
修正后，Python 和 Rust 都使用实际非零腿数，先比较
`DEX 输入 wei + 整条路线 gas × baseFee wei/gas`，同价优先少腿。
构块者支付按赎回额和费率向上取整，在路线成本之外扣一次。

| 路线 | 本次使用的 gas 单位 | 依据 |
| --- | ---: | --- |
| 单池，Ekubo 除外 | 215,320 | 回测基线 |
| Ekubo 单池 | 326,836 | 单独的执行器参数 |
| 双腿 | 263,820 | 基线加 48,500 |
| 三腿 | 406,678 | 显式传入 Osaka 演练值，省略参数时沿用 312,320 的线性估计 |
| 轻库存 | 201,968 | 加回买入等量 rETH 的兑换成本，尚未计入持有成本和补库 gas |

- 合成回归采用 25 rETH、27 Gwei、35 bps。旧版放开三腿后净额为
  −315,568,906,859,827 wei，限制双腿时为 +572,519,047,527,912 wei。
  修复后放开三腿也选择双腿。折扣三腿仍须每腿至少 1 wei，库存基差按精确比值的上界检查。
- `oasis.reth-burn-split-backtest.v2` 的 `*_all_in_cost_wei` 包含整条路线 gas。
  用 `bitmap_eth_in_wei`、`bitmap_gas_cost_wei` 和 `bitmap_atomic_gas` 分辨兑换输入、
  ETH 费用和 gas 单位，停用 `bitmap_extra_gas_wei`。未传 `route_gas` 的通用梯队调用仍沿用旧接口，
  包括既有实时影子监控的增量 gas 诊断。本轮校准仅针对离线回测。
- 默认入口拒绝缺少摘要或带故障的面板、区块费用冲突、伪造池身份、整数溢出和空回放。
  原生内核响应须逐项核对规模、池、腿与成本。差分失败时记录原因，整组回退到 Python。
- 单笔固定 gas 分摊到 3 或 4 wei 的合成订单时，27 Gwei 下负价差会超过有符号 64 位范围。
  拆单的 `spread_bps` 改用有符号 128 位整数，FFI 保留 JSON 整数，Python 回退同步拒绝越界。
  四档 baseFee、八种数量、三种三腿气耗、两种深度共 192 次合成差分全部一致。

## 留存样本与对照结果

以太坊主网历史面板覆盖 26,675,912 至 26,690,311。统一使用区块 26,702,121 的
五池深度和兑换率，区块哈希为 `0x3f68b6cdf6f956e56e5015a479ba4b1634cc12c2cd8680295dfbd0c875695aa8`。
全部事件都早于探针。40 条构块者支付样本截至区块 26,691,194，其中 32 笔交易与回放的
642 笔独立交易重合。仅复核留存 JSON 和哈希，原始 RPC 字节未在本机重验。
`out_of_sample_eligible`、`execution_eligible` 和 `release_permitted` 均为 `false`。

| 项目 | 结果 |
| --- | --- |
| Python 与 release Rust 逐笔对照 | 含协议费与仅 LP 费各 652 × 2 种深度，共 2,608 次，0 差异，0 回退 |
| 盘口可容纳的事件 | 单 tick 638，多 tick 652，新增 14 |
| 拆单优于单池 | 24 次，其中双腿 6 次、三腿 18 次 |
| 修正前后多 tick 分配变化、净额变化 | 各 0 次。652 次均未产生正净额决策 |
| 相对单池的成本节省 | 76,737,798,980,365,484 降至 76,520,889,337,898,494 wei |

独立逐行核对输入数量、gas、构块者支付、库存净额及总和。18 次三腿各补计
`94,358 × baseFee`，合计 216,909,642,466,990 wei，解释全部节省额差异。
该指标只比较路线成本。它不能代表历史成交、扣除所有成本的收益或策略优势。

### 假设费率压力测试

固定同一五池盘口及留存的 652 个数量，逐档把全部事件的 baseFee 替换为假设值。
只改变选路用的三腿气耗，分别使用 312,320 和 406,678。对两者选出的路线统一按
406,678 的三腿气耗重估成本。1、5、100 Gwei 下两种模型选路相同。
27 Gwei 下 16 个数量从三腿改为双腿，数量范围约 7.77 至 20.41 rETH，
合计成本差 30,188,198,598,297,394 wei。Rust 扫描全部组合，
Python 逐一重算发生变化的 16 对路线。此处不使用历史费率，也不推断成交概率。

另以 Wave 17 留存的区块 26,708,760 在本机 arm64 做延迟抽查。计时覆盖 Python 请求构建、
本地 Rust 批量调用及结果解析核验，每组预热 5 轮后计 100 轮，逐轮与 Python 比对。
0.1、1、2、5、20 rETH 五档的 p50/p95 为 2.478/2.670 ms，再加 25、100 rETH 的七档为
3.401/4.067 ms，差异为零。全量测试同时运行，不与 Aleph 的不同硬件和窗口计算加速比。

## 报价与采集边界

[Wave 8 记录](RETH_BURN_BRIBE_EKUBO_FORK_GAS_AND_SHADOW_20261223.md)
曾说明 `0xf24af07c…` 是 wstETH/rETH。旧报告 40/40 个块的最佳 v4 现货字段仍选中了该池。
用留存字段重建解码输入，仅允许 `0xc1acf514…` 和 `0xe8cd99d0…` 直接池计入 v4 成本，
分别在 4 和 36 块胜出。对每次 burn 取含费 v3、v4 现货买入价的较小值，买入额向上取整。
48 次中 v3 胜出 44 次、v4 胜出 4 次。`best_spot_gross_upper_wei` 合计由
15,109,647,721,014,847,619 降至 3,975,085,545,231,804,914 wei。
这里修正的是跨池现货毛差上界，保留历史 v3 单独对照。重编码字段属于派生数据。

- 核对收据交易、块、日志与 burn 身份。按 v4-core 1.0.2 的 `PoolManager._swap`
  和 `IPoolManager.Swap` 使用调用方符号，ETH 支出为负，rETH 收入为正。Ekubo
  `0x964a1828…` 使用 116 字节匿名事件和相反的池侧符号。未知池、错向及其他币种不能构成直接成交。
- 现有重建器只提供 UniV3 QuoterV2 与现货参考。Ekubo 和 v4 同池同量可执行报价配对为 0，
  `direct_quote_validation.status=insufficient_evidence`，中位绝对误差为 `null`，5 bps 门槛待验。
- 采集刷新核验原始文件摘要、连续 `eth_getLogs` 查询与事件、运行顺序、终态及预留和使用量，
  对照区块头与调用树重建 trace 行。采集中断、并发改写、未完成恢复或证据缺失均不能报完成。
  1,500 次门槛统计合并面板中已知 baseFee 的事件，含历史部分。高费样本要求至少 30 条
  baseFee ≥ 0.2 Gwei 的 trace，其中至少 10 条为轻库存类。
- 七天按前向日志中首末有效区块的事件时间差至少 604,800 秒计算，排除历史底板和末轮等待。
  84 轮本身不能证明七天覆盖。仅评估采集条件，`promotion_evaluated=false`。
  预留量来自运行日志，`original_ledger_verified=false`。未独立重建所有非 trace 收据与费用历史。

## 复核方法

本地目录 `reports/research/reth-burn-wave18-20261226/` 留存对照、日志和复核脚本，
不纳入 Git。复跑使用新的输出路径。包含计时字段的报告哈希只对应本次运行。

```sh
CARGO_NET_OFFLINE=true cargo build --release --locked --manifest-path crates/Cargo.toml
.venv/bin/python -m scripts.run_reth_burn_split_backtest \
  --panel reports/research/reth-burn-panel-2d-drpc-20261223/panel.json \
  --probe reports/research/reth-cl-tick-bitmap-probe-wave16-protofee-20261225/probe.json \
  --bribe-traces reports/research/reth-burn-bribe-traces-20261223/bribe_traces.json \
  --tri-split-3leg-gas 406678 --include-burn-rows --compare-legacy-lp-fee \
  --use-rust-kernel --rust-parity-all --out reports/research/reth-burn-wave18-20261226/recheck.json
```

| 本地文件 | 本次 SHA-256 |
| --- | --- |
| `before.json` 报告，旧版分层抽查 | `f92a39818d2e365b02103ff98c3102d398e8bdb06c2ff155536e825fc4f9dadc` |
| `recheck.json` 报告，最终版全量核验 | `33d33a63240e6f72ce18eec837878d2b3db25757c35cd3eb1f8a3c2fe2c60568` |
| `comparison-release.json` 逐笔对账报告 | `a74a1edc9deaf57c499ce46e593e494351b22c500422d01eac17ed9c3fc7b046` |
| `wave8_spot.json` 现货修正报告 | `53baf3a0ec80fd5f8ea5e3155afd7a4d89f5208cd215cbf7711c1af054704c41` |
| `sensitivity.json` 假设费率压力测试 | `09b843b3b97038411277af13ade3c5e3c70be08496c644f6e8812d7e154801e8` |
| `benchmark-release.json` 本机抽查报告 | `8cfbdf07688521c4b31ae797b1a6c46b24117e2bd67ce7ecd26aadc1e9e3bd39` |
| `liboasis_core.dylib` 文件 | `e200e3d86585b2be130b7103292847b6e04a4a8abdbb7b6242ee3db5e9dad870` |

## 代码范围与验收

| 范围 | 变更文件 |
| --- | --- |
| 选路与反事实回放 | `src/oasis_agent/fastpath/{cl_multitick_router,cl_tick_probe,reth_split_backtest}.py`、`crates/oasis-core/src/{cl_multitick,ffi}.rs`、`scripts/run_reth_burn_split_backtest.py` |
| 事件面板与报价 | `scripts/{collect_reth_burn_panel,reconstruct_reth_burn_executable_quotes,refresh_reth_burn_campaign_analytics}.py`。采集器仅将两个解析回调改用 `partial` 绑定参数，请求与预留逻辑不变 |
| 回归 | `tests/unit/test_{reth_split_backtest,reconstruct_reth_burn_executable_quotes,refresh_reth_burn_campaign_analytics,merge_reth_burn_bribe_traces,collect_reth_burn_bribe_traces,reth_burn_forward_campaign}.py` |
| 构建与记录 | `Makefile`、[当前实现](../CURRENT_IMPLEMENTATION.md)、本记录 |

本机 Python 3.15.2，使用锁定的 `.venv`。检查日志和 SHA-256 清单位于上面的本地目录。
`final.sha256` 绑定 16 份代码与测试文件、Rust 动态库和命令行程序。
本轮在当前实现索引中只更新日期与 Wave 18 条目，保留同文件中并行修改的控制台一行。
未改动并行工作中的控制台、证据存储和策略规划文件。

### 失败记录与处理

- 补丁前，`red-27gwei.log` 中选路反例和面板缺摘要均失败。报价与边界负例见
  `red-bounds.log`、`red-discount.log`、`red-dust.log`、`red-spread-bounds.log`，pytest 均退出 1。
  `rust-red-discount.log`、`rust-red-dust.log` 的 Rust 回归均退出 101。
- 初次 `make security-check` 退出 2，沙箱内 pip-audit 无法升级临时环境中的 pip。
  日志为 `security-check.log`。在获准环境复核依赖后通过。
- 首轮 `make check` 退出 2，7,779 项通过、11 项跳过、1 项失败。Slither 先执行
  `forge clean` 并跳过测试合约，导致 Anvil 演练缺少 `MockAtomicERC20.json`。
  日志为 `make-check.log`。重建后单项演练通过，见 `drill-retest.log`。
  串行 `make check` 现先完成合约构建和测试，再运行依赖其产物的 Python 测试。
- 工作区第二次检查和后续 lint 各退出 2，并行编辑中的控制台测试曾触发 E501 和 F401，
  见 `make-check-final.log` 和 `workspace-recheck.log`。之后工作区
  `make lint format typecheck frontend-check` 退出 0，见 `workspace-latest.log`。
- 第一次隔离检查退出 2，7,790 项通过、1 项失败。只复制了动态库，缺少命令行二进制
  `oasis-fastpath`，见 `make-check-isolated.log`。补齐同一构建的两个产物并验证摘要后，
  命令行、极小订单和越界回归共 4 项通过。
- 含并行修改的工作区再次运行 `make check` 退出 2，7,850 项通过，唯一失败为
  `test_example_is_a_bounded_market_config`。测试进程仍从旧路径
  `configs/research.base-eth-usdc.example.json` 读取已经迁移的配置，
  见 `make-check-release.log`。按新路径重跑 `tests/unit/test_lp_research.py` 的 4 项测试，
  以及 `make lint format typecheck frontend-check` 均退出 0，见 `workspace-postcheck.log`。
  工作区在检查期间持续变化，未将这次组合结果计作同一版本的完整通过。
- 附加 mypy 检查首次退出 1。测试曾从脚本隐式导入常量、返回未检查的值，导入的采集模块和夹具
  也有类型错误，见 `task-extra-mypy.log` 和 `task-full-mypy.log`。修复后使用
  `MYPYPATH=src .venv/bin/python -m mypy --explicit-package-bases` 检查本轮 13 个 Python 文件及其导入，
  退出 0，见 `mypy-all-final.log`。

### 通过的检查

最终全量检查在基线归档上覆盖本轮 16 个文件，使用同一锁定环境、合约依赖与两个 Rust 产物。
先后在工作区和隔离副本核对 `final.sha256`，隔离副本以 `PYTHONPATH="$PWD/src" make check`
运行。保留了 Python 对多线程进程使用 `fork()` 的 10 条弃用警告以及 Foundry 的弃用提示。

| 检查 | 结果与日志 |
| --- | --- |
| 最终隔离副本 `make check` | 退出 0，7,794 项 Python 测试、138 项子测试、195 项 Foundry 测试及前端、格式和类型检查通过，`make-check-isolated-final.log` |
| 11 份专项测试，见下方命令 | 退出 0，250 项通过，`focused-all-final.log` |
| `CARGO_NET_OFFLINE=true make rust-check` | 退出 0，fmt、Clippy 与 75 项 Rust 测试通过，`rust-release.log` |
| 锁定 release 构建和全量差分 | 退出 0，`rust-green-dust.log`、`native-gas-verified.log`、`replay-signed-bounds.log` |
| `make security-check` | 退出 0，依赖审计未报已知漏洞，Bandit 中高危为 0，密钥扫描通过，`security-isolated-final.log` |
| `make contract-security-check` | 退出 0，Slither 检查 114 份合约，94 个检测器，11 项信息与风格提示，无 Low 或更高级别发现，`contract-security-check.log` |
| `make profit-deployment-check` | 退出 0，离线配置核验，无容器启动和网络请求，`profit-deployment-check.log` |
| 文档和接口检查 | 逐一检查本记录与新增索引链接、复跑示例参数、6 份报告摘要、三个脚本的 `--help` 和 `git diff --check`，退出 0，见 `docs-smoke.log` |

```sh
.venv/bin/python -m pytest --tb=short \
  tests/unit/test_{reth_split_backtest,cl_multitick_router,cl_tick_probe}.py \
  tests/unit/test_{rust_cl_multitick_parity,rust_cl_bitmap_and_ladder_parity}.py \
  tests/unit/test_{reconstruct_reth_burn_executable_quotes,merge_reth_burn_bribe_traces}.py \
  tests/unit/test_{refresh_reth_burn_campaign_analytics,reth_burn_forward_campaign}.py \
  tests/unit/test_collect_reth_burn_{bribe_traces,panel}.py
```

另以本机仅保留 `panel.json`、缺少原始 `rpc/` 的样本运行
`reconstruct_reth_burn_executable_quotes --offline-receipts-only`。
按预期退出 2，未创建输出目录，见 `receipt-negative.log`。

## 下一步

在原采集范围内取得完整的前向面板、原始请求与响应、运行日志和原账本的只读核验结果，
再检查连续覆盖、七天跨度及高费 trace。另需用有时间与区块绑定的同池同量可执行报价配对真实成交。
冻结模型后，保留独立的未来评估窗口，补齐持有、补库、失败和机会成本，再评估净收益及下行风险。
当前没有支持采购、部署或资金操作的证据。
