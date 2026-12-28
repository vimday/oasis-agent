# Wave 26 · rETH 报价发布时间与长窗口恢复

2026-12-28 UTC。**三池真实成交 5 bps 验收仍缺样本。** 本轮沿用
[Wave 24](RETH_SLOT_FORWARD_WAVE24_20261227.md) 的 32 档计划，
在 [Wave 25](RETH_FORWARD_JOURNAL_WAVE25_20261227.md) 的原库核验基础上收紧计时和续窗规则。
未新增链上请求、成交、签名或广播。原安全锁、两份冲突头和预算记录均保留。

## 真实留存数据

[中断审计](../../scripts/audit_reth_interrupted_forward.py)继续列出原流的全部观察。
遇到同高异哈希时，另在 `undisputed` 中排除末高度、涉及它的父子对和该高度的成交。
该前缀只表明两份响应未在这些高度出现已知分歧，不能证明规范链归属。
表中分母为各自窗口内相邻的父子块对数。单个区块没有这样的机会，比例为未知。

| 留存输入 | 块数 | 三池均及时的父子对 | 最短计算提前量 | 按发布上界计算的最短提前量 | 计算至上界最长间隔 |
| --- | ---: | ---: | ---: | ---: | ---: |
| [Wave 22](RETH_NATURAL_SWAP_FORWARD_20261227.md) | 96 | 95/95 | 1,794 ms | 1,789 ms | 104 ms |
| [Wave 23](RETH_LONG_FORWARD_FIXED_HITS_20261227.md) · HTTP 408 | 105 | 104/104 | 1,637 ms | 1,632 ms | 40 ms |
| Wave 24 · 原观察 | 336 | 335/335 | 2,200 ms | 2,177 ms | 98 ms |
| Wave 24 · 截至 26,723,051 | 335 | 334/334 | 2,200 ms | 2,177 ms | 98 ms |

最后两行来自同一份记录，不能相加。冲突前 334 个父块的逐池报价和自然成交如下。
每档只计同时通过报价深度与时间检查的父块。成交按目标池的 ETH 买入 rETH 事件计。

| 池 | 每个父块可报档数 | 及时报价总数 | 买入 | 精确命中 |
| --- | ---: | ---: | ---: | ---: |
| Ekubo | 30/32 | 10,020 | 2 | 0/2 |
| v4 `c1acf514` | 28/32 | 9,352 | 0 | 未知 |
| v4 `e8cd99d0` | 26/32 | 8,684 | 0 | 未知 |

收据序号 625、728 对应的两笔买入均在冲突前，均为 `amount_not_preissued`。
同期 51 笔销毁的 rETH 数量按 wei 去重仍有 51 个，从第二笔起直接复用本窗内先前的销毁量，精确命中为 0/50。
销毁和目标池买入有重叠，不能合计成 53 个样本。档间价格、其他交易路径及模拟传输都不计入验收。

## 发布与配对

- [同步回放](../../scripts/replay_reth_forward.py)用原预算库内首个跟随父块报价写入的
  `eth_getLogs` 预留时间作为本机发布上界。生成时间不得晚于该上界。生成已迟记为
  `late_quote`，计算及时但上界达到或越过子块时间记为 `publication_unconfirmed`。
  这是本地时序证据，真实发布时刻与外部时钟均未经独立核验。
- [直接成交](../../scripts/replay_reth_direct_quotes.py)、
  [自然成交和单腿诊断](../../scripts/reth_natural_gate.py)及
  [误差复算](../../scripts/reth_forward_gate.py)沿用同一时间边界。
  缺少上界的旧式独立回放保留原有时间口径。同步回放必须核到原库。
- [报价覆盖](../../scripts/reth_forward_availability.py)将 `--minimum-timely-bps` 的分子
  限定为发布及时且每池至少有一档有效固定报价的父子对，相邻跨窗对只算一次。
  `quoted_before_child` 单列时序，`all_pools_quoted_before_child` 用于及时率。
  [固定档命中](../../scripts/reth_hit_coverage.py)仍要求同池、同方向、事前固定数量逐 wei 相等。
  每池至少一笔，逐池和合并的绝对误差中位数都要 ≤ 5 bps，适用观察不得漏配。
- 完整回放和中断审计都检查相邻窗口的起止时间和请求间隔。v2 逐块准入时间按整秒
  落在本块最后一次请求预留和下次轮询之间，末块无后续请求时使用报告结束时间。

## 长窗口与异常退出

[采集器](../../scripts/run_reth_burn_live_shadow.py)只缓存追加的区块和请求行，逐次重算中间快照摘要，
标记 `in_progress`。末块用原始数据独立生成终态，不再重复写一份中间快照。
先替换安全快照，再替换主报告。正常终态每次替换前复查两处 STOP。
两个文件分别原子替换，读端仍须核对二者和原库。写盘失败锁停，仅尝试在本地保留拒绝结果。
持续写盘失败会抛错。已有 HTTP 故障不会被后续报告写入失败覆盖。

