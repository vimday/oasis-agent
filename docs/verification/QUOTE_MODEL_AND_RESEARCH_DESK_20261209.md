# 报价模型可信化与研究台可复算基础设施

北京时间 2026-12-09。本轮全部离线：只用仓库内保留证据与 `reports/research/` 留存文件，未发出任何
RPC 请求，未触碰任何账本，USD 0，未签名、未广播、未发 bundle。`execution_eligible` 仍为 `false`。
本记录只覆盖工程正确性与可复算性，不含任何收益、晋级或执行结论。

## 为什么做这一轮

12 月 3 日的[费率溯源](L2_BACKRUN_FEE_RECONCILIATION_20261203.md)与
[Base CL 复扫](BACKRUN_TRADABILITY_BASE_CL_20261203.md)把免费层 backrun 判为不可执行并暂停，
同时暴露两个**工程**问题：

1. 扫描器的 V3/CL 报价模型系统性乐观 0.5–2%，根因是报价近似；文档给出的修复（逐候选
   `eth_call quoteExactInputSingle`）需要提高 RPC 账本预算，属 OWNER DECISION，本轮不做。
2. 产生这批证据的扫描器逻辑位于 `docs/verification/fixtures/run_multichain_block_shadow.py`，
   不在 `make check` 门禁内（门禁只覆盖 `src tests scripts`），测试靠 `syspath_prepend` 导入。
   费率单位类缺陷（V2 `getFee` 基点当 ppm、Slipstream 用 tickSpacing 默认费率）因此只能事后发现。

同时未跟踪的研究台演进提案（`docs/strategies/AI_RESEARCH_DESK_EVOLUTION_20261127.md`，本轮不提交）
要求研究产物可被第三方从头复算，而跨实验试验账本、类型化输入清单、评审包与独立复算都缺失。

## 交付与改动路径

| 交付 | 路径 | 状态 |
| --- | --- | --- |
| 费率/报价器类型化注册表 | `src/oasis_agent/fastpath/venue_fees.py` | 新增 |
| 扫描器迁入受门禁模块 | `src/oasis_agent/fastpath/multichain_shadow.py` | 新增 |
| 原 fixture 改为薄调用脚本 | `docs/verification/fixtures/run_multichain_block_shadow.py` | 改写 |
| 报价误差筛选 | `src/oasis_agent/fastpath/quote_error.py` | 新增 |
| 语料与误差表构建 | `scripts/build_quote_ground_truth.py` | 新增 |
| 报价真值语料 | `docs/verification/fixtures/l2_quote_corpus_20261203.json` | 新增（22 行） |
| 实测误差表 | `docs/verification/fixtures/l2_model_error_bound_20261203.json` | 新增 |
| 块身份、覆盖与重组失效 | `src/oasis_agent/fastpath/block_snapshot.py` | 新增 |
| 快照身份与覆盖接线 | `src/oasis_agent/fastpath/incremental_scanner.py`、`multihop_replay.py` | 修改 |
| 研究台四件套 | `src/oasis_agent/research/{trial_ledger,input_manifest,plan_registry,review_package}.py` | 新增 |
| 研究台 CLI | `scripts/{check_trial_ledger,build_review_package,verify_research_package}.py` | 新增 |
| 金额求解器差分真值 | `tests/unit/test_fastpath_differential.py` | 扩展（+4 测试） |
| 保留件报价一致性审计 | `scripts/audit_retained_quote_exactness.py` | 新增（含 3 项 lane 测试） |
| 审计报告 | `docs/verification/fixtures/l2_state_audit_20261209.json` | 新增 |

### 费率来源不再靠推断

`VenueFeeSpec` 显式声明 `fee_source` 与单位，`decode_venue_fee` 对非调用来源一律拒绝。
`price_calls` 与 `read_state` 共用 `_fee_call`，发出的调用与解码的字不会漂移。声明了动态来源
却缺少其调用结果时读取直接失败，不会退回发现期默认值。手工构造的 per-pool 费率池
（`aerodrome_cl`、`aerodrome_v2`）若未声明来源，现在拒绝而不是按默认费率计价——这会影响
`probe_bsc_backrun_longtail.py` 这类手工构造 `Spec` 的保留脚本，属有意的 fail-closed 变更。

### 候选漏斗与拓扑/经济分离

