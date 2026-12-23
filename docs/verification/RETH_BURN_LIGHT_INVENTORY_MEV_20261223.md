# rETH Burn 轻库存 vs 纯原子 MEV 研究、合约升级与 Aleph 实测记录（2026-12-23）

本记录归档 Wave 5 全栈升级与 Aleph（`Oasis`，Linux x86_64）Dockerized Cancun Anvil 实测及以太坊主网实时取证结果。全程零私钥读取、零主网广播、零新增依赖、零收费 RPC（USD 0），所有产物保持 `execution_eligible: false`、`release_permitted: false`。

## 1. 提交与变更范围

| 提交 | 内容 |
| --- | --- |
| `5c0f9e7` | 新增纯整数机制切换与批次补库引擎 `src/oasis_agent/fastpath/inventory_regime.py`（导出于 `fastpath/__init__.py`）及单测 `tests/unit/test_inventory_regime.py`（10/10）。 |
| `48d744f` | 新增 EIP-1153 双区托管轻库存燃烧合约 `contracts/src/OasisInventoryBurnExecutor.sol`（`Ownable2Step`、打包控制槽、`_TSLOT_LOCK`、默认严格 minipool 白名单、`minDustSentinelWei = 1`、贿赂不侵蚀本金）与 Foundry Gas 对比测试 `contracts/test/OasisInventoryBurnExecutor.t.sol`（9/9）。 |
| `746045f` | 新增基准脚本 `scripts/run_inventory_vs_atomic_benchmark.py`（`baseFee` 扫描、Cancun Anvil `0d/1d/2d` gas/0-wei 对账、可选 PublicNode 主网只读取证）及单测 `tests/unit/test_inventory_vs_atomic_benchmark.py`（11/11）。 |
| `779225a` | 对齐基准脚本与 `inventory_regime.py` / `OasisInventoryBurnExecutor.t.sol` 精确接口与构造参数，预热比较合约以保证 `0d/1d/2d` 同为热槽对比，修复测试假 URL 触发 `check_secrets` 误报。 |

## 2. 本机全量门禁结果（macOS arm64，CPython 3.15.2）

- `make check`：**全部退出 0**（`compileall`、`ruff check`、`ruff format --check` 1,051 文件、`mypy src` 415 文件、全量 `pytest`、`frontend-check`、`forge fmt --check`、`forge build`、`FOUNDRY_PROFILE=ci forge test` 含 `Deploy*.t.sol` 22/22 与 `OasisInventoryBurnExecutor.t.sol` 9/9、`forge lint`）。
- `make security-check`：`pip_audit` 0 漏洞、`bandit -ll` 167,183 LOC 0 Medium/High、`check_secrets` 通过。
- `make contract-security-check`：Slither 扫描 109 合约 / 94 检测器，`OasisInventoryBurnExecutor.sol`、`OasisBatchCycleExecutor.sol` 与 `DeployOasisBatchCycleExecutor.s.sol` **全级别零告警（含 INFO）**（仅保留 `OasisIntentVault` 与 `EthV2OrderedBatchProbe` 既有 8 条 INFO）。

## 3. Aleph 实测结果（Dockerized Cancun Anvil + 以太坊主网实时取证）

报告路径：`reports/research/aleph-reth-inventory-bench-20261223/report.json`（`execution_eligible = false`、`release_permitted = false`）。

### 3.1 真实 Cancun Anvil EVM Gas 与 0-wei 对账（`chain_id = 1`，预热 `1 wei` 哨兵及比较合约）

| Minipool 数 | `OasisInventoryBurnExecutor` (`gasUsed`) | `MockPureAtomicBurnComparator` (`gasUsed`) | 节省 Gas（相对） | `coinbase` 增量（wei） | `operator_residual_wei` |
| --- | ---: | ---: | ---: | ---: | ---: |
| `0d` | **`75,105`** | `131,516` | **`+56,411`（−42.9%）** | `575,105,000,000,000` | **`0`** |
| `1d` | **`88,641`** | `136,472` | **`+47,831`（−35.0%）** | `588,641,000,000,000` | **`0`** |
| `2d` | **`102,165`** | `141,420` | **`+39,255`（−27.8%）** | `602,165,000,000,000` | **`0`** |

