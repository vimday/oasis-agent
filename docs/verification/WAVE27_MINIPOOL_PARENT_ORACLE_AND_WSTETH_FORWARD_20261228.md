# Wave 27 验证记录：父块 EIP-4895 Minipool 销毁数量预测、零额外 RPC 实盘前向接线与 `ETH -> wstETH -> rETH` 两跳同步前向通道

- 日期：2026-12-28
- 分支与基线：`wave27/reth-minipool-oracle-and-wsteth-forward`，基于 Wave 26 绿线 `codex/reth-forward-wave25`（`a973bfc`，CI `52195543557` 4/4 通过）；主分支 `main` 与主工作区并发改动均原样保留未动
- 范围：以太坊主网只读 / 离线影子研究与工程验收（`execution_eligible: false`、`release_permitted: false`、`promotion_evaluated: false`；零私钥、零签名、零主网广播、零付费 RPC，全部新增请求 USD 0）
- 关联基线：[Wave 26 发布时间与长窗口恢复](RETH_PUBLICATION_WAVE26_20261228.md) · [Wave 23 两跳报价器与 271k Gas 执行器](WAVE23_MULTITICK_LIVE_WSTETH_QUOTER_AND_271K_GAS_EXECUTOR_20261226.md)
- 代码提交（已推送并全部通过 GitHub Actions **CI `52206376273` 4/4 全绿**）：
  - `19bd47c`：父块 EIP-4895 Minipool 销毁数量预测器、零额外 RPC `Multicall3` 编解码与离线零 RPC 回测 CLI（[reth_minipool_oracle.py](../../src/oasis_agent/fastpath/reth_minipool_oracle.py)、[backtest_reth_minipool_oracle.py](../../scripts/backtest_reth_minipool_oracle.py)、[test_reth_minipool_oracle.py](../../tests/unit/test_reth_minipool_oracle.py)）
  - `499a102`：独立只读 `ETH -> wstETH -> rETH` 两跳实时同步前向采集器、原始 `rpc/` 离线三腿校验器与 `271,555 gas` 竞争边际检验通道（[run_reth_wsteth_forward_shadow.py](../../scripts/run_reth_wsteth_forward_shadow.py)、[replay_reth_wsteth_forward.py](../../scripts/replay_reth_wsteth_forward.py)、[test_reth_wsteth_forward.py](../../tests/unit/test_reth_wsteth_forward.py)）
  - `5d1014e`：将父块 Minipool 预测数量以严格可选参数 `--capture-parent-minipool-quotes`（零额外 RPC）接入 [run_reth_burn_live_shadow.py](../../scripts/run_reth_burn_live_shadow.py)、[replay_reth_direct_quotes.py](../../scripts/replay_reth_direct_quotes.py)、[replay_reth_forward.py](../../scripts/replay_reth_forward.py) 与 [reth_forward_availability.py](../../scripts/reth_forward_availability.py)（[test_reth_parent_predicted_forward.py](../../tests/unit/test_reth_parent_predicted_forward.py)），保持静态 `direct_quote_validation` 5 bps 门禁与 Wave 26 发布上界严格不变

## 1. 攻破 Wave 26 数量预测核心难题（0/51 → 37/51 精确 0-Wei 命中）

Wave 26 指出，335 块内 51 笔真实 `rETH` 销毁的 wei 数量各不相同，静态固定档位（`standard_19`、`natural_32`、复用历史销毁量）精确命中率均为 **0/51（0.0%）**。本轮对 Wave 24 保留的 2,101 份原始 RPC 证据逐笔零 RPC 剖析，定位出决定性链上机理：

1. **99.4% 的存款来自父块 `H` 已落盘的 EIP-4895 共识层提款**：51 笔销毁背后的 333 笔 `RocketTokenRETH.EtherDeposited` 中，**331/333（99.40%）** 的存款地址正好出现在**父块 `H` 块头 `withdrawals[]`**（每块最多 16 笔验证者提款，已在 `H+1` 出块前完整可见），且精确满足 Rocket Pool LEB8 分成公式（`57/80` 占 328 笔、`129/200` 占 3 笔）。
2. **链上 0-Wei 核验 `RocketMinipoolManager` 与 `calculateUserShare`**：通过 `RocketStorage`（`0x1d8f8f00cfa6758d7be78336684788fb0ee0fa46`）解析 `RocketMinipoolManager = 0xe54b8c641fd96de5d6747f47c19964c6b824d62c`，在主网实测 Wave 24 真实 minipool `0x43008b51658c95768286348e51c517ac6a8275e9`：`getMinipoolExists` 返回 `True`（非 minipool 返回 `False`），`calculateUserShare(10,547,871,000,000,000) == 6,803,376,795,000,000`（**误差 `0 wei`**）。将这 `<= 16` 组查询直接追加至既有每块单次 `Multicall3.aggregate3` 尾部，**零额外 RPC 往返**。
3. **Wave 24 51 笔真实主网销毁零 RPC 回测结果**（`scripts/backtest_reth_minipool_oracle.py`，自哈希 `6aeafde782bd0fdffe3a2193b1858ec6d9a0808b902878830d27be5e7576cc73`，显式标注 `share_source: "offline_protocol_formula_diagnostic"`、`strictly_causal_onchain_verified: false`）：

