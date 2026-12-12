# 研究台端到端升级、Base CL 标定、现货实验与统计估计量核验

北京时间 2026-12-12。本轮完成四项研究与工程升级：研究台端到端接线与控制台视图（离线）、
Base Aerodrome CL 修正后免费只读精确度标定（单次 43 次免费 HTTP 200 读取，USD 0，全量原始字节
已离线回放复算）、Base 自主现货可执行入/退报价与 GMGN 消融升级（离线），以及 Research Desk
确定性统计估计量（配对聚类置信区间、DSR 与 CSCV PBO，离线）。全程未触碰任何生产或付费 RPC
预算账本，USD 0，未签名、未广播、未发 bundle。所有产物与 API 响应恒定保持
`execution_eligible: false` 与 `edge_claim: "not_supported"`，不含任何盈利、晋级或执行结论。

## 为什么做这一轮

12 月 9 日[报价模型与研究台](QUOTE_MODEL_AND_RESEARCH_DESK_20261209.md)落地了研究台基础四件套
（`trial_ledger` / `input_manifest` / `plan_registry` / `review_package`）与 `quote_error`、
`block_snapshot`，但当时的业务主链尚未接线：

1. `src/` 下零处调用 `oasis_agent.research`，现货实验与 Base 留存多链研究都还没有产出三层
   输入清单、写入试验账本/计划注册表或组装可独立重算的评审包。
2. 缺少写入试验账本与计划注册表的正常 CLI 入口，也缺少统一只读加载与交叉核验层。
3. `quote_error.screen` 与 `block_snapshot.SnapshotChain` 尚未接入 `multichain_shadow.py`。
4. 控制台 `tab-research` 仍为空加载函数，未暴露只读的研究台核验视图。

## 交付与改动路径

| 交付 | 路径 | 说明 |
| --- | --- | --- |
| 研究台只读加载与原子记账 | `src/oasis_agent/research/desk.py` | 保持 `oasis_agent.research` 策略无关边界（静态导入图已扩至 6 模块）；校验 `trial_ledger.jsonl` / `plan_registry.jsonl` / 可选 `multiple_testing_stats.json` / `packages/*.json` 交叉一致性 |
| 确定性统计估计量与门禁接入 | `src/oasis_agent/research/statistics.py`、`src/oasis_agent/research/trial_ledger.py`、`scripts/check_trial_ledger.py` | 实现全整数输出的 `paired_cluster_ci`（SplitMix64 确定性聚类 bootstrap）、Bailey & López de Prado `deflated_sharpe_ratio` 与精确 CSCV `probability_of_backtest_overfitting`；无统计输入时保持 `not_estimable` 向后兼容，低报 `n_trials` 或未注册门槛均 fail-closed |
| 计划注册与试验记账 CLI | `scripts/bind_research_plan.py`、`scripts/record_trial.py` | 从规范 JSON 字节现算摘要，禁止手传哈希与浮点数；原子先绑定计划后写入账本 |
| 多跳误差筛选与快照链接线 | `src/oasis_agent/fastpath/quote_error.py`、`src/oasis_agent/fastpath/multichain_shadow.py` | 新增 `load_error_table` / `screen_route`（多跳保守累加界，未注册仍 `not_estimable`）；新增 `read_state_with_coverage` 与 `HeadSnapshotTracker`（接入 `BlockIdentity` / `SnapshotCoverage` / `SnapshotChain` 重组失效清理挂起候选） |
| Base CL 修正后只读标定探针 | `scripts/probe_base_cl_quote_exactness.py`、`docs/verification/fixtures/base_cl_quote_exactness_20261212.json`、`docs/verification/fixtures/probe_bsc_backrun_longtail.py` | 双源固定区块逐池读取 `fee()`/`getFee()` 并与官方 Quoter 逐 wei 对账，支持 `--replay-dir` 离线逐字节复算；同步补齐历史探针的 `VenueFeeSpec` 声明 |
| 现货实验升级与研究台桥接 | `src/oasis_agent/launch/spot_experiment.py`、`src/oasis_agent/launch/spot_research_package.py`、`scripts/package_spot_review.py` | 新增 `summarize_executable_book`（入/退成本、未闭仓与缺报价退出归零压力情景）与 `baseline_without_gmgn`/`run_gmgn_ablation`（GMGN 跨源分歧消融）；复用 `spot_plan.accept_plan` 与 `raw/<sha256>.json` 产出评审包并如实记录退出报价缺口 |
| Base 留存研究 -> 研究台桥接 | `src/oasis_agent/fastpath/shadow_review_package.py`、`scripts/run_research_desk_iteration1.py` | 打包 `l2_quote_corpus_20261203.json`、`l2_model_error_bound_20261203.json`、`l2_state_audit_20261209.json` 与可选 Spot 运行；如实保持 `close.status = "unresolved"` 与 `verdict = "refused"` |
| 控制台只读研究台 API 与前端 | `src/oasis_agent/server/{config,routers_research,console_contract}.py`、`src/oasis_agent/server/static/{research-desk.js,index.html,console.js}` | 新增可选 `databases.research_desk`、`GET /api/v1/research/desk`、`GET /api/v1/research/desk/packages/{package_id}`（有界读线程、防路径穿越、缺/损/满载 fail-closed 并清除旧界面，支持展示 `not_estimable` 与 `estimated` DSR/PBO/聚类 CI） |
| 回归与边界测试 | `tests/unit/{test_research_desk,test_research_statistics,test_spot_research_package,test_shadow_research_package,test_server_research_desk,test_probe_base_cl_quote_exactness}.py` 及 `test_research_package_boundaries.py`、`test_spot_experiment.py`、`test_quote_ground_truth.py`、`test_multichain_shadow_funnel.py` | 覆盖全部六类拒绝语义、DSR/PBO/聚类 CI 解析校验、Base CL 离线回放、Spot 可执行账本/GMGN 消融、API/配置边界与 Node.js 前端行为测试（+32 项测试） |

