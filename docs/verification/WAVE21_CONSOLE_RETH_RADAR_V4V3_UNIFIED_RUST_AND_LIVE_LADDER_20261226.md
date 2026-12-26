# Wave 21 · 控制台 rETH 雷达集成、UniV4+UniV3 双腿执行器、单次 FFI 统一 Rust 块引擎与主网 19 档实时配对实证

2026-12-26。本轮在整合[控制台前后端对齐](CONSOLE_ALIGNMENT_20261226.md)、[安全加固（Bandit 0 / Slither 0）](SECURITY_HARDENING_20261226.md)以及 [Wave 18](RETH_ROUTE_GAS_AND_CAMPAIGN_EVIDENCE_20261226.md)、[Wave 19](RETH_DIRECT_QUOTE_REPLAY_20261226.md)、[Wave 20](RETH_QUOTE_LADDER_COVERAGE_20261226.md) 全部本地工作树并补齐 V3 结算守卫与 CI 兼容性（提交 `885120f`）的基础上，同步推进控制台只读读模型与 rETH MEV 执行/内核研究双线升级（提交 `9cb478c`、`b079606`、`a36e4cd`、`779813b`），并在 Aleph 完成主网只读实测与 Osaka 主网分叉验证。

**研究与权限边界**：全程零私钥、零主网广播、零收费 RPC（全部使用免费公共端点，USD 0），未修改 `PID 17609` 原始 7 天前向采集账本，所有报告均锁定 `execution_eligible: false`、`release_permitted: false`、`promotion_evaluated: false`。主网 19 档实时配对首次达成 3/3 已知直接池成交的 0 wei / -1 wei 冻结曲线精确匹配，但按保守固定档口径（要求三池分别命中固定档）仍维持 `status: "insufficient_evidence"`，维持影子研究、暂不晋级。

## 一、提交清单与双线核心交付

| 提交 | 轨道 | 变更摘要 |
| --- | --- | --- |
| `885120f` | 基线合入 + 安全与 CI 修复 | 合入前后端 55 路由对齐、Bandit `--ignore-nosec` 0 告警、Slither `--fail-pedantic` 0 告警、Wave 18/19/20 rETH 拆单成本与 19 档报价梯队；补齐 `OasisAtomicExecutor` / `OasisBatchCycleExecutor` V3 回调与余额双向结算校验（`keccak256` 增量哈希、拒收未回调/改返回值/退还输入/超发输出，保留 FoT 合法欠发与部分成交）；修复 `scripts/verify_profit_authority_rehearsal.py` AF_UNIX `bind -> chmod 0600 -> listen` 启动竞态。 |
| `9cb478c` | 轨道 A · 控制台 rETH 雷达 | 新增只读 SHA-256 核验端点 `GET /api/v1/radar/reth-burn`（路由总数扩至 56 条，归属 `research` 视图），`scripts/run_opportunity_radar.py` 支持离线摄入 `--reth-dashboard-json` / `--reth-direct-replay-json` / `--reth-split-backtest-json` 并逐份重算自哈希；前端 `radar.js` / `index.html` 在同一 `Promise.all` 快照内校验摘要并展示阶段门禁、19 档配对与拆单节省，校验失败/过期时全量清空旧视图；同步更新 [CONSOLE_READ_MODEL.md](../architecture/CONSOLE_READ_MODEL.md) 与 [SERVICE_INTEGRATION_INTERFACES.md](../architecture/SERVICE_INTEGRATION_INTERFACES.md)。 |
| `b079606` | CI 兼容性修复 | 修复 `src/oasis_agent/commands.py` `_resolve` 在 GitHub Actions `ubuntu-latest` 下因 `.venv/bin/python` 符号链接指向 `/opt/hostedtoolcache` 导致全部 `sys.executable` 子进程失败的问题；保留对 `path_obj.parent` 与 `path_obj.lstat()` 的严格属主/非全局可写检查，同时保持全部非 Python 外部工具的 `{path_obj, path_obj.parent, resolved, resolved.parent}` 严格检查不变。 |
| `a36e4cd` | 轨道 B · 合约降 Gas + V4+V3 双腿 | `OasisAtomicRethBurnExecutor.sol` 保持 7 参构造与既有 4 入口 ABI 不变：移除 `_executeUniV3Leg` 4 处冗余 `_tstore(..., 0)`，将白名单 WETH9 转账改为带自定义错误 `WethTransferFailed()` 的类型化 `weth.transfer`，压缩 `_TSLOT_UNIV3_POOL`/`_TSLOT_UNIV3_LIMIT` 消除重复 `approvedUniV3Pools` 映射读取（Mock 基线热路径 `-879 gas`，叠加 `1 wei` WETH 温哨兵再降 `-17,121 gas`）；新增第 5 入口 `executeAtomicBurnUniV4UniV3Split`（零 Ekubo 腿、`UniV4.unlock -> UniV3.swap -> 单次 rETH.burn`）与第 6 PBS 执行器模式 `--executor atomic_split_univ4_univ3`（运行字节码 `16,253 B`，距 EIP-170 上限余 `8,323 B`）。 |
| `779813b` | 轨道 B · 单次 FFI 统一 Rust 块引擎 | 新增 `crates/oasis-core/src/reth_block.rs` 与 C-ABI 入口 `oasis_evaluate_reth_block_json`（`schema: "oasis.rust-reth-block-eval.v1"`），在单次驻留 FFI 调用内串联硬件位图扫描、含 UniV4 `protocolFee` 与 Wave 18 `route_gas` 的多 tick 批量拆单梯队，以及 6 档实证贿赂与 Wilson 下界胜率 EV 决策；接入 `FastpathBridge.evaluate_reth_block` 与 `reth_shadow_monitor.py`（支持 `parity` 与 `primary` 双模式），全流程纯整数零浮点、跨全部 6 档 `baseFee` 与 Python 达到 `0 wei / 0 bps / 0 tick` 精确一致。 |