- **`minipool.distributeBalance()` 实测边际 Gas：** `1d - 0d = 13,536`、`2d - 1d = 13,524`（真实主网代理委托调用约 `18.5k` gas）。
- **`EarlyAborted` 保护退出：** **`43,090` gas**，`tx_status = 1`，`early_aborted_event = true`。
- **总原生账本残差：** **`total_accounting_residual_wei = "0"`**（三笔均向 `block.coinbase` 实付 `0.0005 ETH` 贿赂）。

### 3.2 以太坊主网实时只读取证（区块 `26,690,258`，10 次免费 PublicNode POST，USD 0）

| 指标 | 实测值 |
| --- | --- |
| `baseFeePerGas` | `52,820,698 wei`（`0.0528 Gwei`） |
| `RocketTokenRETH` 兑换率 / 直接 ETH 缓冲 | `1.178288154107529568` / `1,000,000,000,002 wei`（枯竭待 `distributeBalance`） |
| UniV3 `0x553e9c49...f823`（链上实读 `fee = 100` / **`0.01%`**） | `1.168349687455243144`（**折价 `84 bps`**） |
| UniV3 `0xa4e0faa5...9613`（链上实读 `fee = 500` / **`0.05%`**） | `1.162908755322725560`（**折价 `130 bps`**） |
| 近 500 块 `TokensBurned`（`26,689,759..26,690,258`） | `14` 笔 / `8` 地址 / `41.00 rETH`（`48.31 ETH`） |
| 对手 `0x000000003f64...b081` | **`6/14` 笔（`42.9%`）**，持仓 **`1.07728 rETH + 0.65242 ETH`**（共烧 `0.10510 rETH` 小单） |
| 超大原子单（`0x640f5b3d...`、`0x2f56ef60...`） | 各 **`20.37 rETH`**（`~24.00 ETH`），仍由纯原子/闪电贷路线主导 |

*(勘误注记：早期调研初稿中两座 UniV3 池的 `0.01%`/`0.05%` 标签互换，本次由链上 `fee()` 实读校正为 `0x553e... = 100 pips (0.01%)`、`0xa4e0... = 500 pips (0.05%)`。)*

### 3.3 `baseFee` 拍卖机制切换验证
- **实时区块 `26,690,258`（`0.0528 Gwei`）代入引擎结果：** `mode = "pure_atomic"`，`base_fee_flip_wei = 152,847,936 wei`（**`0.1528 Gwei`**），`bid_advantage_wei = -1,821,622,518,854 wei`——定量印证低 `baseFee` 窗口下纯原子仍有微弱优势。
- **20.37 rETH 离线扫描（`0.05–1.00 Gwei`）：** `<= 0.30 Gwei` 选择 `pure_atomic`；在 **`0.45 / 0.60 / 1.00 Gwei`** 自动切换为 **`hybrid_split`**（`5 rETH` 轻库存 + `15.37 rETH` 原子补量）。

## 4. 工程启示与后续边界

1. **轻库存 vs 纯原子分水岭：** 链上 MEV 进入“资本 × 工程”阶段，微利小单在高 `baseFee` 下应启用 **轻库存 + `1 wei` SSTORE 哨兵 + `coinbase` 贿赂 + 低 `baseFee` 异步批次补库**；超大单与低 `baseFee` 阶段保留 **纯原子 / `hybrid_split`**。
2. **迁移价值：** 该机制切换模型与双区托管模板（`OasisInventoryBurnExecutor.sol`）可直接推广至 Base/Ethereum 的 LST/LRT（`cbETH`、`wstETH`）及 `WETH+USDC` 热库存加速路径。
3. **未决项：** 尚缺 30 天跨 `baseFee` 分档的 `rETH` burn 历史竞争面板与 `debug_traceTransaction` 级内部贿赂占比，作为未来评估是否投入主网真实库存本金的前置证据。
