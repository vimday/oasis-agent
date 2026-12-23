# Wave 10 核验记录：Ekubo 实时 `sload` 报价、零库存原子执行合约、7 天活动刷新与线上 CI 修复（2026-12-23）

- **日期**：2026-12-23
- **关联代码提交**：`b14c375`、`0dfb40c`、`b8c22d1`、`e1ed601`、`e5b95db`、`060c7d5`
- **权限与安全边界**：全程离线 / 本地及 Docker Anvil 主网分叉 / 免费只读公共 RPC（USD 0，零付费额度消耗），无任何真实私钥读取、签名或主网广播；所有合约回放仅使用运行期 `Account.create()` 临时测试私钥，且全部报告保持 `execution_eligible: false`、`release_permitted: false`。

---

## 一、变更清单

1. **离线 7 天活动聚合刷新与 Phase 1 Go/No-Go 门禁仪表盘（`b14c375`、`e5b95db`）**
   - [refresh_reth_burn_campaign_analytics.py](../../scripts/refresh_reth_burn_campaign_analytics.py)
   - [test_refresh_reth_burn_campaign_analytics.py](../../tests/unit/test_refresh_reth_burn_campaign_analytics.py)
   - 纯离线零 RPC 聚合基础面板与前瞻活动各轮次切片（全量原始证据 SHA-256 核验与零缺口强制校验），同步输出 `competition.json`、紧锚定 `40 bps` / 实证 Ekubo `136 bps` 双 EV 胜率网格、逐切片漂移表及 4 项 Phase 1 Go/No-Go 门禁进度（`oasis.reth-burn-campaign-dashboard.v1`）。
2. **Ekubo Core 实时 `sload()` 报价与编译版 Rust 内核线上 0-wei 交叉核验（`0dfb40c`、`060c7d5`）**
   - [ekubo_math.py](../../src/oasis_agent/fastpath/ekubo_math.py)、[test_ekubo_math.py](../../tests/unit/test_ekubo_math.py)
   - [reth_shadow_monitor.py](../../src/oasis_agent/fastpath/reth_shadow_monitor.py)、[test_reth_shadow_monitor.py](../../tests/unit/test_reth_shadow_monitor.py)
   - [run_reth_burn_live_shadow.py](../../scripts/run_reth_burn_live_shadow.py)
   - 将 Ekubo Core（`0x00000000000014aa86c5d3c41765bb24e11bd701`、`poolId = 0x964a1828…`，`0.05%` 费率）单槽 `ExposedStorage.sload()`（`0x380eb4e0`，`CoreStorageLayout.poolStateSlot(poolId) == poolId`）作为第 18 条子调用并入单次 `Multicall3.aggregate3`；同时支持 `--use-rust-kernel` 将每块决策实时与编译版 `liboasis_core` 做逐 wei 校验并记录延迟。
   - **实盘只读捕获并修复的关键缺陷（`060c7d5`）**：首轮主网实时影子（`26,694,284–26,694,289`）实测发现 `0xed832830` 实为瞬态存储 `ExposedStorage.tload()`（锁外恒返回 `0`），随即比对 `EkuboProtocol/evm-contracts` 的 `ExposedStorageLib.sol` 与主网 `eth_call` 验证为 `keccak256("sload()")[:4] == 0x380eb4e0`，修复后次轮实时影子 5 场所全部 `usable: true`。
3. **Two-Zone 零库存、零闪电贷费纯原子执行合约与主网分叉回放（`b8c22d1`）**
   - [OasisAtomicRethBurnExecutor.sol](../../contracts/src/OasisAtomicRethBurnExecutor.sol)
   - [OasisAtomicRethBurnExecutor.t.sol](../../contracts/test/OasisAtomicRethBurnExecutor.t.sol)
   - [run_atomic_reth_burn_fork_replay.py](../../scripts/run_atomic_reth_burn_fork_replay.py)
   - [test_run_atomic_reth_burn_fork_replay.py](../../tests/unit/test_run_atomic_reth_burn_fork_replay.py)
   - 同时支持 Ekubo Core（`executeAtomicBurnEkubo` / `locked_6416899205` 选择器 `0x00000000`：`lock -> swap(132B) -> withdraw(60B) -> burn -> pay`）与 Uniswap v4 `PoolManager`（`executeAtomicBurnUniV4` / `unlockCallback` `0x91dd7346`），单槽位打包 `_hotConfig` + EIP-1153 瞬态重入锁与一次性回调门禁（热路径零持久 `SSTORE`），禁止非零 Ekubo 扩展地址。
   - **主网真实字节码 EVM 发现**：真实主网 Ekubo Core 字节码（`ekubo_code_sha256 = 07ac2b23…`）在区块 `26,676,074` 处执行 **EIP-7939 `CLZ`（`0x1e`，Osaka 硬分叉）**，在 Cancun 模式下触发 `invalid opcode`，因此主网分叉默认采用 `--hardfork osaka`（兼容 `--hardfork cancun` 离线演练）。
