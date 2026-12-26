# Wave 23 验证记录：跨 Tick 实盘同步前向闭环、`ETH -> wstETH -> rETH` 两跳 0-Wei 报价器与 271k Gas 零库存原子执行器

- 日期：2026-12-26
- 范围：以太坊主网只读 / 离线影子研究与本地回环 Osaka 分叉压测（`execution_eligible: false`、`release_permitted: false`、`promotion_evaluated: false`；零私钥、零签名、零主网广播、零付费 RPC，全部新增请求 USD 0）
- 关联基线：[Wave 22 跨 Tick 与两跳归因核验](WAVE22_MULTITICK_DIRECT_WSTETH_HOP_RUST_PERF_AND_ALEPH_SYNC_20261226.md) · [Wave 21 前向报价与同步收据](RETH_SYNCHRONOUS_FORWARD_20261226.md)
- 代码提交（已合入 `origin/main`、同步至 Aleph 并通过 CI `51962071034` **4/4 全绿**）：
  - `0907e8d`：独立纯整数 `ETH -> wstETH -> rETH` 两跳事前报价器、梯队、三腿归因对比与锁定 `@uniswap/v4-core` 1.0.2 0-wei EVM 差分预言机（[reth_wsteth_quoter.py](../../src/oasis_agent/fastpath/reth_wsteth_quoter.py)、[RethWstethTwoHopQuote.t.sol](../../tests/fixtures/RethWstethTwoHopQuote.t.sol)、[test_reth_wsteth_quoter_v4.py](../../tests/integration/test_reth_wsteth_quoter_v4.py)、[test_reth_wsteth_quoter.py](../../tests/unit/test_reth_wsteth_quoter.py)）
  - `1c98b6a`：跨 tick 直接池多档报价与冻结分段曲线接入实时同步前向采集与原始 `rpc/` 离线回放，保持 Wave 21 单 tick 兼容与原 5 bps 直接池门禁严格不变（[run_reth_burn_live_shadow.py](../../scripts/run_reth_burn_live_shadow.py)、[replay_reth_direct_quotes.py](../../scripts/replay_reth_direct_quotes.py)、[replay_reth_forward.py](../../scripts/replay_reth_forward.py)、[test_reth_forward_replay.py](../../tests/unit/test_reth_forward_replay.py)、[test_reth_shadow_monitor.py](../../tests/unit/test_reth_shadow_monitor.py)）
  - `fe2d2f4`：在 [OasisAtomicRethBurnExecutor.sol](../../contracts/src/OasisAtomicRethBurnExecutor.sol) 新增第 6 入口 `executeAtomicBurnWstethTwoHop`（零库存嵌套闪电记账、`EKUBO_CORE -> UNIV4_POOL_MANAGER` 单次直转 `wstETH`、零 WETH 包装、零运行期授权）并接入 Osaka Anvil 主网分叉验证（[OasisAtomicRethBurnExecutor.t.sol](../../contracts/test/OasisAtomicRethBurnExecutor.t.sol)、[run_atomic_reth_burn_fork_replay.py](../../scripts/run_atomic_reth_burn_fork_replay.py)、[test_run_atomic_reth_burn_fork_replay.py](../../tests/unit/test_run_atomic_reth_burn_fork_replay.py)）

## 1. 链上 256-Bit `keccak256` 身份核验与市场费率发现

对主网实盘活跃两跳池完成独立 `PositionManager.poolKeys(bytes25)` / Ekubo `Core` 核验（全部 256-bit `keccak256` 精确匹配）：

| 路由腿 | 合约 | Pool ID | 链上核验配置 | 实时费率 |
| --- | --- | --- | --- | --- |
| Leg 1 (`ETH -> wstETH`) | Ekubo Core (`0x0000…14aa…1bd701`) | `0xb89fdd4fd0d3c76a4fd33d668df345c590e66a33a38d33d1a5fce19b441f31a1` | `token0 = 0x0`、`token1 = wstETH`、`poolConfig = 0x0000…000346dc5d63886680000064`（`fee_u64 = 922,337,203,685,478`、`tickSpacing = 100`、`extension = 0x0`） | **0.50 bps** |
| Leg 2a 主池 (`wstETH -> rETH`) | UniV4 PoolManager (`0x0000…444c…08a90`) | `0xf24af07c4397096fc200645ae2f8b2676428fdea5e52bdef7772827b095b4f4d` | `currency0 = wstETH`、`currency1 = rETH`、`fee = 100`、`tickSpacing = 1`、`hooks = 0x0`（`protocolFee = 102425`、`L = 100,665e18`） | **1.25 bps** |
| Leg 2b 副池 (`wstETH -> rETH`) | UniV4 PoolManager (`0x0000…444c…08a90`) | `0x5a28ed79bed5ce2fd1eb1ba211e7bcba143f0e51df390366a69a60ace80b43cc` | `currency0 = wstETH`、`currency1 = rETH`、`fee = 2500`、`tickSpacing = 25`、`hooks = 0x0`（`protocolFee = 1638800`、`L = 6,439e18`） | **28.99 bps** |