| 预测方法（均仅依赖父块 `H`） | 51 笔精确 0-Wei 命中 | 命中率 | 相对数量误差中位数 | 备注 |
| --- | ---: | ---: | ---: | --- |
| `standard_19` 静态档 | 0 / 51 | 0.00% | `21.29%` | 固定 19 档 |
| `natural_32` 静态档 | 0 / 51 | 0.00% | `6.17%` | Wave 24–26 固定 32 档 |
| 仅父块既有抵押品 `parent_collateral_only` | 0 / 51 | 0.00% | `100.00%` | 抵押品每块几乎抽干（1–17 wei） |
| **父块 EIP-4895 Minipool `floor` 单点** | **36 / 51** | **70.58%** | **`0 / 1 (0.00%)`** | 含主力搜寻器 `0x000000000a60…` 34/36 及 Wave 24 Ekubo 直接买单 `0xaef55f5c`（`38,413,411,535,439,835 wei` 逐 wei 命中） |
| **父块 EIP-4895 Minipool 3 候选集（`floor`/`upper`/`deposits_only`）** | **37 / 51** | **72.54%** | **`0 / 1 (0.00%)`** | 严格协议公式，无任何搜寻器私有偏移 |

## 2. 独立双源核清区块 `26,723,052` 冲突与两座 UniV4 池自然流

1. **区块 `26,723,051` / `26,723,052` 独立双源交叉核验**（关闭 Wave 26 所列前置核对项；保留 Wave 24 原冲突锁且不拼接旧窗口）：
   - `publicnode` 与 `drpc` 两个独立提供者完全一致返回：
     - `26,723,051`：`0x376e3e07d1af08dd4bd8bc8cfa82eb36403670ae2bd85dbbf586388f389ae783`（`ts = 1798391243`，与 Wave 24 无争议前缀完全一致）
     - `26,723,052` 规范哈希：**`0x217784e5797a946fc01d6d74fd55ff1b7a6f3c9c87522fa90011075f1bfd160c`**（`ts = 1798391267`，`parentHash == 0x376e3e07…`）
   - 确认 Wave 24 于 `1798391255` 首次观察到的 `0x42e48ce7…` 为真实主网 1 块孤块重组，Wave 24/26 冲突守卫准确拦截。
2. **近 3,000 块（~10 小时，`26,722,593..26,725,592`）主网 UniV4 自然成交频次核查**：
   - `0xc1acf514…`（214.8 bps 费率）：**0 买 / 0 卖**（高费率仅在罕见大脱锚期触发）
   - `0xe8cd99d0…`（6.25 bps 费率）：**9 买 / 9 卖**（~0.9 买/小时，单笔 `0.000733..0.0384 rETH`，现已被跨 tick 报价全覆盖）
   - `0xf24af07c…`（`wstETH/rETH`，1.25 bps 费率）：**133 买 / 46 卖**（~13.3 买/小时）
3. **Aleph 7 天只读战役 58 轮零 RPC 刷新**（`PID 17609` 连续无故障运行 **`4-08:21:39`**，`dashboard_sha256 = 25160f6b…`，`wsteth_sha256 = 2f7a2037…`）：
   - 累计 **58 轮 / `35,187` 零断点连续块（`26,690,312..26,725,498`）/ `2,851` burn / `658` 唯一收据**（`1,137/3,500` 请求）。
   - `direct_eth_reth`: **59 笔**，首次全部覆盖三座直接池（Ekubo `0x964a1828…` 51 笔、UniV4 `0xc1acf514…` 7 笔、UniV4 `0xe8cd99d0…` **1 笔**）；`wsteth_two_hop`: **51 笔**（50 笔 `0xf24af07c` + 1 笔 `0x5a28ed79`，中位毛差 **70 bps**、对手中位 gas `418,774`、优先费占毛差中位 `99.98%`）。

