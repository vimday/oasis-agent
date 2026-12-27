# Wave 25 · rETH 前向安全日志复核与中断续窗

2026-12-27 UTC。**原锁保留，三池 5 bps 验收仍缺真实样本。** 本轮只读复核了
[Wave 24 现场](RETH_SLOT_FORWARD_WAVE24_20261227.md)。该轮在第 336/360 块遇到同高异哈希。
两笔 Ekubo 买入均有同步收据，预发固定档精确命中 0/2，目标池覆盖 1/3。
档间曲线的 0 和 −2 wei 差额只用于诊断。此轮没有新增 RPC 请求、真实成交、签名或广播。

## 回放如何核验原始记录

此前的中断审计核对安全报告，原安全日志由本机脚本另行复算。现在
[完整回放](../../scripts/replay_reth_forward.py) 和
[中断审计](../../scripts/audit_reth_interrupted_forward.py)
都通过[同一个核验入口](../../scripts/reth_forward_journal.py)检查 v2 日志。

- **原文件与读锁**。[数据库预检](../../src/oasis_agent/evidence/sqlite_snapshot.py)
  约束预算库和安全库的文件类型、链接、回滚格式、旁文件、设备与文件身份。
  SQLite 只读事务保留写锁检查。拒绝 WAL 文件，避免读取时产生旁文件。
- **逐块与重启**。[写入与复核](../../src/oasis_agent/fastpath/reth_guard_journal.py)
  共用配置绑定、顺序、哈希链、游标和状态恢复逻辑。每块核对原始 RPC 片段摘要、
  父块、定价高度、抵押、汇率、销毁交易与兑付、准入、再平衡和虚拟库存。
  各窗的期初、期末、净变化、已实现虚拟损益和相对持有净值变化从同一账本重算。
  中断时还要求最后一条事件是与现场错误相符的硬锁。
- **多窗中断**。若同一安全库在续窗中断，按时间顺序为每个已完成前窗传一次
  `--preceding-window <shadow_report.json>`，最后用 `--shadow` 指定中断窗。
  前窗必须齐全，预留时序、父子关系、计划和日志须一致。输出中的
  `preceding_windows` 只列核验依据，主计数限于末窗。不同原库不能拼接。
  相邻的按时隙轮询块必须相隔 12 秒的正整数倍，允许空时隙。
- **兼容范围**。旧版无安全记录和 v1 继续走各自的历史核验路径。
  v2 无论是否按时隙轮询都需要原库。残留单块准入、独立快照或原库时，
  删除报告上的版本标识无法把它降为无安全记录的旧版。
  复核使用标准命令行的初始库存和风险策略，无法还原的自定义配置会被拒绝。
  本地交叉核对不能证明外部时间、规范链归属或所有证据从未被整体替换。

## 去重范围

- 五个 rETH 采集与重建入口共用[地址校验、流式读取和响应上限](../../src/oasis_agent/rpc/reth_public.py)。
  请求逐次禁用跳转，保留各入口的错误类型、响应大小限制、方法清单、预算预留和首次失败停机规则。
- 四个历史入口共用[等距抽样与区块分层](../../src/oasis_agent/fastpath/reth_burn_sampling.py)。
  [销毁资金来源分析](../../scripts/reth_burn_funding.py)与
  [两跳收据核对](../../scripts/reth_wsteth_receipts.py)共用[存入日志解码](../../scripts/reth_swap_logs.py)。
  采集侧统一构造 [配置与策略](../../scripts/run_reth_burn_live_shadow.py)，
  [库存摘要](../../src/oasis_agent/fastpath/reth_shadow_monitor.py)由采集和核验复用。
- [路线图](../strategies/ETH_L1_MEV_INFRA_AND_NEXT_STEPS_20261223.md)
  移除了已失效的进程操作指令和已完成的接入待办。早期启动与失败证据保留。
  [服务接口说明](../architecture/SERVICE_INTEGRATION_INTERFACES.md)引用控制台读模型的金额字段定义。
  主工作区还修正了[批量结算夹具](../../tests/unit/test_batch_settlement.py)的类型校验。该并行改动不属于前向采集分支。

## 复核结果

| 留存输入 | 程序与退出码 | 结果 |
| --- | --- | --- |
| [Wave 22](RETH_NATURAL_SWAP_FORWARD_20261227.md) | 正式回放 3 | 96 块，缺少三池成交 |
| [Wave 23](RETH_LONG_FORWARD_FIXED_HITS_20261227.md) | 中断审计 0 | 105 块，HTTP 408，未做验收 |
| Wave 24 | 中断审计 0 | 336 条观察和第 337 条冲突锁通过复核 |
| Wave 24 | 正式回放 2 | 拒绝中断窗口，未写出验收报告 |

三份可输出的报告均与原件逐字节一致。复核前后原预算库、安全库、影子报告及安全快照的文件哈希未变。
Wave 24 原安全库文件 SHA-256 为 `104f83ee2b6c5c92ac96e71bbb90cee98ae073c6adddd22ed3408038a2b64bb5`，
中断报告自哈希为 `8a8e1d7121bc61dbf42aa63c0f09d34249be43a820104a88d16c0601833c0168`。
本机模拟传输另行重放 2,101 对请求响应，复现 336 份逐块报价、51 份销毁收据结果和同高冲突。
模拟传输不增加实际样本量。

## 本机离线复现

从项目根目录运行，需要原机留存的现场文件。命令只在新临时目录中写入中断报告。

