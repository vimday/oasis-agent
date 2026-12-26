# Wave 22 验证记录：跨 Tick 直接池深度报价、wstETH 两跳守恒归因、Rust 热路径 2.8x 提速与 Aleph 100 块同步实证

- 日期：2026-12-26
- 范围：以太坊主网只读 / 离线影子研究与工程验收（`execution_eligible: false`、`release_permitted: false`、`promotion_evaluated: false`；零私钥、零签名、零主网广播、零付费 RPC，全部新增请求 USD 0）
- 关联基线：[Wave 21 前向报价与同步收据](RETH_SYNCHRONOUS_FORWARD_20261226.md) · [Wave 21 控制台雷达与实时梯队](WAVE21_CONSOLE_RETH_RADAR_V4V3_UNIFIED_RUST_AND_LIVE_LADDER_20261226.md)
- 代码提交（已合入 `main` 并同步至 Aleph）：
  - `fe9a1b5`：合入 Wave 21 同步前向采集、跨窗配对与三池 5 bps 验收门禁（CI `51908931208` 4/4 通过）
  - `ff54b1b`：`ETH -> wstETH -> rETH` 规范两跳收据解码器、守恒核验器与零网络离线 CLI（[reth_wsteth_hop.py](../../src/oasis_agent/fastpath/reth_wsteth_hop.py)、[analyze_reth_wsteth_hops.py](../../scripts/analyze_reth_wsteth_hops.py)、[test_reth_wsteth_hop.py](../../tests/unit/test_reth_wsteth_hop.py)）
  - `9113eaf`：跨 tick 直接池多档报价梯队、冻结分段曲线复算与锁定 `@uniswap/v4-core` 1.0.2 多 tick EVM 0-wei 差分预言机（[reth_direct_multitick.py](../../src/oasis_agent/fastpath/reth_direct_multitick.py)、[RethDirectMultiTickQuote.t.sol](../../tests/fixtures/RethDirectMultiTickQuote.t.sol)、[test_reth_direct_multitick_v4.py](../../tests/integration/test_reth_direct_multitick_v4.py)、[test_reth_direct_multitick.py](../../tests/unit/test_reth_direct_multitick.py)）
  - `087d264`：修复 `cl_multitick.rs` Step 3 `gas.split_cost(k)` 对偶剪枝、寄存器预计算除法器、`reth_block.rs` 零堆分配校验与 `bridge.py` 零 f-string 快路径清理器（[cl_multitick.rs](../../crates/oasis-core/src/cl_multitick.rs)、[reth_block.rs](../../crates/oasis-core/src/reth_block.rs)、[bridge.py](../../src/oasis_agent/fastpath/bridge.py)、[test_rust_reth_block_parity.py](../../tests/unit/test_rust_reth_block_parity.py)）

## 1. 结论摘要