合计两跳主路径 DEX 费率仅 **1.75 bps**（低于主网所有直连 ETH/rETH 池 `5.0 / 6.25 / 214.8 bps`）且深度高出 `27x–8,000x`，完整解释了近三轮连续主网同步窗口（241 块 / 38 笔实盘 burn）中全部 **19/19 笔非库存成交 100% 走该两跳路径**。

## 2. 真实主网与 Aleph 实证清单（零付费 RPC）

### A. 271k Gas 零库存原子执行器 vs 主网真实竞争对手（Aleph Docker Osaka Anvil 主网实时块 `26,715,160`）

在 Aleph 对真实主网块 `26,715,160`（`0xe8a174db…`，`real_state_only: false`：使用 `0.2 ETH` 合成回滚流动性模拟同块后置跟单，零库存起手：`0 wei` ETH / rETH / wstETH）实跑 `executeAtomicBurnWstethTwoHop`（`0.1 rETH`，含 `0.0001 ETH` `block.coinbase` 贿赂）：

| 维度 | 含 EIP-2930 Access List | 无 Access List (`--no-access-list`) | 竞争对手基线（主网实测） |
| --- | --- | --- | --- |
| **实际 Gas 消耗** | **`271,555` gas** | **`276,155` gas** | 近期中位 `530,916` / 41 轮中位 `639,373` / 全网最低 `285,391` |
| 较近期中位 (`530,916`) | **`-259,361` gas (`-48.85%`)** | **`-254,761` gas (`-47.99%`)** | — |
| 较 41 轮中位 (`639,373`) | **`-367,818` gas (`-57.53%`)** | **`-363,218` gas (`-56.81%`)** | — |
| 较全网最低 (`285,391`) | **`-13,836` gas (`-4.85%`)** | **`-9,236` gas (`-3.24%`)** | — |
| 全部不变量与残差 | 全通过；ETH / rETH / wstETH 残差 `0 wei`；`wstETH` 守恒 `0 wei` | 全通过；三资产残差 `0 wei`；`wstETH` 守恒 `0 wei` | — |
| 报告自哈希 | `71c1b9277c66709ba89cb38bd639cbdb74cf0416c6113321678be15443d699a9` | `290209f410c159dc7fc9cb090a35c59043ec45a5f73df41d9fc69c3c6836e3f2` | — |

### B. 纯整数两跳事前报价器 vs 真实主网块 `26,715,160` Osaka 分叉链上成交（全四项 0 wei 差异）

将 [reth_wsteth_quoter.py](../../src/oasis_agent/fastpath/reth_wsteth_quoter.py) 在同一块 `26,715,160` 的纯整数事前报价与上述真实主网分叉回执逐腿比对：

| 核对项 | `reth_wsteth_quoter.py` 事前纯整数报价 | Osaka 主网分叉真实链上成交 | 差异 |
| --- | --- | --- | --- |
| Leg 2 (`UniV4 0xf24af07c…`) `wstETH` 输入 | `93,675,814,155,022,901` wei | `93,675,814,155,022,901` wei | **`0 wei`** |
| Leg 1 (`Ekubo 0xb89fdd4f…`) `ETH` 输入 | `117,294,420,895,957,156` wei | `117,294,420,895,957,156` wei | **`0 wei`** |
| Rocket Pool `rETH.burn()` 赎回 ETH | `117,855,814,118,077,132` wei | `117,855,814,118,077,132` wei | **`0 wei`** |
| 端到端毛利润 (`gross_spread_wei`) | `561,393,222,119,976` wei | `561,393,222,119,976` wei | **`0 wei`** |

同时离线锁定 `@uniswap/v4-core` 1.0.2 `PoolManager` 预言机（[RethWstethTwoHopQuote.t.sol](../../tests/fixtures/RethWstethTwoHopQuote.t.sol)）证明 **7 组场景 / 62 条精确输出向量 + 6 条边界向量全 0 wei 匹配**，并保持 `counts_toward_direct_5bps_gate: false`。

### C. 首次主网实时跨 Tick 同步前向采集与原字节离线回放（Aleph PublicNode 免费，USD 0）

