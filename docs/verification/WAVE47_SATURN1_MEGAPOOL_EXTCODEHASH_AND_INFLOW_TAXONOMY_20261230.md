# Wave 47 · PR #14 主干合入、全双执行器四路 Saturn-1 `EXTCODEHASH` 统一分发（真 Megapool `+154.1k gas` 实链通关）、6,000 块 100% 分类 `EtherDeposited` 资金谱系实证与 14 产物雷达

- 日期：2026-12-30
- 主干合入记录：PR [#14](https://github.com/vimday/oasis-agent/pull/14)（Wave 46，代码 CI [`52778453240`](https://github.com/vimday/oasis-agent/actions/runs/52778453240) 4/4 全绿、PR 检查 8/8 全绿）已合入 `origin/main`（合并提交 `8a4ddba`）。
- 本轮分支：`wave47/saturn-megapool-extcodehash-and-inflow-taxonomy`（基于合并后的 `origin/main` `8a4ddba`；未改动本地主工作区并行未提交变更）
- 核心代码提交：
  - `d65d99d` — `feat(contracts): add 4-way Saturn-1 EXTCODEHASH dispatch to inventory and atomic burn executors`
  - `1825bd4` — `feat(reth,pbs): wire Wave 47 4-way canonical EXTCODEHASH constants and atomic canonical drill mode`
  - `2af5a7a` — `feat(reth,radar): add multi-source inflow taxonomy probe and wire 14th radar artifact`
  - `0457fdd` — `test(contracts): assemble EIP-1167 Megapool proxy via typed bytes10/bytes15 for secret-scanner clarity`
- GitHub Actions CI：[`52786297224`](https://github.com/vimday/oasis-agent/actions/runs/52786297224)（`0457fdd`，**首次推送 4/4 全绿**，连续 **21 个 Wave 27–47 全绿通关**：`Rust fastpath kernel` `56s`、`Solidity hook` `1m54s`、`Profit-engine deployment confinement` `2m20s`、`Python safety and accounting` `21m0s`）
- 权限与资金边界：**`execution_eligible: false`、`release_permitted: false`、`promotion_evaluated: false`、`counts_toward_direct_5bps_gate: false`**。本轮未部署合约、未签名广播主网交易、未产生付费 RPC 支出（`rpc_cost_usd_micros = 0`），原直连三池静态 **5 bps** 验收门禁严格未变。

## 1. 工程升级清单（三路零冲突并行交付）

### A. 全双执行器四路 Rocket Pool / Saturn-1 零 `SLOAD` 规范 `EXTCODEHASH` 统一分发（`d65d99d`、`0457fdd`）

- [OasisInventoryBurnExecutor.sol](../../contracts/src/OasisInventoryBurnExecutor.sol)（运行字节码 **`13,129 B`**，距 EIP-170 `24,576 B` 留有 **`11,447 B`** 裕量；[OasisInventoryBurnExecutor.t.sol](../../contracts/test/OasisInventoryBurnExecutor.t.sol) **49/49** 通过）与 [OasisAtomicRethBurnExecutor.sol](../../contracts/src/OasisAtomicRethBurnExecutor.sol)（运行字节码 **`22,147 B`**，留有 **`2,429 B`** 裕量；[OasisAtomicRethBurnExecutor.t.sol](../../contracts/test/OasisAtomicRethBurnExecutor.t.sol) **70/70** 通过；全合约套件 **286** 测全过，Slither `--fail-pedantic` **0 告警**）：
  - 在既有单槽 `_hotConfig` 上零新增存储槽、零构造函数改动，双执行器全 **13 条入口**（5 条库存入口含 `33B/53B/73B` `fallback()` + 8 条原子入口含 `Ekubo` 与 `wstETH` 两跳结构体及紧凑路径）统一支持 opt-in `setAllowCanonicalMinipoolCodehash(bool)`（缺省 `false`），按单次 `extcodehash(target)` 零 `SLOAD` 识别全部四类以太坊主网 Rocket Pool 规范资金源并自动路由正确调用选择器：
    - `ROCKET_MINIPOOL_V3_CODEHASH`（`0x26d864293ab640d5742c797a7a66b01cfea8120ebc91dcb773099e5c7dfbb543`，`45 B`）→ `distributeBalance(true)`（`0x54efc6e5`，`36 B`）
    - `ROCKET_MINIPOOL_LEGACY_CODEHASH`（`0x1d30a769f76826622a936e725cb5d8eb20fa652d4253065a04e652b80656bea1`，`3,816 B`）→ `distributeBalance(true)`（`0x54efc6e5`，`36 B`）
    - `ROCKET_MEGAPOOL_CODEHASH`（`0xe8d97189e33a5a6c83d266e9d6c44cdaa1d95c32db285f27291e091f1f5c74e9`，`45 B` Saturn-1 代理）→ `distribute()`（`0xe4fc6b6d`，`4 B`）
    - `ROCKET_NODE_DISTRIBUTOR_CODEHASH`（`0x3b1aaa01cac7fbe54249b003e6e10ec7ba7c6c7247e8fd18220e455b62a20ea3`，`288 B`）→ `distribute()`（`0xe4fc6b6d`，`4 B`）
  - 手动白名单（`approvedMinipools`）与四路规范字节码哈希在分发选择器判定上完全一致，严格拒绝 EOA、空码及非规范任意合约调用。

### B. Python 四路规范常量、原子规范演练开关与 Megapool / NodeDistributor 来源溯源（`1825bd4`）

- [reth_arbiter_pbs.py](../../src/oasis_agent/fastpath/reth_arbiter_pbs.py)、[run_reth_dynamic_pbs_drill.py](../../scripts/run_reth_dynamic_pbs_drill.py)、[test_reth_arbiter_pbs.py](../../tests/unit/test_reth_arbiter_pbs.py) 与 [test_reth_dynamic_pbs_drill.py](../../tests/unit/test_reth_dynamic_pbs_drill.py)（**64/64** 编译态 ABI 与 Anvil E2E 全通过、**0 跳过**，`mypy --strict` 0 错）：
  - 导出 `ROCKET_MEGAPOOL_CODEHASH`、`ROCKET_NODE_DISTRIBUTOR_CODEHASH`、`CANONICAL_ROCKET_INFLOW_CODEHASHES` 与 `CANONICAL_ROCKET_DISTRIBUTE_NOARG_CODEHASHES` 真源常量；
  - 演练脚本新增 opt-in `--atomic-allow-canonical-minipool-codehash`（跳过 `setApprovedMinipool` 写入直接验证原子执行器零 `SLOAD` 路径），并在 `fork_provenance.minipools_provenance` 中自动标注每座目标合约的 `canonical_inflow_kind`（`minipool_v3` / `minipool_legacy` / `megapool` / `node_distributor`）、`code_keccak256`、`is_canonical_rocket_inflow` 与 `uses_distribute_noarg`。

### C. 6,000 块 `rETH.EtherDeposited` 全源资金谱系只读探针与第 14 类封签雷达产物（`2af5a7a`）

- 新增 [probe_reth_inflow_taxonomy.py](../../scripts/probe_reth_inflow_taxonomy.py) 与 [test_probe_reth_inflow_taxonomy.py](../../tests/unit/test_probe_reth_inflow_taxonomy.py)（schema `oasis.reth-inflow-taxonomy-probe.v1`，**34/34** 通过、`mypy --strict` 0 错）：
  - 经 `RocketStorage` 动态解析 `RocketTokenRETH`、`RocketMinipoolManager`、`RocketMegapoolManager`、`RocketDepositPool` 与 `RocketSmoothingPool`，通过固定窗口 `eth_getLogs` + `Multicall3`（`getMinipoolExists` + `getMegapoolDeployed` + `eth_getCode` 规范 `keccak256` 校验）将每笔 `EtherDeposited` 严格互斥地归入 7 类资金源（`megapool`、`node_distributor`、`minipool_full_exit`、`minipool_rewards_sweep`、`deposit_pool`、`smoothing_pool`、`other`），并统计同笔交易捆绑销毁（`same_tx_burn_bundled`）、同块 `H+0` 销毁（`same_block_burn`）与全窗 Wei 守恒。先预检最坏 RPC 预算并在原 SQLite 账本 I/O 前预留、零重试。
- [run_opportunity_radar.py](../../scripts/run_opportunity_radar.py)、[routers_radar.py](../../src/oasis_agent/server/routers_radar.py) 与 [radar.js](../../src/oasis_agent/server/static/radar.js)（**904/904** 雷达/API/前端测试通过，12 模块 0 `innerHTML`）：接入第 14 类可选封签产物 `--reth-inflow-taxonomy-json`（`reth_inflow_taxonomy` + `reth_inflow_taxonomy_sha256`，清单扩展至 **23 项**），6 条 `/api/v1/radar/*` 路由在篡改时全量 fail-closed 返回 HTTP `503`。

## 2. Aleph 四项真实以太坊主网实证与重大结构发现（全部 `USD 0`）

### A. Proof 1A：全三执行器在主网分叉块 `26,744,162` 零 `SLOAD` 规范 `EXTCODEHASH`（V3 Minipools，`c78b4346…`）

- Docker Osaka Anvil 主网分叉（`fork_block = 26,744,162`，`0x14573264…`，PublicNode `USD 0`，**零 `setApprovedMinipool` 写盘**，两座真实主网 V3 minipool `0x00015e9c…`、`0x94107651…` 各注资 `0.5 ETH`，`real_state_only = false`），全三路径 `status = 1`、`0 wei` 残差、`0` 自竞价冲突（拦截 `4` 次）：

| 执行器 | `0d` Gas | `1d` Gas（相对 Wave 44 节省 / 首座实测增量） | `2d` Gas（相对 Wave 44 节省 / 次座边际） | `rETH` 抵押注入 |
| --- | ---: | ---: | ---: | ---: |
| `inventory` (`raw_fallback`) | **`147,104`** (`33 B`, `-371`) | **`196,711`** (`53 B`, **`-2,245`** / `+49,607`) | **`239,442`** (`73 B`, **`-4,446`** / **`+42,731`**) | `0.356250 / 0.712500 ETH` |
| `atomic_ekubo` (`Packed/Packed1`) | **`192,718`** (`100 B`, `-48`) | **`242,253`** (`132 B`, **`-2,059`** / `+49,535`) | — | `0.356250 ETH` |
| `atomic_wsteth_two_hop` (`Packed/Packed1`) | **`264,322`** (`164 B`, `+12`) | **`313,824`** (`196 B`, **`-2,044`** / `+49,502`) | — | `0.356250 ETH` |

### B. Proof 1B：真实主网 185 验证者 Saturn-1 Megapool 全三执行器实链通关（块 `26,744,162`，`c0d3de99…`）

- 靶标为以太坊主网真实部署运行的 185 验证者 Saturn-1 Megapool `0x2a5552663e53a6b807c3615a625496f265cc0774`（45 B EIP-1167 代理，`code_keccak256 = 0xe8d97189e33a5a6c83d266e9d6c44cdaa1d95c32db285f27291e091f1f5c74e9`，`canonical_inflow_kind = megapool`，`uses_distribute_noarg = true`，分叉前原始余额 `0.362232 ETH`，叠加 `+0.5 ETH` 合成测试资金后 `0.862232 ETH`，**零 `setApprovedMinipool` 写盘**）：
- 三大执行器全部通过零 `SLOAD` `EXTCODEHASH` 自动识别 Saturn-1 Megapool 并自动分发 **`distribute()`（`0xe4fc6b6d`）**，单笔向 `RocketTokenRETH` 注入 **`0.376250 ETH`** 抵押并完成全额清算（`status = 1`、`zero_wei_residuals = true`），首次精确测得真实主网 `RocketMegapool.distribute()` 在 Osaka EVM 下的增量 Gas：

| 执行器 | `0d` Gas | `1d`（真 Saturn-1 Megapool）Gas | **实测 `RocketMegapool.distribute()` 增量** | `rETH` 抵押注入 |
| --- | ---: | ---: | ---: | ---: |
| `inventory` (`fallback_raw_1d`) | `147,104` | **`301,246`** (`53 B`) | **`+154,142 gas`** | `0.376250 ETH` |
| `atomic_ekubo` (`Packed1`) | `192,718` | **`346,797`** (`132 B`) | **`+154,079 gas`** | `0.376250 ETH` |
| `atomic_wsteth_two_hop` (`Packed1`) | `264,322` | **`418,368`** (`196 B`) | **`+154,046 gas`** | `0.376250 ETH` |

### C. Proof 2：主网 6,000 连续块（~20 小时）`rETH.EtherDeposited` 全源资金谱系实证（`820562ac…`，`21` 次免费 RPC / `USD 0`）

- 窗口：`26,738,170..26,744,169`（`to_block_hash = 0x05d27948…`，`evidence_digest_sha256 = 7c13c569…`），共捕获 **`527` 笔 `EtherDeposited` 事件（`173` 个独立发送方）合计 `491.775705883116342276 ETH`** 与 **`373` 笔 `TokensBurned` 事件合计 `491.775705883116342276 ETH`**——**`100.000000%` 逐 Wei 守恒（每一 Wei 流入均被立即烧空）**，且 **`other = 0 / 527`（`100.00%` 零盲区分类）**：

| 资金源类别 | 事件笔数（占比） | 独立合约数 | 流入 ETH 总额（占比） | 单笔最大 ETH | 同笔交易捆绑销毁率 | 同块 `H+0` 销毁率 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| **`megapool`（Saturn-1 `distribute()`）** | **`454` (`86.14%`)** | **`105`** | `11.340204 ETH` (`2.30%`) | `0.211336 ETH` | **`454/454` (`100.00%`)** | `454/454` (`100.00%`) |
| **`node_distributor`（`distribute()`）** | **`17` (`3.22%`)** | **`12`** | `0.413818 ETH` (`0.08%`) | `0.346506 ETH` | **`17/17` (`100.00%`)** | `17/17` (`100.00%`) |
| **`minipool_full_exit`（`>= 8 ETH`）** | **`20` (`3.79%`)** | **`20`** | **`480.011684 ETH` (`97.60%`)** | **`24.004459 ETH`** | `0/20` (`0.00%`) | **`20/20` (`100.00%`)** |
| `minipool_rewards_sweep`（`< 8 ETH`） | `35` (`6.64%`) | `35` | `0.000000 ETH` (`0.00%`) | `0.000000 ETH` | `0/35` (`0.00%`) | `7/35` (`20.00%`) |
| `deposit_pool` | `1` (`0.18%`) | `1` | `0.010000 ETH` (`0.00%`) | `0.010000 ETH` | `0/1` (`0.00%`) | `1/1` (`100.00%`) |
| `smoothing_pool` / `other` | `0` / `0` | `0` / `0` | `0` / `0` | `0` / `0` | — | — |
| **全源合计** | **`527` (`100%`)** | **`173`** | **`491.775706 ETH` (`100%`)** | **`24.004459 ETH`** | **`471/527` (`89.37%`)** | **`499/527` (`94.68%`)** |

- **关键结构结论（彻底重塑后 Saturn-1 时代策略路由）**：
  1. **全部 `471 / 471`（`100.00%`）同笔捆绑 `distribute + burn` MEV 交易均来自 `megapool`（`454` 笔、`105` 座活跃合约）与 `node_distributor`（`17` 笔、`12` 座合约）**，二者全部调用无参 `distribute()`（`0xe4fc6b6d`），合计贡献 `89.37%` 的 `EtherDeposited` 事件与 `11.754022 ETH`；经典 `< 8 ETH` minipool 奖励扫库在本 20 小时窗口内为 `0 ETH`、`0/471` 捆绑。
  2. **全部 ETH 流入体量的 `97.60%`（`480.0117 / 491.7757 ETH`）来自 `20` 笔 `minipool_full_exit`（单笔 ~`24 ETH`）**，且 **`20/20`（`100.00%`）均以非捆绑 `0d` 同块 `H+0` 回跑销毁收割**——印证双引擎策略分化：**高频捆绑引擎主攻 `105+` 座 Saturn-1 Megapool + `12+` 座 NodeDistributor（`+154.1k gas` 成本基准），大额体量引擎主攻 `0d` `24 ETH` 全额退出拆分回跑（`147.1k / 192.7k / 264.3k gas`）**。

### D. Proof 3：Wave 47 14 产物机会雷达与 FastAPI 6/6 篡改核验（`0 RPC`）

- 雷达输出 `opportunity-radar-wave47-14artifacts-taxonomy-20261230`（`radar_report_sha256 = a49918afc04d46bfec568e50a4d619500ee3156329cfb8e30312e8ef4a3ee29c`，清单扩展至 **`23` 项**含 `reth_inflow_taxonomy_sha256 = 820562ac…`）：
  - FastAPI 全部 **6/6** `/api/v1/radar/*` 路由实测 HTTP `200`；篡改 `reth_inflow_taxonomy.summary.distribute_noarg_events` 后全部 **6/6** 路由 fail-closed 返回 HTTP `503`。

## 3. 本地全量与安全验收结果（`0457fdd`）

| 验收项目 | 结果 |
| --- | --- |
| `make check`（含编译版 Rust 动态库 + Solidity + Ruff + Mypy + Pytest + 前端） | **通过**（Python **10,362** 测试 + **138** 子测试、Foundry **286** 合约测试、Rust **130** 测试、前端 **12** 本地模块，**0 跳过 / 0 失败**，仅保留 10 条既有 `os.fork()` 弃用提示） |
| Wave 47 核心 Python 文件 `mypy --strict --explicit-package-bases` | **0 错误** |
| `make contract-security-check`（Slither `--fail-pedantic`） | **0 告警**（115 合约 / 94 检测器） |
| `make security-check`（`pip-audit` + `bandit --ignore-nosec` + `check_secrets`） | **0 漏洞 / 0 问题**（**283,358 LOC**）/ 密钥门禁通过 |
| `make live-deployment-check profit-deployment-check` | **通过**（`execution_eligible: false`） |
| GitHub Actions CI ([`52786297224`](https://github.com/vimday/oasis-agent/actions/runs/52786297224)) | **首次推送 4/4 全绿**（连续 **21 个 Wave 27–47** 全绿） |

## 4. 下一步安全推进建议（Wave 48 · Saturn-1 Megapool / NodeDistributor 实时待领奖励扫描器与异构 Gas 调度校准）

1. 待 PR #15 文档 CI 全绿后复核并合入 `main`。
2. **Wave 48 三线推进（严格保持 `execution_eligible: false`、`release_permitted: false` 及原直连 5 bps 门禁隔离）**：
   - **路线 1 — Saturn-1 Megapool 与 NodeDistributor 实时只读 Multicall3 扫描器（`USD 0`）**：直接面向本轮谱系发现的 `105+` 座活跃 Megapool（经 `RocketMegapoolManager` 枚举）与活跃 `NodeDistributor`，单轮仅需 ~3–6 次免费 Multicall3 RPC 精确计算待分配 `rETH` 份额（扣除节点份/退款余额），捕捉下一块可捆绑触发的 `distribute()` 候选集合；
   - **路线 2 — `NodeDistributor.distribute()` 真实 Osaka Anvil Gas 基准 + 异构成本调度器校准**：在 Osaka Anvil 实测真实主网 `NodeDistributor.distribute()` Gas 增量，并将 `reth_minipool_scheduler.py` 升级为按目标合约类型区分边际成本（Saturn-1 Megapool `+154,142 gas` vs 经典 V3 Minipool `+49,607 / +42,731 gas` vs NodeDistributor 实测值）的异构贪心背包优化器；
   - **路线 3 — `0d` `24 ETH` 全额退出鲸鱼多池拆分回跑建模与第 15 类封签雷达产物**：针对占 `97.60%` 流入体量的 `24 ETH` `minipool_full_exit` 场景，将多池联合拆分（Ekubo + `wstETH` 两跳 + 库存）与实测 Megapool 扫描快照接入只读机会雷达。