## Iteration 1 实跑与拒绝语义核验

在隔离临时目录离线运行 `scripts.run_research_desk_iteration1`（针对仓库内已提交的 Base 保留夹具），
随后用独立的 `scripts.verify_research_package --raw-root ... --code-root .` 与 `scripts.check_trial_ledger`
逐字节复算，结果如下：

- `scripts.run_research_desk_iteration1`：退出码 **3（blocked）**，`integrity = "verified_with_blocked"`，
  `trials_total = 1`，`bindings_total = 1`，`packages_summary = {verified: 0, blocked: 1, refused: 0}`，
  `gate_status = "not_estimable"`，`execution_eligible = false`，
  `snapshot_sha256 = 44206585b3375656a1ae53dcea493bdee89de94d1f2b094331fb267ab376d188`。
- `scripts.verify_research_package`：退出码 **3（blocked）**，`reasons = []`（所有内部摘要、
  3 份内容寻址原始字节与 6 份源码模块全部复算一致），`package_sha256 = 9517fa9397f27cf37be320477b4f1137929c05d0e0874b2f1ba927f5a713b119`，
  `verification_sha256 = 7c9d5bd782b6d581e91f16fb1a3b9df217730be0dfec3bfc2cc1cc6fb001cd37`。
- `scripts.check_trial_ledger`：退出码 **3（blocked）**，`status = "not_estimable"`，
  `independent_final_holdout_windows = 0`，`reasons = ["preregistered_minimum_unset", "estimator_not_implemented"]`，
  `gate_sha256 = b0436f476bf5b7098cae3532b8a5066ec1f339654462fc4d9863d9aee18eddbe`。

六类拒绝语义均已由单元测试覆盖并验证：