## 二、Aleph 真实主网与 Osaka 分叉实测结果

### 1. 首次真实主网 19 档预注册直接池报价梯队实时配对（关闭 Wave 19/20 核心待验项）

在 Aleph 上以免费公共端点 `https://ethereum-rpc.publicnode.com`（与 `PID 17609` 所在 `eth.drpc.org` 账本完全隔离，USD 0）连续采集 80 个主网区块（`26,712,412–26,712,491`），事前锁定标准 19 档计划摘要 `e7401db4c8f7ae5229cc7e4047377159078d85d4b58f81b364f5d89ef4d0daf9`（`--pricing-mode block --v4-orientation eth_reth --bitmap-refresh-blocks 0 --use-rust-kernel --rust-split-mode primary --capture-direct-quotes --direct-quote-sizes-wei standard`）：

- **实时影子采集**：`blocks_observed = 80`，`gaps = 0`，`fault = null`，`requests_used = 333 / 450`，`burns_observed = 9`，`report_sha256 = f8697b7738c4346f70e3f79fa61c658a9c12747822fbb3770342d9da5388cf14`。主网实盘 Rust `primary` 拆单引擎跑完 `80` 次批量 FFI（`400` 路），均耗时 **`509 µs`（`0.509 ms`，最大 `829 µs`）**、`0` 偏差、`79/80` 块拆单胜出。
- **同步原始面板补采**：同一 80 块窗口（`26,712,412–26,712,491`）采集 9/9 张完整收据（`12` 请求，`fault = null`，`panel_sha256 = 512ec9741066a99a8226367441895c93a0fa3110bc9491ba4ef05f2156e28e03`）：`3` 笔 `ekubo_only`、`3` 笔 `inventory_only`、`3` 笔 `multi_venue`。
- **Wave 19/20 离线全字节复核**（`0` 网络请求，`report_sha256 = 43e0b53342a406e4535e2c2a833529e4be039dc70667466ce6e052888fec9575`）：`plan_pin_matched = true`，`panel_burns_in_capture_gaps = 0`，已知直接池成交配对率 **`3 / 3`（`paired_share_of_known_direct_bps = 10000` = 100%）**，`frozen_curve.median_exact_bps = 0/1`（`0 bps`，`pooled_within_threshold = true`）：