- 干净连续窗口：`26,715,175..26,715,219`（**45 连续块、零断点、零故障**，`210/400` 免费请求，`bitmap_refresh_count = 3`，**`42/45` 块命中零额外 RPC 位图缓存**，`multitick_ticks_loaded = 1,125`，`shadow_report_sha256 = c29e669011bd8c3005651c18a0c444ba675314eab0e2713de5c9dacd7fc49913`）。（注：此前一次 6 块并发采集 `26,715,159..26,715,164` 因与 Osaka 分叉并发访问 PublicNode 触发 `ReadTimeout` 失败关闭，已如实保留于 `4ba361ad…`。）
- 离线原字节重建回放（[replay_reth_forward.py](../../scripts/replay_reth_forward.py)，0 RPC，`plan_sha256 = ee962cfb8a75dbfa6ac78cff09089c1a8e7c801d9f23c43a0c714087b160355e`，`verified_sha256 = 275d1dba935fed107dd70588110923c1a41db33542790c15f9ef8cea9c1de74a`）：
  - `scope = "preissued_ladder_exact_output_multitick"`、`plan_pin_matched = true`、45 块 `ladder_sha256` 与账本时序 100% 逐字节吻合（43/44 提前报价，1 笔迟到位于初始 2-RPC 位图发现块，42/42 缓存块 100% 提前）。
  - **三池实盘及时可报价深度大幅跃升**：
    - `0xe8cd99d0…`：由单 tick `5/19` 档（上限 `0.002 rETH`）跃升至 **`13/19` 档（上限 `1.0 rETH`，585 档次报价，最大档 `500x`）**。
    - `0x964a1828…`：由边界单 tick `8/19` 档跃升至 **`15/19` 档（上限 `5.0 rETH`，675 档次报价）**。
    - `0xc1acf514…`：**`15/19` 档（上限 `5.0 rETH`，675 档次报价，严格尊重 `-1435` 悬崖）**。
  - 窗口内 6 笔同步收据中 `3` 笔 `inventory_only`、`3` 笔 `wsteth_two_hop`（`0xb89fdd4f -> 0xf24af07c`，47 bps，中位 gas `409,503`，gas 占毛差 `99.98%`，`wsteth_sha256 = 75eae398…`）、**`0` 笔直连池成交** → 原 5 bps 直接池门禁继续诚实维持 `insufficient_evidence`（退出码 3）。

### D. 7 天只读战役 41 轮零 RPC 刷新（Aleph `PID 17609` 连续运行 `2-20:38:13`）

- 完成至 Run `0041-26714167-26714762`（`24,451` 零断点块、`1,952` burn、`424` 唯一收据、`759/3,500` 请求、`dashboard_sha256 = a42789a2…`）。
- 424 笔唯一收据全量两跳归因（`47eac5be…`，0 RPC）：`299` `inventory_only`（70.52%）、`41` `direct_eth_reth`（34 Ekubo / 7 v4 `c1acf514` / 0 v4 `e8cd99d0`）、`25` 验证 `wsteth_two_hop`（24 笔 `f24af07c` + 1 笔 `5a28ed79`，中位毛差 57 bps，对手中位 gas `639,373`，gas 占毛差中位 `99.98%`）、`43` `other_multi_venue`、`16` `unverified_conservation`。

## 3. 工程门禁与 CI 全绿证明

- **本机完整门禁（提交 `fe2d2f4`，全部退出码 0）**：
  - `CARGO_NET_OFFLINE=true make rust-check`：Rust `82/82`、`clippy -D warnings` 0 告警
  - `contracts`：`OasisAtomicRethBurnExecutor.sol` 运行字节码 **`21,567 B`**（距 EIP-170 `24,576 B` 留有 `3,009 B` 余量），`forge fmt --check` / `forge lint` 0 告警，Foundry **227 / 227**（含 5 组 10,000-run fuzz），Slither `--fail-pedantic` **115 合约 / 94 检测器 0 告警**
  - `make security-check`：`pip-audit` 0 漏洞、`bandit -r src scripts --ignore-nosec` **211,342 行 0 发现**、`scripts.check_secrets` 通过
  - `make live-deployment-check profit-deployment-check`：通过
  - `make check`：`ruff` / `mypy` 0 问题、`pytest` **8,519 passed, 138 subtests passed, 0 failed, 0 skipped**、前端 12 模块通过
- **GitHub Actions CI（Run `51962071034`，提交 `fe2d2f4`）**：**4 / 4 全绿**（`Solidity hook` 1m35s、`Rust fastpath kernel` 45s、`Profit-engine deployment confinement` 1m42s、`Python safety and accounting` 16m41s）。

## 4. 下一步研究方向

1. **接入独立 `ETH -> wstETH -> rETH` 两跳实盘同步前向报价采集与 5 bps 独立校验通道**：利用 `0xb89fdd4f…` + `0xf24af07c…` / `0x5a28ed79…` 当前占主网非库存成交 100% 的高频流量，在独立隔离通道（`counts_toward_direct_5bps_gate: false`）采集实时父块两跳事前报价与子块真实成交收据，完成首次真实主网高频前向误差中位数与 271k gas 竞争胜率建模。
2. **三池直接 ETH/rETH 5 bps 门禁继续长窗捕获自然成交**：依托已上线的跨 tick 实时采集（`4.67 req/blk`，`0xe8cd99d0…` 覆盖至 `1.0 rETH`、`0x964a1828…` 至 `5.0 rETH`），配合 7 天战役持续收集直接池样本。
3. **严格维持只读影子边界**：在直接池与两跳独立门禁验收、全链风控与明确人工授权完成前，维持 `execution_eligible: false`、`release_permitted: false`。