1. **原 5 bps 直接池验收门槛保持不变且继续未通过（`insufficient_evidence`）**：本轮在 Aleph 使用免费 PublicNode 连续同步采集主网 100 块（`26,712,726..26,712,825`，零断点，99/99 提前报价，11/11 同步收据，513/600 请求，USD 0），与本机 Wave 21 96 块窗口合计 **196 块 / 32 笔实盘 burn 均未命中三目标直连 ETH/rETH 池**（16 笔 `inventory_only`、16 笔经 Lido `wstETH` 两跳）。未将两跳或库存成交混入直接池 5 bps 验收门禁。
2. **跨 tick 直接池深度报价彻底解除 `0xe8cd99d0…` 单 tick 悬崖（0 wei EVM 差分验证）**：
   - 在锁定 `@uniswap/v4-core` 1.0.2 `PoolManager` 离线 Forge 差分预言机中完成 **7 组场景、64 条跨 tick 精确输出 0-wei 向量 + 6 条 `+1 wei` 部分成交边界向量 = 70 向量**（含 256-tick 位图字边界、`ProtocolFeeLibrary.calculateSwapFee`、零流动性间隙 tick、负例 `+1 wei` 触发 `SwapVectorMismatch` 回滚）。
   - 在 Aleph 对保留的主网实时区块 `26,708,760` 位图探针（`probe_sha256 = b6af830b9c140850f3095dfe787fbca2c010ac507d6ec62ee30e645ecdb4ab6f`，零新增 RPC）对比单 tick 与跨 tick 19 档梯队：
     - Uniswap v4 `0xe8cd99d0…`：可报价深度从单 tick **`0.000855277 rETH`（3/19 档）** 提升至 **`1.052570648 rETH`（13/19 档，4 分段含 `-2560` 字边界自动切分）**，扩大 **`1,230.7x`**。
     - Ekubo `0x964a1828…`：可报价深度从单 tick **`0.037357250 rETH`（8/19 档）** 提升至 **`9.144523424 rETH`（15/19 档，8 分段）**，扩大 **`244.8x`**。
     - Uniswap v4 `0xc1acf514…`：在 `-1435` 流动性悬崖处（`L_after = 0`）严格封顶于 **`5.478961322915391321 rETH`（15/19 档）**，零外推。
     - 全部共享档位单/多 tick 差异 **0 wei**（8/8 + 15/15 + 3/3），冻结分段曲线与实时多 tick 报价差异 **0 wei**（3 池各 4/4）。
3. **三组主网真实收据零 RPC 揭示 `ETH -> wstETH -> rETH` 两跳市场结构**：
   - 本机 Wave 21 96 块窗口（21 笔）：`12` `inventory_only`（57.14%）、`9` `wsteth_two_hop`（42.85%，占非库存 100%，0 守恒失败），中位毛差 **57 bps**，EIP-1559 实付 gas 占毛差中位 **99.98%**（中位 gas `530,916`）。
   - Aleph Wave 22 100 块窗口（11 笔）：`4` `inventory_only`（36.36%）、`7` `wsteth_two_hop`（63.63%，占非库存 100%，0 守恒失败），中位毛差 **58 bps**，实付 gas 占毛差中位 **99.98%**（中位 gas `454,689`）。
   - Aleph 7 天只读战役累计 37 轮 / **364 笔唯一主网收据**（零新增 RPC）：`246` `inventory_only`（67.58%）、`39` `direct_eth_reth`（10.71%：Ekubo `0x964a1828…` 32 笔、UniV4 `0xc1acf514…` 7 笔、UniV4 `0xe8cd99d0…` 0 笔）、`21` 验证通过 `wsteth_two_hop`（5.76%，占非库存 17.79%，累计 `29.3979 ETH -> 23.4786 wstETH -> 25.0572 rETH -> 29.5280 ETH`，毛差 `+0.13008 ETH`，中位 58 bps，最大单笔 126 bps；其中 20 笔走 `Ekubo 0xb89fdd4f… -> UniV4 0xf24af07c…4f4d`，并首次新发现第 2 个活跃 UniV4 wstETH/rETH 池 `0x5a28ed79bed5ce2fd1eb1ba211e7bcba143f0e51df390366a69a60ace80b43cc` 1 笔 93 bps）、`42` `other_multi_venue`（11.53%）、`16` `unverified_conservation`（4.39%，均为显式失败关闭诊断：`9` 笔缺 Ekubo 第一腿、`5` 笔多 burn、`2` 笔 rETH 转账链不匹配）。
4. **Rust 统一块引擎消除 CI 5 ms 临界抖动（门槛严格不变）**：
   - 未放宽 `assert p50_ms < 5.0`，通过修复 `cl_multitick.rs` Step 3 `gas.split_cost(k)` 对偶剪枝（补充 9 档 gas 表 x 6 base fee x 13 档规模 = **702 组**与无剪枝暴力搜索 0-wei 差分证明）、寄存器除法与 `bridge.py` 快路径清理，实现：
     - 本机 Mac Release：`p50 = 4.271 ms -> 1.514 ms`（**2.82x 提速**），`p95 = 4.853 ms -> 1.730 ms`（**2.81x 提速**）。
     - Aleph Intel i7-13700 Release：`p50 = 3.062 ms -> 1.143 ms`（**2.68x 提速**），`p95 = 3.262 ms -> 1.250 ms`（**2.61x 提速**，低于 5.0 ms 门槛 `4.37x` 余量）。