| 实盘交易哈希 | 父块 -> 成交块 | 事前报价提前量 | 池 | 成交 rETH (wei) | 事前冻结曲线报价 ETH (wei) | 链上实付 ETH (wei) | 绝对误差 |
| --- | --- | ---: | --- | ---: | ---: | ---: | ---: |
| `0x67f95ac2…` | `26,712,415 -> 26,712,416` | `6.325 s` | Ekubo `0x964a1828…` | `40,478,615,500,504,935` | `47,453,451,141,599,999` | `47,453,451,141,599,999` | **`0 wei`** |
| `0xf6c3104a…` | `26,712,436 -> 26,712,437` | `4.570 s` | Ekubo `0x964a1828…` | `46,939,606,111,883,802` | `55,027,947,695,252,829` | `55,027,947,695,252,829` | **`0 wei`** |
| `0xb5ec0c94…` | `26,712,487 -> 26,712,488` | `4.220 s` | Ekubo `0x964a1828…` | `23,455,098,586,982,014` | `27,496,823,346,884,833` | `27,496,823,346,884,834` | **`-1 wei`** |

- **三池主网活跃 tick 安全深度实测**（前置 25 块试跑 `26,712,381–26,712,405`，`report_sha256 = 840185e9…`，以区块 `26,712,381` 为例）：Ekubo `0x964a1828…` 为 `5.803039 rETH`，UniV4 `0xc1acf514…`（含 `21,480` pips 协议费合成费率）为 `5.478961 rETH`，UniV4 `0xe8cd99d0…`（`625` pips）仅为 **`0.0025158 rETH`**（回答了 Wave 20 关于 `0xe8cd99d0…` 实盘深度的待查项）。

### 2. 加固版 36 轮全量采集刷新与 2,170 笔 Wave 18 整路气耗全量回测（零 RPC）

- **36 轮加固刷新**（`PID 17609` 连续无故障超 `60.5` 小时并推进至 Run `0037`，本份快照覆盖 Run `0001–0036`，`dashboard_sha256 = 5e009636791f8e4584834446acda2b07f05c66cb127988dfc8ddddfc5390ccc0`，`merged_panel_sha256 = 6b77d121…`）：经 Wave 18 逐块原始日志范围、调用树与运行记录严格复核，达成 **`37` 切片 / `35,867` 零断点连续块（`26,675,912–26,711,778`）/ `2,170` 笔 burn（`144.67%`）/ `439` 收据 / `36` 高费 trace（`23` 轻库存）/ `644 / 3,500` 免费请求**，前向事件跨度 `257,628 s`（`2.98` 天 / `7` 天），Phase 1 采集门禁维持 **`3 / 4` PASS**。
- **2,170 笔（`4,205.57 rETH`）Wave 18 `route_gas = 406,678` 全量差分回测**（`report_sha256 = 0c61e9deda22df5fa28e58151e700087312ea598c6ba78faea0f077ac86f9a28`，`--compare-legacy-lp-fee --use-rust-kernel --rust-parity-all`）：含协议费与仅 LP 费共 **`8,672 / 8,672` 路 Rust 与 Python 逐笔 0-wei 一致（`0` 偏差、`0` 回退）**，Rust 均耗时 `246 µs` vs Python `32,202 µs`（**`130.9×`** 加速）；位图多 tick 100% 可行（`2,170 / 2,170`），挽救 **`167` 笔超大单（`4,062.72 rETH` 占总量 `96.60%`）**，`1,208` 笔拆单优于单池（`1,033` 双腿 + `175` 三腿），相对最优单池累计节省 **`1.14556 ETH`**。

### 3. 主网实时块 `26,712,491` Osaka Anvil 头对头验证与统一 Rust 单 FFI 延迟