每个候选带 `disposition`（`quoted` / `unknown_cost` / `truncated_by_cap` /
`not_attempted_budget` / `expired_state`）与 `verification`（本轮全为 `model_only`）。
summary 新增 `funnel`：候选总数、记录数、被上限丢弃数、各处置计数、sizing 残差数、
按资产的未决净额上界、未定价锚点、拓扑组数、被预算截断的竞争检查数、过期状态头数。
无法定价的稳定锚点不再扫描，也不再把未知写成 0；它出现在 `unpriced_anchors`。
候选行新增旋转规范的 `topology_key`，同一拓扑的不同经济结果保持为不同候选。

### 报价真值语料与误差界

语料来自保留的 quoter 捕获与整环状态覆盖模拟，共 22 行（19 行 quoter、3 行整环模拟，
其中 2 行只有 quoter 真值、无模型对照）。两份重放审计日志的计数器一并收录：
Aerodrome V2 28 跳、Uniswap V3 39 跳、Aerodrome CL 13 跳，与 12 月 3 日记录一致。

**每类误差界均为 `OWNER DECISION`，本轮不注册任何数值。** 实测分布是：Aerodrome V2 28/28 跳在
单位修正后与保留模拟一致；Uniswap V3 39/39 跳一致；Aerodrome CL 13 跳在发现期默认费率下**全部**
不一致，修正 V2 单位也不解释它们，而修正后重新报价的 3 个 CL 跳与模型一致——单个一致样本不足以
界定该类误差。因此 `quote_error.screen` 在未注册误差界时返回 `not_estimable`，绝不退回模型毛额；
零正例时及时率与存续率同样为 `not_estimable`。

### 金额求解器门槛漏报

新增 4 项差分测试：两池反例走原生路径、小图（跨度 ≤ 255）Rust 最优净额等于 Python 参考与穷举、
残差覆盖所有优于已报告最优的金额且上界不低于真值、预算耗尽必报非空残差。
Rust 侧未发现缺陷，`crates/` 未改动。变异测试（残差上界换非合法上界、关闭精确枚举、阈值边界
吞单）三项均被对应测试捕获。

**性质边界（如实记录）：** 跨度 ≤ 255 时走逐整数精确枚举，三方严格相等可证；跨度更大时走预算制
三元搜索，可能报告低于穷举最大值的 best（已实测 282 vs 285、553 vs 554），这正是残差要公开的精度
缺口。若要求任意跨度都逐整数最优，需要在 `size_indexed_cycle` 中加入精确单调反演并重估延迟预算，
属超出本轮范围的设计变更。

### 研究台基础设施

试验账本为 append-only JSONL 哈希链，加载时逐行重算摘要并拒绝重复 `trial_id`。
多重检验门只统计 `final_holdout` 独立窗口数；最小值未注册即拒绝，且 DSR/PBO 估计量本身未实现，
状态恒为 `not_estimable`，不打印任何数字。输入清单分 `raw_bytes` / `decoded` / `assumed` 三层，
未知项以 `null` 与 `unresolved` 保留。评审包固定 `independence = second_implementation_same_repo`、
`independent_time_proof = not_established`，校验脚本从包自身字节重算每个摘要。
边界测试以静态导入图证明 `research` 包不触及 `oasis_agent.execution` / `oasis_agent.live` 及
签名/广播模块，且每个序列化产物 `execution_eligible: false`。

## 检查结果

| 检查 | 退出码 | 结果 |
| --- | --- | --- |
| `make check` | 0 | lint/format（1,005 文件）/mypy（401 文件）/pytest **7,094 passed + 138 subtests**/frontend/合约 **132 passed**（含本轮全部修正后的最终全量门禁） |
| `make rust-check` | 0 | fmt、clippy `-D warnings`、**32 passed** |
| `make contract-security-check` | 0 | slither `--fail-low` 通过 |
| `bandit -r src scripts -ll` | 0 | 0 Medium / 0 High（202 Low） |
| `python -m scripts.check_secrets` | 0 | 通过 |
| `git diff --check` | 0 | 无空白或冲突标记 |
| `make security-check` | **2**（当时） | `pip_audit` 报 `filelock 4.2.12` 的 30 个已知漏洞（修复版本 4.3.0） |