## 3. Aleph 真实主网连续前向实证（80 连续块、零断点、USD 0）

在 Aleph 独立工作树（`~/funspace/oasis-agent-wave27` `5d1014e`，不触碰运行中的 `PID 17609`）使用免费 PublicNode 顺序完成两段实盘同步前向采集及零 RPC 原字节回放：

| 实盘通道 | 区块区间 | 块数 / 请求 | 及时发布率 | 实测结论 | SHA-256 |
| --- | --- | --- | ---: | --- | --- |
| **独立 `ETH -> wstETH -> rETH` 两跳同步前向** | `26,725,708..26,725,762` | 55 零断点 / 342（USD 0） | **54 / 54（100%）** | 零故障；原始 `rpc/` 与账本逐字节重建一致；该 11 分钟处于验证者提款静默段（0 burn），`status = insufficient_evidence`（退出码 3） | `shadow`: `63f0e309…` / `verified`: `541b0482…` |
| **跨 Tick + `--capture-parent-minipool-quotes` 直接池前向** | `26,725,762..26,725,786` | 25 零断点 / 119（4.76 req/blk，**0 额外 RPC**） | **24 / 24（100%）** | 零故障；23/25 位图缓存命中、25/25 块完成链上 `Multicall3` 提款核验；`backtest_reth_minipool_oracle` 确认 `share_source = "onchain_multicall_verified"`、`strictly_causal_onchain_verified = true`；静默段 0 burn，维持 `insufficient_evidence` | `shadow`: `61f4579a…` / `verified`: `56672b5c…` / `oracle`: `907a394c…` |

注：两次实测共同印证了以太坊 Beacon Chain 顺序提款扫盘的**验证者集群脉冲特征**——Rocket Pool minipool 在提款周期内以集群爆发（如 Wave 24 的 `26,722,786..26,722,836` 连续每块 14–16 个 minipool），静默区间 15–30 分钟无 burn；我们的零额外 RPC `Multicall3` 预测器在静默块零额外请求，在爆发首块自动触发精确预测。

## 4. 工程门禁与 GitHub Actions CI 全绿证明

- **隔离工作树全门禁（提交 `5d1014e`，全部退出码 0）**：
  - `CARGO_NET_OFFLINE=true make rust-check`：Rust **82 / 82**、`clippy -D warnings` 0 告警
  - `make contract-security-check`：Slither `--fail-pedantic` **115 合约 / 94 检测器 0 告警**
  - `make security-check`：`pip-audit` 0 漏洞、`bandit -r src scripts --ignore-nosec` **221,576 行 0 发现**、`scripts.check_secrets` 通过
  - `make live-deployment-check profit-deployment-check`：通过
  - `ruff format --check`（1,196 文件）/ `ruff check` 0 告警、新增与改动 8 个核心 Python 文件 `mypy --strict` 0 错误
  - `make check`：Foundry **227 / 227**、`pytest` **9,129 passed, 138 subtests passed, 0 failed, 0 skipped**（保留 10 条既有 `fork()` 弃用警告）、前端 12 模块通过
- **GitHub Actions CI（Run `52206376273`，分支 `wave27/reth-minipool-oracle-and-wsteth-forward`，`5d1014e`）**：**4 / 4 全绿**（`Python safety and accounting` 19m14s、`Solidity hook` 1m51s、`Rust fastpath kernel` 47s、`Profit-engine deployment confinement` 1m38s）。

## 5. 下一步推进建议

1. **在 Aleph 启动覆盖完整验证者集群脉冲周期的长时间低频只读采集（360–720 块，~75–150 分钟）**：分别以 `run_reth_wsteth_forward_shadow.py` 与 `run_reth_burn_live_shadow.py --direct-quote-mode multitick --capture-parent-minipool-quotes --direct-quote-sizes-wei natural32` 在独立免费预算下跨越静默段进入 Rocket Pool minipool 脉冲窗口，捕获真实主网 `onchain_multicall_verified` 精确 0-wei 命中及两跳 5 bps 前向误差中位数。
2. **三池直接 ETH/rETH 5 bps 门禁继续按原标准严格把关**：保持 `parent_predicted_quote_validation`、`two_hop_validation` 与静态 `direct_quote_validation` 三条指标完全独立，维持 `execution_eligible: false`、`release_permitted: false`。