| 拒绝类别 | 覆盖入口与验证结果 |
| --- | --- |
| 泄漏窗口 / 重复复用计划 | `spot_research_package` 拒绝异计划（`plan_mismatch`）；窗后绑定产出阻塞包（`plan_bound_after_window_start` / `unresolved`）；`plan_registry` 拒绝同一计划绑定第二个试验（`plan_already_bound`） |
| 漏记或未建模成本 | `quote_error.screen_route` 对未注册场所或未注册 `error_bound_pips` 一律返回 `not_estimable`；`multichain_shadow.scan_outcome` 将未建模费率标为 `unknown_cost`；现货与 Base 评审包均在 `unresolved` 显式列出缺失成本 |
| 错哈希 / 字节篡改 | `verify_review_package` 捕获 `raw_bytes_digest_mismatch` 与 `package_digest_mismatch`；`shadow_review_package` 捕获 `corpus_digest_mismatch`；控制台 API 对损坏账本返回 HTTP 503 `corrupt`，对篡改评审包标为 `integrity = "package_refused"` |
| 未决残差 | `multichain_shadow` 汇总并保留 `sizing_residuals`；Base 留存研究因 14/15 状态不可重建与 0 条 `fee()` 响应保持 `close.status = "unresolved"` 与退出码 3 |
| 未观察直接子块 / 重组失效 | `timely_rate` 与 `survival_rate` 恒为 `not_estimable`；`HeadSnapshotTracker` 在同高哈希冲突时调用 `SnapshotChain.rollback_to` 并清理被取代区块的挂起候选 |
| 部分采集 | 现货中途中断采集生成 `close.status = "open_prefix"`、`verdict = "refused"`（`session_incomplete`），打包与独立复算均退出 3 而非 0 |

## Base Aerodrome CL 修正后免费只读精确度标定

在独立目录 `reports/research/base-cl-exactness-20261212/` 使用新 `RpcBudget` 账本执行一次免费公开
Base 只读采集（PublicNode 主源 + dRPC 独立 Quoter 源，合计 **43 次免费 HTTP 200 请求**：
`main=7, quoter=36`，0 错误，0 次 429，**USD 0**），随后通过 `--replay-dir` 离线零请求回放
原始 wire 生成受追踪夹具 [base_cl_quote_exactness_20261212.json](fixtures/base_cl_quote_exactness_20261212.json)
（`report_sha256 = 4a076e8f6a070aee8da8340cfb5b4260028a5279ca3a64faed3fe16259bd5d01`，
`wire_sha256.main = c074a8132c17a9d8626e1d2902d31851731838434c2bb3a136f6ae10deb1dfeb`，
`wire_sha256.quoter = 3574f684d52de56ee119cccd8daed79bbf217eed3cde833b0f63d849489e0817`）。

- **固定区块**：Base `69254495`（`0xe59f2356a4932665991514002c4e6008d6387b54cb7531357c6a8e5f87bd15ca`，
  `base_fee_wei = 5000200`，双源确认 `two_source_confirmed = true`）。
- **逐池费率核实**：12/12 个 `aerodrome_cl` 池的 `fee()`（`ddca3f43`）全部经双源核对一致（实测含
  `80, 85, 100, 123, 338, 448, 500, 612, 2500, 3000` ppm 动态费率）；6/6 个 `aerodrome_v2` 池通过
  `getFee(pool, false)`（`cc56b2c5`）核对。
- **逐 wei 报价精度与窗口截断边界**：

| 场所 | 已覆盖精确匹配（0 wei） | 跨 tick 精确匹配 | 模型失败（`model_failed`） | `max_abs_delta_pips` | `error_bound_pips` |
| --- | ---: | ---: | ---: | ---: | --- |
| `aerodrome_cl` | **35 / 35** | **27 / 27** | 13（有界 tick 窗口耗尽） | 0 | `null`（`OWNER DECISION`） |
| `uniswap_v3` | **45 / 45** | **26 / 26** | 3（有界 tick 窗口耗尽） | 0 | `null`（`OWNER DECISION`） |
| `aerodrome_v2` | **24 / 24** | — | 0 | 0 | `null`（`OWNER DECISION`） |

- **关键工程发现**：在有界快照窗口（`HALF_WORDS=1, TICKS_PER_SIDE=16`）覆盖范围内的 **104 / 104** 笔
  报价与官方链上 Quoter / `getAmountOut` **逐 wei 零误差**（含 53 笔跨 tick 交易）。其余 16 笔浅池大单
  因 `snapshot_coverage.status = "truncated_ticks"`（`ticks_read = 679 / ticks_expected = 4545`）触发
  `pool math error: insufficient pool liquidity` 而诚实失败，证明修正费率读取后已不存在未解释的静默偏差，
  且有界窗口截断保持可见；所有 `error_bound_pips` 继续留空待 owner 注册。

## Base 现货实验与确定性统计估计量核验