4. **线上 GitHub Actions CI 双并发竞态根因修复（`e1ed601`）**
   - [base_newheads.py](../../src/oasis_agent/evidence/base_newheads.py)、[test_base_mixed_snapshot.py](../../tests/unit/test_base_mixed_snapshot.py)
   - [test_live_receipt_process_recovery.py](../../tests/unit/test_live_receipt_process_recovery.py)、[test_live_process_recovery.py](../../tests/unit/test_live_process_recovery.py)
   - 定位此前连续 8 次 CI 红灯全部来自 `Python safety and accounting` 的两个既有竞态：（1）`NewHeadsSession._fail()` 先触发 `stop_state.set()` 后写 `STOP.json`（含 `os.fsync`），导致 Linux CI 主线程唤醒瞬间读不到 `STOP.json`（8/8 必现）；（2）崩溃恢复单测在 `SIGKILL` 子进程后复用了同一个 `multiprocessing.Queue`，导致偶发底层信号量死锁与 `_queue.Empty`（3/8 偶现）。修复后线上 CI 连续两次全绿。

---

## 二、Aleph 实机与主网/分叉实测结果

### 1. 零 RPC 7 天活动看板刷新（Runs 0001–0006 + 基础 2 日面板）

- **本地留存报告**：`reports/research/reth-burn-campaign-dashboard-wave10-20261223/dashboard.json`
- **`dashboard_sha256`**：`5ca27fd5a34a97655c6d19b6d590996a47b93e1fb0ccb6539261a08b7c69a378`
- **`merged_panel_sha256`**：`9e0cba0896e7eab4dcaccea4ee13c20697271bcfa939005bd52a4934addc48c2`
- **连续覆盖**：`7` 个切片，**`17,569` 个零断点连续主网区块（`26,675,912–26,693,480`）**，`gaps: []`，**`763` 次 burn**、**`157` 笔完整收据**、`49` 个独立 burner（`HHI = 1,531 bps`），累计消耗免费活动配额 `114 / 3,500`（`3.26%`）。
- **竞争份额漂移**：`0x000000003f64…`（唯一 `inventory_like`）全窗口份额 `32.63%`（`249 / 763`）；高 `baseFee`（`>= 0.2 Gwei`）合并份额 **`56.57%`**（`86 / 152`），最新切片 Run 0006（中位 `baseFee = 0.1707 Gwei`）高 `baseFee` 份额升至 **`70.00%`**（`14 / 20`）。
- **Phase 1 Go/No-Go 门禁状态**：`PHASE1_IN_PROGRESS`（**`1 / 4` 通过**）：
  - `zero_gaps`：**PASS**（0 缺口，全量证据哈希核验通过）
  - `target_burns_1500`：`763 / 1,500`（`50.86%`）
  - `high_base_fee_traces_30`：`8 / 30`（其中 `inventory_like` `4 / 10`）
  - `campaign_runs_completed`：`6 / 84`（`7.14%`，预算使用率 `3.25%`）
- **双 EV 标定网格（`201,968` 轻库存 vs `227,000` 原子，`delta = 25,032` gas）**：
  - 实证 Ekubo `136 bps` + 实测贿赂曲线：`14 / 24` 格准入（`8` 格 `light_inventory`、`6` 格 `pure_atomic`、`10` 格 `reject`，其中高 `baseFee` 轻库存占优 `5` 格）。
  - 紧锚定 `40 bps` 静态压测：`20 / 24` 格准入（`20` 格 `pure_atomic`、`0` 格 `light_inventory`、`4` 格 `reject`）。

### 2. Docker Osaka Anvil 主网分叉零库存原子套利实测（区块 `26,676,074`）

- **真实链上锚定**：主网 `ekubo_only` 赢家交易 `0x582d7584…`（`309,660` gas，3 个 minipool）的精确父块 `26,676,074`（`fork_block_hash = 0xd676134a…`），真实 Ekubo Core 字节码 `07ac2b23…` + 真实 Rocket Pool `rETH` 字节码 `77d2fa69…` + 真实 3 个 minipool 合约；执行合约起始余额 **`0 wei` ETH 且 `0 wei` rETH**（`zero_inventory_start: true`），EIP-2930 访问列表 `14` 地址 / `61` 槽位。
- **逐 wei 结算核对**：应付 Ekubo `20,970,089,299,116,378 wei` ETH → 换得并销毁 `18,066,880,687,236,833 wei` rETH → 赎回 `21,285,588,449,271,062 wei` ETH → 毛利 **`315,499,150,154,684 wei`**，`TokensBurned` 与 Ekubo 匿名 `log0` 全部核验通过，原生 / 运营者 / `coinbase` / rETH / 日志残差全部 **`0 wei`**：

| 场景 | 报告哈希 (`report_sha256`) | Gas 实测 | 相对无守卫 `0x582d7584` (`309,660`) | `coinbase` 贿赂 | 合约净留存 ETH | 全不变量 |
| --- | --- | ---: | ---: | ---: | ---: | :---: |
| `bribe = 0`（优先费模式） | `25182de8…` | **`328,634`** | `+18,974`（含 Two-Zone + 3-minipool 白名单） | `0 wei` | `+315,499,150,154,684 wei` | `true` |
| `bribe = 0.0001 ETH` | `30f3f973…` | **`335,664`** | `+26,004` | `100,000,000,000,000 wei` | `+215,499,150,154,684 wei` | `true` |

