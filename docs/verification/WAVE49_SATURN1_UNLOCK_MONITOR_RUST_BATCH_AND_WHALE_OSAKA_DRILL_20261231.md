# Wave 49 · PR #16 主干合入、Saturn-1 退锁验证者 BLS 公钥与蓄能速率监控（`69/69` 公钥、`11.79 ETH` 锁仓）、编译态单 FFI 三类异构 Rust 调度核（`2.72×` 零误差）、24 ETH 鲸鱼 Osaka 实链 5 策略对照与 17 产物雷达

- 日期：2026-12-31
- 主干合入记录：PR [#16](https://github.com/vimday/oasis-agent/pull/16)（Wave 48，代码 CI [`52799691168`](https://github.com/vimday/oasis-agent/actions/runs/52799691168) 4/4 全绿、PR 检查 8/8 全绿）已合入 `origin/main`（合并提交 `b067477`）。
- 本轮分支：`wave49/saturn-unlock-multisplit-osaka-and-radar`（基于合并后的 `origin/main` `b067477`；未改动本地主工作区并行未提交变更）
- 核心代码提交：
  - `bc3bded` — `feat(reth): add head-to-head 24 ETH whale full-exit Osaka Anvil execution drill`
  - `0cfd4c0` — `feat(rust,reth): add compiled single-FFI 3-class heterogeneous k=0..8 batch scheduler kernel`
  - `68ebf1e` — `feat(reth,radar): add Saturn-1 exit-unlock validator monitor and wire 16th & 17th radar artifacts`
- GitHub Actions CI：[`52882907568`](https://github.com/vimday/oasis-agent/actions/runs/52882907568)（`68ebf1e`，**首次推送 4/4 全绿**，连续 **23 个 Wave 27–49 全绿通关**：`Rust fastpath kernel` `56s`、`Profit-engine deployment confinement` `2m22s`、`Solidity hook` `2m40s`、`Python safety and accounting` `20m16s`）
- 权限与资金边界：**`execution_eligible: false`、`release_permitted: false`、`promotion_evaluated: false`、`counts_toward_direct_5bps_gate: false`**。本轮未部署合约、未签名广播主网交易、未产生付费 RPC 支出（`rpc_cost_usd_micros = 0`），原直连三池静态 **5 bps** 验收门禁严格未变。

## 1. 工程升级清单（三路零冲突并行交付）

### A. Saturn-1 `Pending validator exit` 解锁与验证者 BLS 公钥/蓄能速率监控及第 16/17 类封签雷达产物（`68ebf1e`）

- 新增 [probe_reth_saturn_exit_unlocks.py](../../scripts/probe_reth_saturn_exit_unlocks.py) 与 [test_probe_reth_saturn_exit_unlocks.py](../../tests/unit/test_probe_reth_saturn_exit_unlocks.py)（schema `oasis.reth-saturn-exit-unlock-probe.v1`，**29/29** 通过、`mypy --strict` 0 错）：
  - 吸收封签 Wave 48 扫描基线（`oasis.reth-saturn-inflow-scan.v1`），在固定确认块通过 `Multicall3` 批量查询全部观察 Megapool 的 9 项链上状态（含 `getExitingValidatorCount()` 与 `getLockedValidatorCount()`），按 `getValidatorInfo(uint32)`（14 字 448 B）枚举全部验证者并核对计数一致，再通过 `getValidatorInfoAndPubkey(uint32)`（576 B，偏移 `480`、长度 `48`）抓取全部退出验证者 48 B BLS 公钥，并扫描增量区块区间内的 `RocketTokenRETH.EtherDeposited` 与 `TokensBurned` 实时解锁日志，计算相对基线的精确整数蓄能增速（`protocol_share_per_1000_blocks_wei`）与解锁紧迫度排序。原 SQLite 账本 I/O 前预留、零重试、单次停机。
- [run_opportunity_radar.py](../../scripts/run_opportunity_radar.py)、[routers_radar.py](../../src/oasis_agent/server/routers_radar.py) 与 [radar.js](../../src/oasis_agent/server/static/radar.js)（**1,002/1,002** 雷达/API/前端/解锁探针测试通过，12 模块 0 `innerHTML`）：
  - 接入第 **16** 类可选封签产物 `--reth-whale-exit-split-json`（`reth_whale_exit_split` + `reth_whale_exit_split_sha256`）与第 **17** 类 `--reth-saturn-exit-unlocks-json`（`reth_saturn_exit_unlocks` + `reth_saturn_exit_unlocks_sha256`），清单扩展至 **26 项**；任意篡改触发 6 条 `/api/v1/radar/*` 路由全量 fail-closed 返回 HTTP `503`。

### B. 编译态单 FFI 三类异构 `k=0..8` Pareto 子集批量调度 Rust 内核（`0cfd4c0`）

- 新增 [reth_minipool_batch.rs](../../crates/oasis-core/src/reth_minipool_batch.rs) 并接线 [lib.rs](../../crates/oasis-core/src/lib.rs)、[ffi.rs](../../crates/oasis-core/src/ffi.rs)、[bridge.py](../../src/oasis_agent/fastpath/bridge.py)、[reth_minipool_scheduler.py](../../src/oasis_agent/fastpath/reth_minipool_scheduler.py) 与 [test_reth_minipool_scheduler.py](../../tests/unit/test_reth_minipool_scheduler.py)（Rust **139** 测含 9 项新测全通过、Clippy `-D warnings` 0 告警；Python 58 测全通过、`mypy --strict` 0 错）：
  - 新增纯定点数 `U256`/`U512` 零浮点单次 FFI 入口 `oasis_schedule_reth_heterogeneous_batch_json`（`oasis.rust-reth-heterogeneous-batch.v1`），在 Rust 进程内存内直接调用 `reth_joint_block::evaluate_reth_joint_block_size_sweep` 并执行完整三类（`minipool_v3` / `megapool` / `node_distributor`）首冷开销核算、Pareto 支配剪枝与规范 `schedule_sha256` 封签，消除子集间 JSON 往返开销并与 Python `schedule_heterogeneous_inflow_batch` 达成 **bit-exact `schedule_sha256` / 0 wei 误差对齐**。

### C. 真实主网 `24 ETH` 鲸鱼全额退出 Osaka Anvil 五策略同态实链演练（`bc3bded`）

- 新增 [run_reth_whale_exit_osaka_drill.py](../../scripts/run_reth_whale_exit_osaka_drill.py) 与 [test_run_reth_whale_exit_osaka_drill.py](../../tests/unit/test_run_reth_whale_exit_osaka_drill.py)（schema `oasis.reth-whale-exit-osaka-drill.v1`，**33/33** 含编译 ABI 校验与 19 项篡改矩阵全通过、`mypy --strict` 0 错）：
  - 在同一确认主网分叉块与完全相同 `evm_snapshot` / `evm_revert` 隔离状态下，向 `RocketTokenRETH` 注入 `24.004459450665000000 ETH` 合成全额退出抵押（诚实标注 `real_state_only: false`），通过实链 `eth_call` 零模型误差完成最优规模求解与边际注水拆分，同态实链执行 5 项 `0d` 策略（`atomic_ekubo_single_0d`、`atomic_wsteth_two_hop_0d`、`atomic_tri_split_0d`、`inventory_light_1_23_reth_0d`、`inventory_full_whale_0d`），逐笔校验 `status == 1`、单笔 `TokensBurned`、零残差与多档 `baseFee` 下按实链重置成本折算的净利对比。

## 2. Aleph 四项真实以太坊主网实证与核心发现（全部 `USD 0`）

### A. Proof 1：主网块 `26,747,144`（较 Wave 48 推进 `+2,627` 块 / ~8.8 小时）退锁验证者 BLS 公钥与蓄能增速实测（`c09c2004…`，`23` 次免费 RPC / `USD 0`）

- 基线块 `26,744,517`（`afd1d4fb…`）→ 块 `26,747,144`（`0xcebc0ba1…`）：4 座观察 Megapool 均仍在 `exit_locked` 状态，**全部 `69 / 69`（`100%`）退出中验证者 48 B BLS 公钥链上完整捕获**，总锁仓 `rETH` 份额在 2,627 块内净增 **`+0.974642 ETH`（`10.817012 -> 11.791653 ETH`，总待领 `15.669971 ETH`）**：

| 解锁紧迫排名 | Megapool | 退出中 / 总验证者 | BLS 公钥捕获 | 当前 `rETH` 份额 | `+2,627` 块增量（速率 /1k 块） | 盈亏平衡 `baseFee` |
| ---: | --- | ---: | ---: | ---: | ---: | ---: |
| **1** | `0x5061840c…` | **`1` / 64** | `1/1` (`0xa49ed669…`) | **`0.199857 ETH`** | `+0.054747 ETH` (`+0.020840`) | `12.965 Gwei` |
| **2** | `0x3fe49eae…` | `8` / 167 | `8/8` | **`4.102327 ETH`** | **`+0.907213 ETH` (`+0.345342`)** | `266.139 Gwei` |
| **3** | `0x001026c7…` | `10` / 60 | `10/10` | `0.542132 ETH` | `+0.000000 ETH` | `35.170 Gwei` |
| **4** | `0x39c3911c…` | `50` / 798 | `50/50` | **`6.947336 ETH`** | `+0.012680 ETH` (`+0.004826`) | **`450.710 Gwei`** |

### B. Proof 2：真实主网分叉 Docker Osaka Anvil `24 ETH` 鲸鱼五策略同态实链通关（块 `26,747,144`，`b3fe6fbf…`）

- 全 5 策略均在同块快照隔离下实链结算通过（`all_strategies_passed = true`、`all_single_tokens_burned_verified = true`、`all_zero_wei_residuals = true`）：

| 策略 | 实链入口（Calldata） | 实测 Osaka Gas | 销毁 `rETH`（占用资本） | `0.05 Gwei` 净利 / vs 赢家 | `2.0 Gwei` 净利 / vs 赢家 |
| --- | --- | ---: | ---: | ---: | ---: |
| **`atomic_ekubo_single_0d`** | `executeAtomicBurnEkuboPacked` (`100 B`) | **`225,950`** | **`20.362686`** (`0`) | **`+0.474121 ETH`（赢家）** | **`+0.473681 ETH`（赢家）** |
| `atomic_tri_split_0d`（自动注水） | `executeAtomicBurnEkubo` (`356 B`) | `228,310` | `20.362686` (`0`) | `-0.000000 ETH` | `-0.000004 ETH` |
| `atomic_wsteth_two_hop_0d` | `executeAtomicBurnWstethTwoHopPacked` (`164 B`) | `334,495` | `20.362686` (`0`) | `-0.019297 ETH` | `-0.019508 ETH` |
| `inventory_light_1_23_reth_0d` | `fallback_raw_0d` (`33 B`) | `147,873` | `1.230000` (`1.23`) | **`-0.440637 ETH`（仅捕获 6%）** | **`-0.440480 ETH`** |
| `inventory_full_whale_0d` | `fallback_raw_0d` (`33 B`) | `147,921` | `20.362686` (`20.36`) | 含 `5 bps` 补库成本落后于零库存原子直烧 | 同左 |

- **重要实链流动性实证**：块 `26,747,144` 上 Ekubo `rETH/ETH` 池直接承接了全部 `20.36 rETH` 盈利深度（强制 70/15/15 分配给 UniV4/UniV3 的对照运行 `f2e8a10c…` 证实 UniV4/UniV3 单池在该块不足以承接 `3.05 rETH` 盈利拆单），因此实链边际注水算法自动收敛至 100% Ekubo 并凭借零库存 `100 B` 紧凑路径在 **`5/5` 全部 `baseFee` 档位（`0.05..2.0 Gwei`）胜出**，较对手 `1.23 rETH` 轻库存单笔多赚 **`+0.4406 ETH`**（>14×）。

### C. Proof 3：Aleph i7-13700 原生 Rust 单 FFI 三类异构 `k=0..8` 调度基准与零误差对齐（`0 RPC`）

| 场景 | 子集总数（支配剪枝后 Pareto 数） | Python 中位耗时 | **Rust 单 FFI 中位耗时** | **加速比** | `schedule_sha256` 逐位对齐 |
| --- | ---: | ---: | ---: | ---: | --- |
| `3cand_k3` | `8` (`8`) | `2.102 ms` | **`1.382 ms`** | **`1.52×`** | **True (`284d9d2a…`, 0 wei)** |
| `6cand_k6` | `64` (`21`) | `5.254 ms` | **`2.934 ms`** | **`1.79×`** | **True (`a5d19f82…`, 0 wei)** |
| **`12cand_k8`** | **`3,797` (`50`，剪枝 `3,747`)** | `19.547 ms` | **`7.182 ms`** | **`2.72×`** | **True (`d767e82d…`, 0 wei)** |

### D. Proof 4：Wave 49 17 产物 / 26 键雷达与 FastAPI 6/6 双重篡改核验（`0 RPC`）

- 雷达输出 `opportunity-radar-wave49-17artifacts-unlocks-20261231`（`radar_report_sha256 = e0979c87e1906d298541bd0d084788edab0ef5bab1f0b1205f08942907fd30b1`，清单扩展至 **`26` 项**含 `reth_whale_exit_split_sha256 = 5ba64382…` 与 `reth_saturn_exit_unlocks_sha256 = c09c2004…`）：
  - FastAPI 全部 **6/6** `/api/v1/radar/*` 路由实测 HTTP `200`；分别独立篡改第 16 产物（`reth_whale_exit_split.summary.events_modeled`）与第 17 产物（`reth_saturn_exit_unlocks.summary.still_exit_locked_count`）均触发 **6/6** 路由全量 fail-closed 返回 HTTP `503`。

## 3. 本地全量与安全验收结果（`68ebf1e`）

| 验收项目 | 结果 |
| --- | --- |
| `make check`（含编译版 Rust 动态库 + Solidity + Ruff + Mypy + Pytest + 前端） | **通过**（Python **10,584** 通过 / 21 项沙箱 Unix 套接字跳过 / **138** 子测试、Foundry **286** 合约测试、Rust **139** 测试、前端 **12** 本地模块，仅保留 10 条既有 `os.fork()` 弃用提示） |
| Wave 49 核心 Python 文件 `mypy --strict --explicit-package-bases` | **0 错误** |
| `cargo clippy --all-targets -- -D warnings` & `cargo fmt --check` | **0 告警 / 通过** |
| `make contract-security-check`（Slither `--fail-pedantic`） | **0 告警**（115 合约 / 94 检测器） |
| `make security-check`（`pip-audit` + `bandit --ignore-nosec` + `check_secrets`） | **0 漏洞 / 0 问题**（**302,037 LOC**）/ 密钥门禁通过 |
| `make live-deployment-check profit-deployment-check` | **通过**（`execution_eligible: false`） |
| GitHub Actions CI ([`52882907568`](https://github.com/vimday/oasis-agent/actions/runs/52882907568)) | **首次推送 4/4 全绿**（连续 **23 个 Wave 27–49** 全绿） |

## 4. 下一步安全推进建议（Wave 50 · 信标链退出纪元精准倒计时、`Ekubo + wstETH Two-Hop` 跨池鲸鱼组合与 18 产物实链雷达集成）

1. 待 PR #17 文档 CI 全绿后复核并合入 `main`。
2. **Wave 50 三线推进（严格保持 `execution_eligible: false`、`release_permitted: false` 及原直连 5 bps 门禁隔离）**：
   - **路线 1 — 信标链公开 API（Beaconcha.in / PublicNode Beacon REST）退出纪元精确倒计时集成（`USD 0`）**：直接用本轮捕获的 `69/69` 个 48 B BLS 公钥查询其信标链状态（`active_exiting` / `exited_unslashed` / `withdrawable_epoch` 与实时退出余额），将 `0x5061840c…` 等 4 座锁仓 Megapool（`11.79 ETH`）从"退出计数"升级为**精确到 Slot / UTC 分钟级的解锁倒计时预测器**；
   - **路线 2 — 合约侧 `Ekubo Direct + wstETH Two-Hop` 鲸鱼联合拆分评估与 `reth-whale-exit-osaka-drill` 接入第 18 类封签雷达产物**：Proof 2 显示在块 `26,747,144` 上深水流动性集中在 Ekubo 直接池与 `wstETH` 两跳（均可吃满 `20.36 rETH`），验证在 `>= 30–100 ETH` 超大额多退出并发块下 Ekubo 直接 + `wstETH` 两跳双深池联合拆分相较单池的滑点边界，并将 `oasis.reth-whale-exit-osaka-drill.v1` 接入第 18 类封签雷达；
   - **路线 3 — 编译态 Rust 异构 `k=0..8` 内核热路径进一步降延迟**：在 Rust `reth_minipool_batch.rs` 中预解析固定池状态结构体，跳过每次子集调用重复反序列化/校验，将 12 候选 `k=0..8`（3,797 子集）中位耗时由 `7.18 ms` 进一步压低至 `< 2 ms`。