- **Base 自主现货升级**：`spot_experiment.py` 新增 `summarize_executable_book`（区分 `paper_provider_quotes_not_chain_fills`
  证据层级，统计入场跳过原因与最大往返成本、纸面往返隐含摩擦、已实现与未实现盈亏、退出报价缺口 `mark_missed`/`halt_review`，
  并计算未平仓与缺失退出标的归零压力情景）与 `baseline_without_gmgn` / `run_gmgn_ablation`（对照屏蔽 GMGN
  跨源分歧时的 `action` 变化矩阵与前向收益分布）；`spot_research_package.py` 同步将退出报价缺口写入
  `gaps` 与 `unresolved`。
- **Research Desk 确定性统计估计量**：`src/oasis_agent/research/statistics.py` 实现全整数、无浮点、
  无 `random` 模块（纯 64 位整数 SplitMix64 采样）的三类统计估计量：
  1. `paired_cluster_ci`：按显式 `cluster_id` 聚合避免相关样本膨胀，未注册 `min_clusters` 或存在任何
     `unresolved` 聚类即 fail-closed 返回 `not_estimable`；
  2. `deflated_sharpe_ratio`（Bailey & López de Prado 2014）：按偏度、峰度、样本长度与跨试验 Sharpe
     方差修正选择偏差，拒绝在 `n_trials > 1` 缺方差时臆造参数；
  3. `probability_of_backtest_overfitting`（Bailey et al. 2014 精确 CSCV）：基于分区整数充分统计量枚举全部
     $\binom{S}{S/2}$ 组合，输出精确 `pbo_bps`（0..10000）。
  接入 `trial_ledger.multiple_testing_gate`、`scripts/check_trial_ledger.py --stats-input`、
  `desk.py`（可选 `multiple_testing_stats.json`）与 `research-desk.js` 后，仍强制校验
  `stats_input.n_trials >= ledger.trials_total`、可选 `ledger_head_sha256` 绑定与预注册留出窗口下限；
  即使 `status = "estimated"`，仍保持 `execution_eligible: false` 与 `edge_claim: "not_supported"`。

## 全量门禁结果

| 检查 | 退出码 | 结果 |
| --- | --- | --- |
| `make check` | 0 | `compileall` / `ruff check` / `ruff format --check`（**1,022** 文件）/ `mypy src`（**405** 文件）/ `pytest` **7,126 passed + 138 subtests** / `frontend-check`（**10** 个本地 ES 模块）/ 合约 **132 passed** |
| `make security-check` | 0 | `pip_audit` **No known vulnerabilities found**；`bandit -r src scripts -ll` 0 Medium / 0 High（155,144 行）；`check_secrets` 通过 |
| `make rust-check` | 0 | `cargo fmt --check`、`clippy -D warnings`、**32 passed** |
| `make contract-security-check` | 0 | Slither `--fail-low` 通过 |
| `make profit-deployment-check` | 0 | `passed: true` |
| `git diff --check` | 0 | 无空白或冲突标记 |

## 边界与下一安全动作

- **工作区既有策略文档未改动**：`docs/strategies/LONG_TERM_PROFIT_ROADMAP.md` 与
  `docs/strategies/AI_RESEARCH_DESK_EVOLUTION_20261127.md` 保持原样未纳入本轮提交。
- **保留未决的 owner 决策**：`error_bound_pips`、`minimum_independent_holdout_windows` 与
  `min_clusters` 继续保持 `OWNER DECISION` 未擅自注册；所有策略与研究台产物 `execution_eligible` 仍为 `false`。
- **复算命令**：

```sh
.venv/bin/python -m scripts.run_research_desk_iteration1 --out /tmp/oasis-desk-iter1
.venv/bin/python -m scripts.probe_base_cl_quote_exactness \
  --replay-dir reports/research/base-cl-exactness-20261212 \
  --out /tmp/base-cl-replay-verify.json
.venv/bin/python -m pytest \
  tests/unit/test_research_desk.py tests/unit/test_research_statistics.py \
  tests/unit/test_research_package_boundaries.py tests/unit/test_research_trial_ledger.py \
  tests/unit/test_spot_experiment.py tests/unit/test_spot_research_package.py \
  tests/unit/test_shadow_research_package.py tests/unit/test_server_research_desk.py \
  tests/unit/test_probe_base_cl_quote_exactness.py tests/unit/test_multichain_shadow_funnel.py \
  tests/unit/test_quote_ground_truth.py tests/unit/test_console_contract.py -q
```