新同步窗口把预定块数和原始请求条目一并绑定到[逐块安全证据](../../scripts/reth_forward_journal.py)。
窗口之间可以有不同的预定长度。旧库按原摘要格式复核，不能追溯增加这项保证。
异常退出可能在原安全库目录留下 `.forward-window-pending`。保留标记和原件，禁止从此处续采。
中间快照只能用于诊断。启动时先检查标记，获得原库独占锁后再独占创建，完成终态写入后才清理。

**合成计时**。Darwin 27.2.0 arm64，CPython 3.15.2。用 4 块、32 档的合成位图采集，
在内存中重复区块、评估与请求元数据至 360 块，约 24.8 MB。用 `perf_counter_ns` 从报告组装
到双文件同步写盘及替换完成，每组 6 次弃首，取其余 5 次中位数。前缀缓存预热后每次重编码
1 块和 7 条请求，耗时由 255.183 ms 降为 21.309 ms。核对标准封印字节的时间、RPC、
报价计算和样本构造均在计时外。该结果只衡量中间快照，不代表真实链路延迟。

## 离线复现

需要原机的完整留存目录。命令只写新临时目录，未决冲突不会被自动选边。

```sh
set -eu
S=reports/research/reth-natural-wave24-20261227
OUT=$(mktemp -d)
.venv/bin/python -m scripts.audit_reth_interrupted_forward \
  --shadow "$S/forward/shadow_report.json" --expected-blocks 360 \
  --verify-mainnet-headers \
  --expected-direct-plan-sha256 363aba651b3c5f72111c37b58a45a313bc9870649024f80b773b6f40c6a29740 \
  --out "$OUT/audit.json"
```

中断报告自哈希为 `9df36663956b9a32494190bd0c8dffdfcfa6eb62e7be7b8944f08b157bcdbbf0`。
新增字段改变了报告摘要，旧报告原样保留。Wave 22 正式回放退出 3，Wave 23、24 中断审计均退出 0，
Wave 24 正式回放退出 2 且未写出验收文件。独立重跑三份可输出结果逐字节相同。
原预算库、安全库、影子报告和安全快照前后哈希未变。模拟传输使用 2,101 对留存请求响应，
复现 336 份报价、51 份销毁收据结果及同高冲突。

## 验证与后续

基线 `a75419a`，本轮代码提交 `903929f`。在独立工作树内使用锁定的 Python 3.15.2。
本机检查日志保存在忽略目录 `reports/research/reth-wave26-publication-20261228/`。

- [计时和报价](../../tests/unit/test_reth_publication_coverage.py)修复前 7 项失败，
  [冲突前缀](../../tests/unit/test_reth_conflict_audit.py)、
  [HTTP 中断](../../tests/unit/test_reth_interrupted_audit.py)及提前量新增断言先有 7 项失败，
  [快照缩短与续采](../../tests/unit/test_reth_forward_checkpoint.py)先有 3 项失败。
  三次均退出 1，见 `coverage-red.log`、`prefix-red.log`、`shortened-red.log`。
  首次 lint 因测试文件行长退出 2，见 `lint.log`。修正后连同
  [逐窗口准入](../../tests/unit/test_reth_window_timing.py)和
  [时间边界](../../tests/unit/test_reth_publication_gate.py)重新验证。
- 日志 `proof.log`、`producer-end.log`、`quantity.log` 和 `bench.log`
  分别记录留存回放、模拟传输、数量复核和合成计时。
- 代码提交覆盖 9 个脚本和 6 个测试文件，见上文链接。
  `.venv/bin/python -m pytest -o addopts='' -q tests/unit/test_reth_*.py --tb=short`
  通过 1,102 项（`reth-end.log`）。主工作区对同一组改动另测 82 项，均通过（`main-tests.log`）。
  两份文档中 274 个本地引用、1 个锚点、三个命令行帮助、示例和表格读数核对通过（`docs.log`）。
- `make lint format typecheck` 和 15 个改动 Python 文件的严格 mypy 检查均退出 0。
  `make security-check` 和 `make contract-security-check` 均退出 0。
  见 `lint3.log`、`security-end.log`、`check.log`。
- 首轮 `make check` 退出 0，合约 205 + 22 项、Python 9,057 项及 138 个子测试通过，
  前端链接 12 个本地模块。`capture_live_recovery.py:997` 保留 10 条多线程 `fork()` 弃用警告。
  此轮启动时尚未补齐异常退出保护。提交版本的全量复测另记在 `check-end.log`。

后续需在明确的新观察范围和累计请求预算内，先独立核对 26,723,052 及其父块。
保留冲突锁，不拼接旧窗口。只有在成交前可见的数量依据才能用于下一次预先固定档位，
再用全新连续窗口检验三池真实成交。
