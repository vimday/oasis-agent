# Wave 46 · PR #13 主干合入、`OasisInventoryBurnExecutor` 零 `SLOAD` 规范 `EXTCODEHASH` + `33B/53B/73B` 极速路径（`-4,838 gas`）、主网 EIP-4895 因果实测与 13 产物雷达

- 日期：2026-12-30
- 主干合入记录：PR [#13](https://github.com/vimday/oasis-agent/pull/13)（Wave 45，代码 CI [`52761212332`](https://github.com/vimday/oasis-agent/actions/runs/52761212332) 4/4 全绿、PR 检查 8/8 全绿）已合入 `origin/main`（合并提交 `cdd900f`）。
- 本轮分支：`wave46/ultra-gas-inventory-and-eip4895-probe`（基于合并后的 `origin/main` `cdd900f`；未改动本地主工作区并行未提交变更）
- 核心代码提交：
  - `3729796` — `feat(reth,pbs): wire Wave 46 raw_fallback 33B/53B/73B codec and canonical EXTCODEHASH drill mode`
  - `6441c4d` — `feat(contracts): add canonical EXTCODEHASH zero-SLOAD minipool verification and raw 33B/53B/73B fallback() fast path`
  - `a71bc86` — `feat(reth,radar): add EIP-4895 withdrawal probe and wire 13th radar artifact`
- GitHub Actions CI：[`52778453240`](https://github.com/vimday/oasis-agent/actions/runs/52778453240)（`a71bc86`，**首次推送 4/4 全绿**，连续 **20 个 Wave 27–46 全绿通关**：`Rust fastpath kernel` `1m2s`、`Solidity hook` `2m7s`、`Profit-engine deployment confinement` `2m7s`、`Python safety and accounting` `14m40s`）
- 权限与资金边界：**`execution_eligible: false`、`release_permitted: false`、`promotion_evaluated: false`、`counts_toward_direct_5bps_gate: false`**。本轮未部署合约、未签名广播主网交易、未产生付费 RPC 支出（`rpc_cost_usd_micros = 0`），原直连三池静态 **5 bps** 验收门禁严格未变。

## 1. 工程升级清单（三路零冲突并行交付）

### A. `OasisInventoryBurnExecutor` 零 `SLOAD` 规范 `EXTCODEHASH` 与 `33B/53B/73B` 无填充 `fallback()` 极速路径（`6441c4d`）

- [OasisInventoryBurnExecutor.sol](../../contracts/src/OasisInventoryBurnExecutor.sol) 与 [OasisInventoryBurnExecutor.t.sol](../../contracts/test/OasisInventoryBurnExecutor.t.sol)（**47/47** 通过，含 2× 10,000 轮 `fallback()` 模糊测试；运行字节码 **`12,866 B`**，距 EIP-170 `24,576 B` 留有 **`11,710 B`** 裕量；Slither `--fail-pedantic` **0 告警**）：
  - 经主网实测全网 42,315 座 Rocket Pool minipool（`idx 100..42,314`）仅含两类规范字节码哈希：v3 45B EIP-1167 代理 `0x26d864293ab640d5742c797a7a66b01cfea8120ebc91dcb773099e5c7dfbb543` 与旧版 3,816B 代理 `0x1d30a769f76826622a936e725cb5d8eb20fa652d4253065a04e652b80656bea1`。
  - 在既有单槽 `_hotConfig` 第 226 位新增 opt-in `_CANONICAL_CODEHASH_BIT`（`setAllowCanonicalMinipoolCodehash(bool)`，缺省 `false`，零新增存储槽、零构造函数改动）：开启后通过单次 `extcodehash(minipool)` 验真并直接跳过 `approvedMinipools[mp]` 冷 `SLOAD`（每座 minipool 省 ~2,100 gas，`vm.accesses()` 实证 `1d/2d` 仅读 1 槽 `_hotConfig`、0 持久化写），同时严格拒绝对 EOA/空码/非规范合约的调用。
  - 新增非 payable `fallback() external nonReentrant` 实现与标准 `4+32n` ABI 完全零冲突的原始紧凑布局：`33 B`（`0d`，前缀 `0x00`）、`53 B`（`1d`，前缀 `0x01`）、`73 B`（`2d`，前缀 `0x02`），完整保留全部 `_hotConfig` 治理、双区托管、暂停、贿赂上限、`minEthOut >= bribeWei` 本金保护、尘埃哨兵及 EIP-1153 防重入守卫，零 ABI 返回内存分配。

### B. `raw_fallback` 纯整数编解码与 Osaka Anvil 演练接线（`3729796`）

- [reth_arbiter_pbs.py](../../src/oasis_agent/fastpath/reth_arbiter_pbs.py)、[run_reth_dynamic_pbs_drill.py](../../scripts/run_reth_dynamic_pbs_drill.py)、[test_reth_arbiter_pbs.py](../../tests/unit/test_reth_arbiter_pbs.py) 与 [test_reth_dynamic_pbs_drill.py](../../tests/unit/test_reth_dynamic_pbs_drill.py)（**58/58** 编译态 E2E 全通过、**0 跳过**，`mypy --strict` 0 错）：
  - 新增纯整数 `encode_inventory_burn_raw_fallback_calldata` / `decode_inventory_burn_raw_fallback_calldata`；扩展 `--inventory-call-style {exact,packed,raw_fallback}` 与 opt-in `--inventory-allow-canonical-minipool-codehash`（跳过 `setApprovedMinipool` 写入直接验证零 `SLOAD` 规范 `EXTCODEHASH`），无缝对接 `backtest_reth_inflow_events.py` 与 `BatchGasProfile.from_pbs_drill_report`。

### C. 块级 EIP-4895 信标链提款 → Rocket Pool Minipool 因果探针与第 13 类封签雷达产物（`a71bc86`）

- 新增 [probe_reth_eip4895_withdrawals.py](../../scripts/probe_reth_eip4895_withdrawals.py) 与 [test_probe_reth_eip4895_withdrawals.py](../../tests/unit/test_probe_reth_eip4895_withdrawals.py)（schema `oasis.reth-eip4895-withdrawal-probe.v1`，**25/25** 通过、`mypy --strict` 0 错）：
  - 动态解析 `RocketMinipoolManager`，连续读取确认块头并严格校验 `parentHash` 连续性（防重组），按精确整数 `Gwei * 10**9 -> Wei` 解析 `block.withdrawals`，经 Multicall3 批量核验 `getMinipoolExists(address)`，区分 `< 8 ETH` 奖励扫库与 `>= 8 ETH` 全额退出，统计单块共现分布（`0/1/2/3/4+`）并与 `RocketTokenRETH` `EtherDeposited(from=minipool)` 及同交易 `TokensBurned` 因果配对；先预检最坏 RPC 预算并在原 SQLite 账本 I/O 前预留、零重试。
- [run_opportunity_radar.py](../../scripts/run_opportunity_radar.py)、[routers_radar.py](../../src/oasis_agent/server/routers_radar.py) 与 [radar.js](../../src/oasis_agent/server/static/radar.js)（**835/835** 雷达/API/前端测试通过，12 模块 0 `innerHTML`）：接入第 13 类可选封签产物 `--reth-eip4895-probe-json`（`reth_eip4895_probe` + `reth_eip4895_probe_sha256`，清单扩展至 **22 项**），6 条 `/api/v1/radar/*` 路由在篡改时全量 fail-closed 返回 HTTP `503`。

## 2. Aleph 四项真实以太坊主网实证与重大发现（全部 `USD 0`）

### A. Proof 1：真实主网分叉 Docker Osaka Anvil `raw_fallback` + 规范 `EXTCODEHASH` `0d/1d/2d` 实测（块 `26,715,160`，`adce7ef6…`）

- 在不调用 `setApprovedMinipool` 的前提下，以两座真实主网活跃质押 minipool（`0x00015e9c…`、`0x94107651…`，`--fund-minipools-wei 0.5 ETH`，`real_state_only = false`）实测全路径 `status = 1`、`0 wei` 残差、全量不变量通过：

| 桶位 | Wave 44 `Packed` Gas (Calldata) | **Wave 46 `raw_fallback` + `EXTCODEHASH` Gas (Calldata)** | 实测节省 | 实测增量斜率 |
| --- | ---: | ---: | ---: | ---: |
| `0d` | `147,475` (`68 B`) | **`147,078`** (`33 B`) | **`-397 gas`** | 基准 `0d` |
| `1d` | `198,956` (`100 B`, `+51,481`) | **`196,479`** (`53 B`, **`+49,401`**) | **`-2,477 gas`** | 首座 **`+49,401`** |
| `2d` | `243,888` (`132 B`, `+44,932`) | **`239,050`** (`73 B`, **`+42,571`** 边际) | **`-4,838 gas`** | 次座边际 **`+42,571`**（**优于对手 `0x000000003f64...` 的 `+43,000` 斜率 `-429 gas/座`**） |

### B. Proof 2：零 RPC 7.07 天 997 收据反事实复算（`aeda896f…`，自动吸收 Wave 46 Osaka 演练参数）

| 桶位 | 收据数 | Wave 45 `Packed`（`147.5k / +51.5k / +44.9k`） | **Wave 46 `raw_fallback`（`147.1k / +49.4k / +42.6k`）** | 中位差改善 |
| --- | ---: | ---: | ---: | ---: |
| `0d` | `118` | `106/118` (`89.83%`, `-280,896`) | **`106/118` (`89.83%`, `-281,680`)** | `-784 gas` |
| `1d` | `444` | `210/444` (`47.29%`, `+4,275`) | **`213/444` (`47.97%`, `+2,195`)** | **`-2,080 gas`（缩窄 `48.7%`）** |
| `2d` | `143` | `65/143` (`45.45%`, `+5,484`) | **`69/143` (`48.25%`, `+646`)** | **`-4,838 gas`（缩窄 `88.2%`）** |
| **`0d-2d` 合计** | **`705`** | `381/705` (`54.04%`, `-36,223`) | **`388/705` (`55.03%`, `-38,303`, `+7` 胜)** | **`-2,080 gas`**（BaseFee 节省 `0.012282 ETH`） |

### C. Proof 3A & 3B：主网实时块级 EIP-4895 提款探针与块 `26,743,952` 链上取证（`USD 0`）

- **Proof 3A（120 连续块 `26,743,824..26,743,943`，126 次免费 RPC，`0313cf12…`）**：解析 `1,920` 笔 EIP-4895 提款仅命中 `35` 个机构提款金库地址（信标链按 `validatorIndex` 顺序扫描机构大户集群），该窗内 `0` 笔 Rocket Pool 提款且同期 `0` 笔 `EtherDeposited` / `TokensBurned`。
- **Proof 3B（活跃 30 连续块 `26,743,928..26,743,957`，36 次免费 RPC，`85948177…`）与块 `26,743,952` 取证**：`480` 笔 EIP-4895 提款全流向单一机构金库（`0` 笔 Rocket Pool 提款），但块 `26,743,952` 仍产生 `2` 笔 `EtherDeposited` + `1` 笔 `TokensBurned`；逐笔取证确认 `txIdx=243`（`0x4c60636e…`）来自活跃 minipool `0x3233099d…`（分叉前 `H-10` 即持有 `32.019063 ETH`）执行 **`>= 8 ETH` 全额退出 `distributeBalance(false)` 向 `rETH` 注入 `24.004459 ETH`**——揭示主网大额 `rETH` 销毁除 `< 8 ETH` EIP-4895 奖励扫库外，**全额退出 `distributeBalance(false)`（节点触发或 14 天期满免许可触发）与 `RocketNodeDistributor` 是关键第二/第三类资金源**！

### D. Proof 4：Wave 46 13 产物机会雷达与 FastAPI 6/6 篡改核验（`0 RPC`）

- 雷达输出 `opportunity-radar-wave46-13artifacts-eip4895-20261230`（`radar_report_sha256 = 30bf18c5fe4f5c02ff136922730106858cace8551740bdfcf2ee665389f8bfa7`，清单扩展至 **`22` 项**含 `reth_eip4895_probe_sha256` 与 Wave 46 `raw_fallback` 回测）：
  - FastAPI 全部 **6/6** `/api/v1/radar/*` 路由实测 HTTP `200`；篡改 `reth_eip4895_probe.withdrawal_summary.rp_minipool_withdrawals` 后全部 **6/6** 路由 fail-closed 返回 HTTP `503`。

## 3. 本地全量与安全验收结果（`a71bc86`）

| 验收项目 | 结果 |
| --- | --- |
| `make check`（含编译版 Rust 动态库 + Solidity + Ruff + Mypy + Pytest + 前端） | **通过**（Python **10,287** 测试 + **138** 子测试、Foundry **280** 合约测试、Rust **130** 测试、前端 **12** 本地模块，**0 跳过 / 0 失败**，仅保留 10 条既有 `os.fork()` 弃用提示） |
| Wave 46 核心 Python 文件 `mypy --strict --explicit-package-bases` | **0 错误** |
| `make contract-security-check`（Slither `--fail-pedantic`） | **0 告警**（115 合约 / 94 检测器） |
| `make security-check`（`pip-audit` + `bandit --ignore-nosec` + `check_secrets`） | **0 漏洞 / 0 问题**（**279,971 LOC**）/ 密钥门禁通过 |
| `make live-deployment-check profit-deployment-check` | **通过**（`execution_eligible: false`） |
| GitHub Actions CI ([`52778453240`](https://github.com/vimday/oasis-agent/actions/runs/52778453240)) | **首次推送 4/4 全绿**（连续 **20 个 Wave 27–46** 全绿） |

## 4. 下一步安全推进建议（Wave 47 · 原子执行器规范 `EXTCODEHASH` 降 Gas 与 6,000 块全源 `EtherDeposited` 资金谱系测绘）

1. 待 PR #14 文档 CI 全绿后复核并合入 `main`。
2. **Wave 47 三线推进（严格保持 `execution_eligible: false`、`release_permitted: false` 及原直连 5 bps 门禁隔离）**：
   - **路线 1 — `OasisAtomicRethBurnExecutor` 零 `SLOAD` 规范 `EXTCODEHASH` 移植**：将本轮在库存执行器上验证通过的双规范 `EXTCODEHASH` 校验（每座 minipool 省 `~2,100 gas`）平滑移植至 `OasisAtomicRethBurnExecutor`（同时覆盖 `atomic_ekubo` `1d` 与 `atomic_wsteth_two_hop` `1d` 及多 minipool struct 路径），在 Osaka Anvil 真实主网分叉上同步压缩原子路径 `1d/2d` 成本；
   - **路线 2 — 6,000 块（~20 小时）`rETH.EtherDeposited` 全源资金谱系只读探针**：仅用 ~15–25 次免费 RPC（`USD 0`）全量拉取 `RocketTokenRETH.EtherDeposited` 与 `TokensBurned` 原始日志并按发送方合约类型分类（`< 8 ETH` minipool 奖励扫库、`>= 8 ETH` minipool 全额退出 `distributeBalance(false)`、`RocketNodeDistributor`、`RocketDepositPool`、`RocketSmoothingPool`），精确量化每类资金源的笔数占比、ETH 体量占比及同笔捆绑销毁率；
   - **路线 3 — `3d..8d` 多 Minipool `raw_fallback` 扩展与只读控制台资金谱系面板**：支持将实测资金谱系与升级后的全三执行器规范 `EXTCODEHASH` 基准接入只读机会雷达。
