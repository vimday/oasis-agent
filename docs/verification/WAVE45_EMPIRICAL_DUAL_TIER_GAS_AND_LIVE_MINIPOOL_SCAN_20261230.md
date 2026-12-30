# Wave 45 · PR #12 主干合入、双段实测 Gas（`+51.5k/+44.9k`）7.07 天全量重算、1,024 座主网 Minipool Multicall3 扫描与 12 产物雷达

- 日期：2026-12-30
- 主干合入记录：PR [#12](https://github.com/vimday/oasis-agent/pull/12)（Wave 44，代码 CI [`52716910122`](https://github.com/vimday/oasis-agent/actions/runs/52716910122) 4/4 全绿、PR 检查 8/8 全绿）已合入 `origin/main`（合并提交 `6ce9403`）。
- 本轮分支：`wave45/empirical-dual-tier-gas-and-live-minipool-scanner`（基于合并后的 `origin/main` `6ce9403`；未改动本地主工作区并行未提交变更）
- 核心代码提交：
  - `8b655f5` — `feat(reth): upgrade minipool batch scheduler to Wave 44 Osaka dual-tier gas curve and PBS drill profile loader`
  - `1440950` — `feat(reth): recalibrate inflow backtest to Wave 44 dual-tier minipool gas model and auto-ingest PBS benchmark`
  - `c15aa9f` — `feat(reth,radar): add live Mainnet active minipool scanner, 12th radar artifact, and dual-tier inflow gas support`
- GitHub Actions CI：[`52761212332`](https://github.com/vimday/oasis-agent/actions/runs/52761212332)（`c15aa9f`，**首次推送 4/4 全绿**，连续 **19 个 Wave 27–45 全绿通关**：`Rust fastpath kernel` `1m9s`、`Solidity hook` `1m48s`、`Profit-engine deployment confinement` `2m9s`、`Python safety and accounting` `14m34s`）
- 权限与资金边界：**`execution_eligible: false`、`release_permitted: false`、`promotion_evaluated: false`、`counts_toward_direct_5bps_gate: false`**。本轮未部署合约、未签名广播主网交易、未产生付费 RPC 支出（`rpc_cost_usd_micros = 0`），原直连三池静态 **5 bps** 验收门禁严格未变。

## 1. 工程升级清单（三路零冲突并行交付）

### A. `k = 0..8` 调度器双段实测 Gas 模型与 PBS 演练直连加载器（`8b655f5`）

- [reth_minipool_scheduler.py](../../src/oasis_agent/fastpath/reth_minipool_scheduler.py) 与 [test_reth_minipool_scheduler.py](../../tests/unit/test_reth_minipool_scheduler.py)（**20/20** 通过、**0 跳过**，`mypy --strict` 0 错，零浮点、零 `assert`）：
  - 将默认 minipool 分配 Gas 由旧版乐观平坦 `18,500` 升级为 Wave 44 Osaka Anvil 主网块 `26,742,094` 实测双段模型：`DEFAULT_FIRST_MINIPOOL_DISTRIBUTE_GAS = 51_481`、`DEFAULT_ADDITIONAL_MINIPOOL_DISTRIBUTE_GAS = 44_932`、`DEFAULT_FIRST_MINIPOOL_COLD_OVERHEAD_GAS = 6_549`，并同步 `DEFAULT_WSTETH_0D_GAS = 264_310`。
  - 为 `BatchGasProfile` 新增 `first_minipool_cold_overhead_gas`、`first_minipool_overhead_for_k`、`minipool_batch_gas` 及 fail-closed 类方法 `BatchGasProfile.from_pbs_drill_report` / `gas_profile_from_pbs_drill_report`（严格核验 `report_sha256`、非授权锁及 `minipool_gas_benchmark` 算术闭环），并在 `schedule_minipool_burn_batch(..., gas_profile=...)` 精确生成 `k = 0..5` 的 `0 / 51,481 / 96,413 / 141,345 / 186,277 / 231,209` 累计增量曲线。

### B. 7.07 天流入回测引擎双段 Gas 校准与 PBS 基准自动吸收（`1440950`）

- [backtest_reth_inflow_events.py](../../scripts/backtest_reth_inflow_events.py) 与 [test_backtest_reth_inflow_events.py](../../tests/unit/test_backtest_reth_inflow_events.py)（**72/72** 通过、**0 跳过**，`mypy --strict` 0 错）：
  - 默认值升级至 `147,475 / 192,766 / 264,310`（`0d`）与 `51,481`（首座 `1d`）/ `44,932`（次座及后续边际）；`load_verified_pbs_drill` 现 fail-closed 校验并自动吸收 Wave 44 `minipool_gas_benchmark`（来源标记 `pbs_drill`）。
  - 反事实公式升级为 `0d -> base`、`1d -> base + 1st`、`2d -> base + 1st + additional`，输出 12 键 `gas_model` 并向后兼容验证 Wave 43 旧版 10 键封签报告（半键缺失严格拒绝）。

### C. 只读主网活跃 Minipool Multicall3 扫描器与第 12 类封签雷达产物（`c15aa9f`）

- 新增 [scan_reth_active_minipools.py](../../scripts/scan_reth_active_minipools.py) 与 [test_scan_reth_active_minipools.py](../../tests/unit/test_scan_reth_active_minipools.py)（schema `oasis.reth-active-minipool-scan.v1`，**31/31** 通过、`mypy --strict` 0 错）：
  - 在确认块 `to_block` 上经 `RocketStorage` 动态解析 `RocketMinipoolManager`（`0xe54b8c64…`）与 `RocketDepositPool`（`0xce152942…`），经 `Multicall3.aggregate3` 有界分批读取状态、余额、退款额与协议份额，先预检最坏 RPC 预算并在原 SQLite `RpcBudget` 账本 I/O 前预留、零重试。
  - **关键主网领域纠偏**：严格扣除 `getNodeRefundBalance()` 计算 `distributable_balance_wei = max(0, eth_balance_wei - node_refund_balance_wei)`，仅对 `status == 2`、未终结且 `0 < distributable < 8 ETH` 的 minipool 调用链上 `calculateUserShare(distributable_balance_wei)` 获取精确协议份额；导出 `verify_active_minipool_scan_report` 与 `extract_distributable_minipools` 直连调度器。
- [run_opportunity_radar.py](../../scripts/run_opportunity_radar.py)、[routers_radar.py](../../src/oasis_agent/server/routers_radar.py) 与 [radar.js](../../src/oasis_agent/server/static/radar.js)（**801/801** 雷达/API/前端测试通过，12 模块 0 `innerHTML`）：
  - 兼容旧 10 键与 Wave 45 双段 12 键 `reth_inflow_backtest.gas_model`（含 `pbs_drill` 来源校验）；接入第 12 类可选封签产物 `--reth-minipool-scan-json`（`reth_minipool_scan` + `reth_minipool_scan_sha256`），6 条 `/api/v1/radar/*` 路由在篡改时全量 fail-closed 返回 HTTP `503`。

## 2. Aleph 四项真实以太坊主网实证与两大重大发现（全部 `USD 0`）

### A. Proof 1：7.07 天 997 收据真实双段 Gas 反事实复算（`0 RPC`，自动吸收 Wave 44 Osaka PBS 基准）

- 报告 `reth-inflow-event-backtest-wave45-84runs-dualtier-20261230.{json,md}`（`report_sha256 = e165f484e3b0d0adfbe2e60a31bb5a749fc4d22d6a98f884810af78a81991ba9`，全部 5 项 Gas 参数来源均为 `pbs_drill`：`147,475 / 192,766 / 264,310 / +51,481 / +44,932`）：

| 桶位 | 评估收据数 | Wave 43 旧 `18.5k` 胜率（中位差） | **Wave 45 真实 `+51.5k/+44.9k` 胜率（中位差）** | 实测 BaseFee 节省（wei） | 实测 EffectiveFee 节省（wei） |
| --- | ---: | ---: | ---: | ---: | ---: |
| `0d` | `118` | `106/118` (`89.83%`, `-280,860`) | **`106/118` (`89.83%`, `-280,896`)** | `7,467,333,592,467,273` | `484,452,041,846,955,849` |
| `1d` | `444` | `444/444` (`100.00%`, `-28,706`) | **`210/444` (`47.29%`, `+4,275`)** | `3,609,817,226,369,719` | `8,988,264,144,825,710` |
| `2d` | `143` | `143/143` (`100.00%`, `-53,929`) | **`65/143` (`45.45%`, `+5,484`)** | `1,101,691,307,036,650` | `7,151,129,262,527,022` |
| **`0d-2d` 合计** | **`705`** | `693/705` (`98.29%`, `-60,176`) | **`381/705` (`54.04%`, `-36,223`)** | **`12,178,842,125,873,642`** | **`500,591,435,254,308,581`** |

- **重大量化发现**：剥离 `18.5k` 乐观幻觉后，我们在 `0d` 仍具备压倒性优势（`89.83%`，中位省 `280.9k gas`），但在占比最高的 `1d`（`44.53%`）与 `2d`（`14.34%`）上分别落后主网中位对手 **`+4,275 gas`** 与 **`+5,484 gas`**（对应总执行成本 `198.96k / 243.89k` vs 对手 `~193k / ~236k`），直接锁定了 Wave 46 合约层降 Gas 的精确目标（削减 `~5.5k–8k gas`）。

### B. Proof 2A & 2B：1,024 座真实以太坊主网 Minipool Multicall3 扫描（共 `74` 次免费 RPC，`0/1,024` 失败，`USD 0`）

| 扫描切片 | 确认块 / `baseFee` | 样本数 / 免费 RPC | 活跃未终结质押 | 非零余额数 | **仅退款额排除（`refund_only`）** | 链上静置可分配（`eligible`） | 报告 `report_sha256` |
| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |
| **Scan A**（全网 `0..42,315` 等距 `stride=82`） | `26,743,449` / `0.2794 Gwei` | `512` / `37` | `142` | `131` | **`131 / 131` (`100.00%`)** | **`0`** | `210535ae…` |
| **Scan B**（最新 LEB8 `latest 512`） | `26,743,454` / `0.3032 Gwei` | `512` / `37` | `300` | `292` | **`292 / 292` (`100.00%`)** | **`0`** | `01bdd3d3…` |
| **双切片合计** | `42,315` 总量 / `10,654` 质押 | **`1,024` / `74`** | **`442`** | **`423`** | **`423 / 423` (`100.00%`)** | **`0`** | — |

- **重大领域实证**：两轮独立扫描证明（1）若不扣除 `getNodeRefundBalance()`，朴素余额扫描器将遭遇 **`423/423`（`100.00%`）假阳性**；（2）链上活跃质押 minipool 几乎不存在静置未扫奖励余额（`0/442`，且 `rETH TotalCollateral = 1 wei`），说明占主网 `88.16%` 笔数的 `1d/2d/3d+` 销毁完全由**实时块级 EIP-4895 信标链提款与出块奖励事件**触发，而非轮询静态余额。

### C. Proof 3：Aleph Intel i7-13700 双段 PBS 推导 Rust `k = 0..5` 批量调度基准（`0 RPC`）

- 直接由 Wave 44 封签报告推导 `BatchGasProfile`（`inventory_0d = 147,475`、`ekubo_0d = 192,766`、`wsteth_0d = 264,310`、`first_minipool_cold_overhead = 6,549`、`marginal = 44,932`），在 Aleph i7-13700 编译态 Linux Rust `liboasis_core.so` 上运行 `n = 50` 计时基准：
  - **`min = 1.326 ms`、`p50 = 1.410 ms`、`p95 = 1.516 ms`**；
  - `extra_gas_by_k = [0, 51481, 96413, 141345, 186277, 231209]`（精确复现双段主网实测曲线）。

### D. Proof 4：Wave 45 12 产物机会雷达与 FastAPI 6/6 双重篡改核验（`0 RPC`）

- 雷达输出 `opportunity-radar-wave45-12artifacts-minipool-20261230`（`radar_report_sha256 = 451fbf41e80ae9d1fbaab402fbdb41b66ab10bf4e652d97b21bcf02f3f28104c`，清单扩展至 **`21` 项**含 `reth_minipool_scan_sha256` 与 Wave 45 双段 12 键 `reth_inflow_backtest`）：
  - FastAPI 全部 **6/6** `/api/v1/radar/{summary,catalysts,engines,portfolio,capacity,reth-burn}` 路由实测 HTTP `200`；
  - 篡改 `reth_minipool_scan.scan_summary.excluded_refund_only_count` 与篡改 `reth_inflow_backtest.gas_model.additional_minipool_gas_increment` 两项破坏测试均在全部 **6/6** 路由 fail-closed 返回 HTTP `503`。

## 3. 本地全量与安全验收结果（`c15aa9f`）

| 验收项目 | 结果 |
| --- | --- |
| `make check`（含编译版 Rust 动态库 + Solidity + Ruff + Mypy + Pytest + 前端） | **通过**（Python **10,222** 测试 + **138** 子测试、Foundry **270** 合约测试、Rust **130** 测试、前端 **12** 本地模块，**0 跳过 / 0 失败**，仅保留 10 条既有 `os.fork()` 弃用提示） |
| Wave 45 5 核心 Python 文件 `mypy --strict --explicit-package-bases` | **0 错误** |
| `make contract-security-check`（Slither `--fail-pedantic`） | **0 告警**（115 合约 / 94 检测器） |
| `make security-check`（`pip-audit` + `bandit --ignore-nosec` + `check_secrets`） | **0 漏洞 / 0 问题**（**276,431 LOC**）/ 密钥门禁通过 |
| `make live-deployment-check profit-deployment-check` | **通过**（`execution_eligible: false`） |
| GitHub Actions CI ([`52761212332`](https://github.com/vimday/oasis-agent/actions/runs/52761212332)) | **首次推送 4/4 全绿**（连续 **19 个 Wave 27–45** 全绿） |

## 4. 下一步安全推进建议（Wave 46 · 合约层 `-6k` Gas 突破与块级 EIP-4895 提款事件驱动回测）

1. 待 PR #13 文档 CI 全绿后复核并合入 `main`。
2. **Wave 46 三线推进（严格保持 `execution_eligible: false`、`release_permitted: false` 及原直连 5 bps 门禁隔离）**：
   - **路线 1 — `OasisInventoryBurnExecutor` 合约层 `-5.5k ~ -8k gas` 极速瘦身**：基于 Wave 45 Proof 1 暴露的 `+4,275 gas`（`1d`）/ `+5,484 gas`（`2d`）中位差距，逐项拆解 `OasisInventoryBurnExecutor` 的 storage/reentrancy/dispatch/distributeBalance/burn/coinbase 热路径（EIP-1153 `TSTORE/TLOAD` 瞬态锁、纯汇编 `Packed0/1/2` 极简调用与预计算地址），在 Osaka Anvil 真实主网分叉上将 `0d / 1d / 2d` 压至 `<= 144k / <= 193k / <= 236k`，回灌 7.07 天 997 收据检验 `1d/2d` 胜率跃升幅度；
   - **路线 2 — 块级 EIP-4895 信标链提款 → Rocket Pool Minipool 事件触发探测器**：放弃全网静态轮询，按块监听 `block.withdrawals`（每块最多 16 笔）并与缓存的活跃质押 minipool 索引求交，实测主网连续窗口内 EIP-4895 提款命中活跃 minipool 的频率、单块共现 `k = 1..8` 分布及 `H+0 / H+1` 捕获延迟；
   - **路线 3 — EIP-4895 提款触发 × 双段 Rust `k=0..8` 调度器联动雷达**：将块级提款命中证据与最新瘦身后的实测 Gas 曲线接入只读控制台与结项对比面板。