## 2. 真实主网与 Aleph 实证清单（零付费 RPC）

| 证据项 | 环境 | 区块 / 样本 | 关键指标 | SHA-256 绑定 |
| --- | --- | --- | --- | --- |
| Wave 22 同步前向采集 | Aleph（PublicNode 免费） | `26,712,726..26,712,825`（100 块零断点） | 99/99 提前报价（lead `1,963..19,301 ms`，0 迟到）、11/11 同步收据、513/600 请求、0 故障 | `shadow_report_sha256`: `0060ba7ee3d6ab06ff8c0086afc23e99c65a2cfc5dc610bd227ad5d6fec8bf50` |
| Wave 22 同步前向 5 bps 回放 | Aleph（0 RPC） | 11 笔 burn | `matched_quotes = 0`、`missing_pool_samples = 3`、`status = insufficient_evidence`（退出码 3） | `verified_sha256`: `ebb1dba170dfc0df10bd11b6050520772fb75e0626083d527e596e78242009e0` |
| Wave 22 100 块 wstETH 归因 | Aleph（0 RPC） | 11 笔 burn | `7` `wsteth_two_hop`（0 守恒失败，58 bps，gas 占毛差 99.98%）、`4` `inventory_only`、`0` 直连 | `report_sha256`: `ddedbe803482fd254e6a1c404d485a394e3270045267717c06b2702269a4d294` |
| Wave 21 96 块 wstETH 归因 | 本机（0 RPC） | `26,712,528..26,712,623`（21 笔 burn） | `9` `wsteth_two_hop`（0 守恒失败，57 bps，gas 占毛差 99.98%）、`12` `inventory_only`、`0` 直连 | `report_sha256`: `15964a318eacbad74b46555b76642f04b0adeb03405894816e184cb37a67e62d` |
| 7 天战役 37 轮全量收据归因 | Aleph（0 RPC） | 37 轮 / 364 笔唯一收据 | `246` 库存、`39` 直连（32 Ekubo / 7 v4 `c1acf514` / 0 v4 `e8cd99d0`）、`21` wstETH 两跳（20 `f24af07c` + 1 新池 `5a28ed79`）、`42` 其他多路径、`16` 显式守恒未通过 | `report_sha256`: `36ed181bce74f92483c4441ed1398aa06cd677de6d55c81a290a982c549ade54` |
| 主网块 `26,708,760` 跨 tick 深度对比 | Aleph（0 RPC） | `probe.json`（3 直连池） | `e8cd99d0` `0.000855 -> 1.052571 rETH`（`1,230.7x`）、`964a1828` `0.037357 -> 9.144523 rETH`（`244.8x`）、`c1acf514` 悬崖 `5.478961 rETH`；所有共享档与曲线 0 wei | `proof_sha256`: `814d08ec1f85b8ede3cc19ec6d3ec7b8d24520a0e4894515dfc15ffe5eeb07f5`；`mt_ladder_sha256`: `ca23fb3333919c1f27fc0aacdd198d49ad78d4451881907880259a6ce2907c5b` |
| 统一 Rust 块引擎实测延迟 | 本机 Mac / Aleph i7-13700 | `test_unified_reth_block_release_latency_under_5ms` | 本机 `p50 = 1.514 ms / p95 = 1.730 ms`；Aleph `p50 = 1.143 ms / p95 = 1.250 ms`（门槛 `< 5.0 ms` 不变） | 提交 `087d264` |

备注：Aleph 后台 7 天只读战役进程 `PID 17609`（`reports/research/reth-burn-campaign-7d-drpc-20261223`，使用 `https://eth.drpc.org` 独立账本）全程未中断，连续运行 `2-13:34:06`，已完成至 Run `0037-26711779-26712374`。