### 3. 主网实时影子（Ekubo `sload()` + UniV4 + UniV3 + 编译版 Rust `--use-rust-kernel`）

- **首轮诊断留存**：`reports/research/reth-burn-live-shadow-wave10-20261223/shadow_report.json`（区块 `26,694,284–26,694,289`，`report_sha256 = f5fe470c…`，`21 / 40` 免费请求，`fault: null`）——实时暴露 `0xed832830` 为 `tload()`。
- **修复后主网实测**：`reports/research/reth-burn-live-shadow-wave10-ekubo-live-20261223/shadow_report.json`（区块 `26,694,373–26,694,378`，`report_sha256 = 97c539c5c9632f4bd7bef385591370f7d418b5edbe07b0dc78d45d5ddbae56b1`，`21 / 40` 免费请求，`fault: null`，USD 0）：
  - 单次 `Multicall3` 同时解出全部 **5 个主网场所**（区块 `26,694,373`，`rETH/ETH = 1.178355`）：
    - `univ4_eth_reth_e8cd99d0`：`eff = 1.164846`（`114 bps`，`L = 31.19`）
    - `univ4_eth_reth_c1acf514`：`eff = 1.164994`（`113 bps`，`L = 3,644.12`）
    - `univ3_500`：`eff = 1.165963`（`105 bps`，`L = 37.55`）
    - **`ekubo_eth_reth_964a1828`**：`tick = -153,471`、`L = 3,366.82`、现货 `1.165873`、**`eff = 1.166456`（`101 bps`）**（`0.05%` 费率且深度较 `e8cd99d0` / `univ3_500` 高约 `100×`）
    - `univ3_100`：`eff = 1.168467`（`84 bps`，`L = 32,424.06`）
  - **Rust 内核实时交叉核验（`liboasis_core.so`）**：**`6 / 6` 块全部参与计算，`rust_parity_mismatches = 0`**，均值 **`96 µs`** / 最大 **`113 µs`**。

---

## 三、全量门禁与线上 CI 验证

| 门禁 | 环境 | 结果 | 摘要 |
| --- | --- | :---: | --- |
| `make rust-check` | 本机 | 通过 | `cargo fmt`、`clippy -D warnings`、Rust `48/48` |
| `make check`（含修复后回归） | 本机 | 通过 | `compileall`、`ruff`（`1,088` 文件）、`mypy src`（`421` 文件）、`pytest` **`7,524 passed, 138 subtests passed`**、`check_dashboard`（`10` 模块）、Foundry `FOUNDRY_PROFILE=ci forge test`（含 `OasisAtomicRethBurnExecutorTest` `13/13`）、`forge lint` `0` 警告 |
| `make security-check` | 本机 | 通过 | `pip-audit`、`bandit -ll`（`185,273` LOC，0 中高危）、`scripts.check_secrets` |
| `make contract-security-check` | 本机 | 通过 | Slither `111` 合约 / `94` 检测器 `0` Low+；`OasisAtomicRethBurnExecutor.sol` `--fail-pedantic` **0 告警含 INFO** |
| `make profit-deployment-check` + ABI E2E | 本机 | 通过 | `verify_profit_compose` `passed: true`；`OASIS_REQUIRE_FOUNDRY_ARTIFACTS=1` `37/37` 通过 |
| Aleph Wave 10 回归 | Aleph Linux x86_64 | 通过 | `72 passed, 1 skipped` + `060c7d5` 后 `26/26` 通过 |
| GitHub Actions CI (`51381587191` / `e5b95db`) | `ubuntu-latest` | **全绿 (4/4)** | `Rust fastpath kernel`、`Solidity hook`、`Profit-engine deployment confinement`、`Python safety and accounting` 全部 `success` |
| GitHub Actions CI (`51385992254` / `060c7d5`) | `ubuntu-latest` | **全绿 (4/4)** | 全部 4 个 job `success` |

---

## 四、未决阻塞与下一步安全动作

- **Phase 1 数据门禁尚未凑齐**：当前 `763 / 1,500` burn、`8 / 30` 高 `baseFee`（`>= 0.2 Gwei`）贿赂 trace、`6 / 84` 前瞻切片，需继续在 Aleph 上按原只读账本低频推进 7 天前瞻采集并补采高 `baseFee` 分层 trace。
- **深度感知报价**：主网实时影子显示小深度 UniV4 池（`e8cd99d0`，`L = 31.19`）边际现货优于深池 Ekubo（`L = 3,366.82`），下一步可在离线/只读阶段将 `size_reth_wei` 滑点冲击纳入 Ekubo/UniV4 排序，避免对大单高估薄池可执行价差。
- **不授予实盘资金权限**：所有结果仍限定于离线、分叉模拟与只读影子验证（`execution_eligible: false`、`release_permitted: false`）。