`make security-check` 当时的失败与本轮改动无关：本轮未改动依赖或锁文件，该依赖为锁定的开发依赖。
make 在 `pip_audit` 处停止，因此 bandit 与 secret gate 单独执行并记录在上表。该阻塞已由随后的
[依赖升级](DEPENDENCY_UPGRADE_20261209.md)解决，`make security-check` 现为退出 0。

## 交付后的自查与修正

- 语料构建器里 `source` 的路径兜底是死分支（四份保留捕获都带 `source`），已改为缺失即失败；
  重建后两份夹具字节不变。
- 删除只被测试引用、真实换算并不使用的 `PIPS_PER_BPS` 常量。
- 删除边界测试里重复跑 `tests/unit/test_spot_plan.py` 的子进程用例：`make check` 已覆盖该套件。
- 语料测试原先只检查 `wire_path` 里没有 `http`，等于没检查；改为逐行扫描 URL 是否带
  key/token/secret/auth 片段，以及整行是否出现密钥或鉴权头字样。
- 符号使用面分析未发现其他死代码；`crates/` 未改动；未新增或删除仓库文档。
- **修掉一个真实的并发缺陷。** 全量回归中 `test_base_mixed_snapshot` 以
  `RPC budget clock regressed` 失败：调用方在获取账本写锁**之前**读时钟，两个 worker 交错时，
  后提交者的时钟戳会早于先提交者，被账本的严格回退保护拒绝——这是竞争，不是时钟回滚。
  新增 `RpcBudget.reserve_now`：在重试循环内读时钟，只对回退这一类拒绝重试，配额、策略与准入
  拒绝永不重试，被拒尝试不花费任何额度；`BudgetedPoster` 与迁移后的 `Lane` 改用它。
  原有"时钟回退必须拒绝"的测试保持不变，新增三项测试覆盖重试、不重试配额拒绝、真实回退仍拒绝。

## 未决阻塞与下一安全动作

- **误差界未注册（OWNER DECISION）。** 在 owner 为每个场所类注册 `error_bound_pips` 之前，
  筛选一律 `not_estimable`，本轮不产生任何正例或收益口径。
- **CL 类残差无法用现有保留证据界定。** 已新增
  [audit_retained_quote_exactness.py](../../scripts/audit_retained_quote_exactness.py) 并对 12 月 3 日
  保留件实际运行：重建 53 个池（12 个 CL）后，15 条验证结果中有 14 条因保留调用缺失而无法重建
  状态，缺失的选择器是 `ddca3f43`（池 `fee()`）与 `cc56b2c5`（工厂 `getFee`）。整份 wire 的
  `fee()` 响应数为 **0**——产生它的代码早于逐池费率读取。结论：修正费率来源后的 CL 一致性需要
  一次包含 `fee()` 的新采集，属 RPC 预算决定；语料里 3 条修正后重新报价的 CL 跳仍是唯一的修正后
  CL 证据。报告见 [l2_state_audit_20261209.json](fixtures/l2_state_audit_20261209.json)。
- **逐候选精确报价仍需预算。** `eth_call quoteExactInputSingle` 的账本预算提升属 owner 决定。
- **`filelock` 漏洞。** 需要 owner 批准后经 `pyproject.toml` + `make lock` 升级依赖；本轮不擅自改锁。
- 保留脚本若手工构造 per-pool 费率池而未声明来源，现在会拒绝；重跑前需按注册表补齐声明。

## 复算入口

```sh
.venv/bin/python scripts/build_quote_ground_truth.py \
  --corpus-out docs/verification/fixtures/l2_quote_corpus_20261203.json \
  --table-out docs/verification/fixtures/l2_model_error_bound_20261203.json
.venv/bin/python -m pytest tests/unit/test_quote_ground_truth.py \
  tests/unit/test_venue_fee_registry.py tests/unit/test_multichain_shadow_funnel.py \
  tests/unit/test_block_snapshot.py tests/unit/test_l2_backrun_fee_inputs.py -q
```

语料每行携带 `origin_path` 与 `origin_sha256`；`reports/research/` 未纳入版本控制，缺失时测试只
校验摘要形状而不伪造来源。`corpus_sha256` 见
`docs/verification/fixtures/l2_model_error_bound_20261203.json` 的 `source_corpus_sha256`。