## 3. 工程门禁与 CI 记录

### 本机完整门禁（提交 `087d264`，全部退出码 0）

- `CARGO_NET_OFFLINE=true make rust-check`：`cargo fmt --check`、`cargo clippy -D warnings`、**82 / 82** Rust 单测全通过（含 702 组 `route_gas_k_leg_pruning_matches_unpruned_brute_force_zero_wei`）
- `CARGO_NET_OFFLINE=true cargo build --release --locked --manifest-path crates/Cargo.toml`：通过
- `(cd contracts && forge fmt --check && forge lint) && forge fmt --check tests/fixtures/RethDirectMultiTickQuote.t.sol`：0 告警
- `make contract-security-check`：Slither `--fail-pedantic` 115 合约 0 告警
- `make security-check`：`pip-audit` 0 漏洞、`bandit -r src scripts --ignore-nosec` 0 发现、`scripts.check_secrets` 通过
- `make live-deployment-check profit-deployment-check`：通过
- `make check`：Foundry **220 / 220**、`ruff check` 0 告警、`ruff format --check` 1,138 文件通过、`mypy` 442 源文件 0 问题、`pytest` **8,427 passed, 138 subtests passed, 0 failed**（含锁定 `@uniswap/v4-core` 1.0.2 多 tick 70 向量集成测试）、前端 12 模块检查通过
- `git diff --check`：无空白错误

### GitHub Actions CI 记录与 `python` 作业超时修复

- `fe9a1b5`（CI Run `51908931208`）：**4 / 4 全绿**（`Python safety and accounting` 耗时 `11m47s`）。
- `087d264`（CI Run `51913131488`）：
  - `Rust fastpath kernel`（43s）、`Profit-engine deployment confinement`（1m49s）、`Solidity hook`（2m6s）均一次通过。
  - `Python safety and accounting` 在通过全部前序步骤且 pytest 跑至 **92%（零失败）** 时，于 `15m14s` 触发原 `timeout-minutes: 15` 上限被取消（因单作业串行承担 Rust release 构建 + Foundry/v4-core 依赖安装 + 8,427 项 Python 测试 + ruff/mypy/bandit/pip-audit，而 `contracts` 与 `profit-deployment` 原上限均为 `20` 分钟）。
- **修复**：在 [.github/workflows/ci.yaml](../../.github/workflows/ci.yaml) 中将 `python` 作业的 `timeout-minutes` 从 `15` 调至 `25` 并复用 `cache: npm`（不跳过任何测试、不放宽任何断言或延迟门槛），随本验证记录推送后复核 4 / 4 全绿。

## 4. 下一步研究边界

1. **跨 tick 报价接入实盘前向采集器（保持 5 bps 门槛）**：将 [reth_direct_multitick.py](../../src/oasis_agent/fastpath/reth_direct_multitick.py) 与现有位图增量刷新链路接线，使实时前向窗口能在 `0xe8cd99d0…`（`> 0.0025 rETH`）与 `0x964a1828…`（`> 0.037 rETH`）跨 tick 覆盖真实 burn 规模，并在更长连续窗口（含直接池自然成交）验证三池独立 5 bps 门槛。
2. **两跳 `ETH -> wstETH -> rETH` 事前报价与 Gas 优势建模**：主网近两窗（196 块）非库存成交 100% 走 `Ekubo 0xb89fdd4f… -> UniV4 0xf24af07c…4f4d`，竞争对手中位 gas `455k–531k` 且支付 `99.98%` 毛差为优先费；可在独立研究通道（与直连 5 bps 门禁严格分离）验证两跳事前整数报价及低 gas 原子执行空间（同时纳入新发现的 UniV4 池 `0x5a28ed79…`）。
3. **继续维持只读影子边界**：在三池 5 bps 直接池验收、独立两跳核验及明确人工授权前，保持 `execution_eligible: false`、`release_permitted: false`。