- **Docker Osaka Anvil 主网分叉头对头（区块 `26,712,491`，PublicNode，`real_state_only: false`，`bribe = 0.01 ETH`）**：
  - `atomic_tri_split`（`20.0013 rETH`、`synthetic_backrun_collateral_wei = 24 ETH`、`report_sha256 = 0ccf8d80…`）：**12/12 不变量全通**，`gas_used = 428,923`，唯一 1 次 `TokensBurned`，三池 `Swap`，净利 `+0.04985 ETH`，`0 wei` 残差。
  - **新增 `atomic_split_univ4_univ3`**（`17.4040 rETH`、`synthetic_backrun_collateral_wei = 21 ETH`、`report_sha256 = 493686e7…`）：**12/12 不变量全通**，**`gas_used = 381,238`**（同块同状态较三腿直接节省 **`-47,685 gas` / `-11.12%`**），唯一 1 次 `TokensBurned`，零 Ekubo 调用，净利 `+0.03419 ETH`，`0 wei` 残差。
- **Aleph Intel i7-13700 统一单 FFI Rust 块引擎基准**（区块 `26,701,700`：4 场所位图扫描 + 5 场所 24-tick 含 `protocolFee` 与 `route_gas` 5 档拆单 + 5 档 6 档实证贿赂/Wilson EV，预热 10 轮后 100 轮端到端 Python↔Rust）：**`p50 = 3.062 ms`、`p95 = 3.262 ms`**，`test_rust_reth_block_parity.py` 5/5 全通过。
- **真实 Aleph 数据端到端接入控制台读模型**：`run_opportunity_radar --mode synthetic` 同步核验并摄入上述三份真实 Aleph 报告（`radar_report_sha256 = 45d3ad8b…`），FastAPI `GET /api/v1/radar/summary` 与 `GET /api/v1/radar/reth-burn` 实测返回 **HTTP 200**，完整回传 `3/4` 阶段门禁、`3/3`（`10,000 bps`）已知直接池配对、`2,170` 笔回测摘要与 `execution_eligible: false` / `release_permitted: false`。

## 三、本机全量门禁与线上 CI

- **本机全量门禁（基线 `779813b`）全部退出 0**：
  - `CARGO_NET_OFFLINE=true make rust-check`：**`81 / 81`** 通过（`fmt`、`clippy -D warnings` 清洁），`cargo build --release --locked` 通过。
  - `make contract-security-check`（Slither `--fail-pedantic`）：**`115` 合约、`94` 检测器、`0 result(s)`**。
  - `make contract-check`（`forge fmt --check`、`forge lint` 0 告警、CI 10k fuzz / 512 invariant）：**`220 / 220`**（`198 + 22`，含 `OasisAtomicRethBurnExecutorTest` `35/35`）通过。
  - `make python-check`（Ruff、mypy、全量 pytest）：**`8,229 passed, 138 subtests passed, 0 failed, 0 skipped`**（保留 10 条既有 `capture_live_recovery.py` 多线程 `os.fork()` 弃用提示）。
  - `make frontend-check`：`12` 个本地 ES 模块链接通过。
  - `make security-check`：`pip-audit` 0 漏洞、`bandit -r src scripts --ignore-nosec`（`203,873` 行、0 跳过、Low/Medium/High 全 **0**）、`scripts.check_secrets` 通过。
  - `make live-deployment-check profit-deployment-check` 与 `git diff --check` 全部通过。
- **历史 CI 失败与线上 4/4 全绿复核**：Wave 17 CI `51819821105` 因 `verify_profit_authority_rehearsal.py` AF_UNIX `bind -> listen` 竞态失败（已在 `885120f` 修复）；`885120f` CI `51900998227` 因 GitHub Actions `ubuntu-latest` `/opt/hostedtoolcache` 权限导致 `commands._resolve` 拒绝 `sys.executable` 失败 6 项（已在 `b079606` 修复）；**Wave 21 提交 `779813b` 对应 GitHub Actions CI `51904706640` 已达成 `4 / 4` 全绿**（`Rust fastpath kernel` `59s`、`Solidity hook` `2m11s`、`Python safety and accounting` `11m24s`、`Profit-engine deployment confinement` `1m21s`）。