```sh
set -eu
S=reports/research/reth-natural-wave24-20261227
OUT=$(mktemp -d)
.venv/bin/python -m scripts.audit_reth_interrupted_forward \
  --shadow "$S/forward/shadow_report.json" --expected-blocks 360 \
  --verify-mainnet-headers \
  --expected-direct-plan-sha256 363aba651b3c5f72111c37b58a45a313bc9870649024f80b773b6f40c6a29740 \
  --out "$OUT/verified-interruption.json"
cmp "$OUT/verified-interruption.json" "$S/interrupted.json"
```

## 提交前的工作区验证

基线 `d59d3c36356f13d2d08654941e2a2917af78b183`，当时尚未提交。使用锁定的 Python 3.15.2。
为保留并行工作，完整检查在隔离的源码副本中运行，未复制生产数据或原始账本。
本机日志位于 `reports/research/reth-wave25-journal-20261227/`。
其中 `w25-verified.sha256` 覆盖 62 个相关源码、测试和输入文件，清单文件哈希
`73a409ae9317d6ab70a7a95a0d6a3087f8add59a4b33b07857d4d8095c128e59`。

- 合成回归在修复前分别复现安全库与准入投影缺口、版本降级、摘要不一致和旁文件问题。
  `journal-red.log`、`downgrade-red.log`、`journal-extra-red.log`、
  `budget-sidecar-red.log` 分别失败 22、2、12、4 项，退出 1。
  `transport-red.log` 退出 1，注入允许跳转的模拟客户端时五个入口都跟随了 307。
- 首次 `make check` 退出 2，`check.log` 记录并行改动中的 7 个历史样例共 88 个类型错误。
  期间单独运行类型检查仍有 38 项错误（`fixture-current.log`，退出 1），
  随后更新的 112 个样例全部通过。第一份副本单独运行测试和前端检查退出 0
  （`test-dashboard.log`，9,433 项）。第二次快照预检在批量结算夹具处退出 1
  （`snapshot-final.log`），修正后 110 项相关测试与 1,218 个源文件的严格类型检查通过。
- 直接使用文件路径调用前向回放时，模块搜索路径缺少项目根目录（`interface-examples.log`，退出 1）。
  在项目根目录使用 `python -m scripts.replay_reth_forward` 等模块入口，8 个命令帮助和
  193 项控制台、雷达与接口回归通过
  （`cli-and-api.log`，退出 0）。
- `focus-final.log` 退出 0，855 项聚焦回归通过，包含
  [入账与文件一致性](../../tests/unit/test_reth_slot_journal.py)、
  [中断续窗](../../tests/unit/test_reth_resumed_audit.py)和
  [网络传输边界](../../tests/unit/test_reth_public_rpc.py)。
  `replay-verified.log` 退出 0，实测上述示例、既有窗口结果及预期拒绝。
- `make security-check` 退出 0，锁定依赖、Bandit 和仓库密钥检查无发现
  （`security-final.log`）。`make contract-security-check` 退出 0，
  Slither 检查 115 份合约，94 个检测器无发现（`check-final.log`）。
- 最终 `make check` 退出 0（`check-final.log`）。9,440 项 Python 测试、138 个子测试、
  Foundry 205 + 22 项测试全部通过，前端链接 13 个模块。另在当前工作树执行
  `make lint format typecheck frontend-check` 退出 0（`working-tree-final.log`），
  1,331 个 Python 文件均通过检查。并行新增的 7 项 JSON 数组测试另行通过。
- `offline-producer-final.log` 记录模拟传输结果，退出 0。文档检查曾因并行添加的
  严格类型检查记录尚未落盘而退出 1（`docs-2.log`）。文件补齐后 296 个本地链接、
  3 个锚点、文档中的数值和示例、相关未跟踪文件空白检查及 `git diff --check` 均通过。

## 独立分支核验

从 `d59d3c3` 单独建立 `codex/reth-forward-wave25`。三笔代码提交共 59 个文件，
与上面的 62 项工作区清单范围不同。剔除三份并行修改的测试和两份基线已有的测试，
补齐合成块头所需的 RLP 编解码模块及边界测试。未引入其他实验、生产配置、
密钥扫描例外或现场证据文件。

| 提交 | 内容 | 离线测试 |
| --- | --- | --- |
| `4a94848` | 历史采集的响应上限、抽样及交换日志解码 | 176 项通过 |
| `a2c902e` | 核对 v4 向左跨 tick 边界，固定 32 档计划 | 258 项通过 |
| `0bd7dd2` | 三池自然成交、同步收据、按时隙采集与安全日志复核 | 849 项专项和 343 项接口与报价测试通过 |

各组测试存在交集，数量不能累加。分支上的 Wave 22 至 24 离线结果与原件逐字节一致，
完整回放仍以退出码 2 拒绝 Wave 24。预算库、安全库、影子报告和安全快照的文件哈希均未改变。

分支日志保存在前述目录的 `publish/` 下。`make contract-security-check`、
`make security-check` 与 `make check` 均退出 0。Slither 无发现，锁定依赖、
Bandit 和密钥检查通过。Foundry 通过 205 + 22 项，Python 通过 9,016 项及 138 个子测试，
前端通过 12 个本地模块链接检查。基线脚本 `capture_live_recovery.py:997` 另有 10 条多线程调用 `fork()` 的弃用警告。见 `check.log`、`security.log`、
`focus.log`、`interfaces.log`、`retained.log` 和 `commits-1-2.log`。
文档检查首次把目录链接当作普通文件而退出 1，修正核验脚本后 336 个本地引用、
3 个锚点和 8 个命令行帮助检查通过。

## 下一次观察

保留冲突锁和原账本。在新范围及累计请求预算明确后，先独立核对高度 26,723,052 及父块。
使用新窗口和事前冻结的档位检查三池自然成交，不从已有收据反填数量。
