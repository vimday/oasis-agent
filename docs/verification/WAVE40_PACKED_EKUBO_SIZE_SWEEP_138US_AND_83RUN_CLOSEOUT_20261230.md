# Wave 40 · PR #7 主干合入、`192,479 / 147,395 gas` 双紧凑执行器、`138 us` 7 档跨规模 Rust 扫核与 83 轮（`2,006.86 rETH`）实证

- 日期：2026-12-30
- 主干合入记录：PR [#7](https://github.com/vimday/oasis-agent/pull/7)（Wave 39，经对照 [REVIEW.md](../../REVIEW.md) 自审 `PR7_DIFF_CLEAN`，文档 CI [`52670937300`](https://github.com/vimday/oasis-agent/actions/runs/52670937300) 4/4 全绿）已合入 `origin/main`（合并提交 `2ee3eec`）。
- 本轮分支：`wave40/packed-ekubo-pbs-lib-and-size-sweep`（基于合并后的 `origin/main` `2ee3eec`；未改动本地主工作区并行未提交变更）
- 核心代码提交：
  - `7618940` — `feat(fastpath): add packed inventory PBS envelopes and Rust slim-verdict consensus gate`
  - `4e35334` — `feat(rust,fastpath): add single-FFI multi-size rETH burn-size & route sweep kernel`
  - `08d195b` — `perf(contracts,pbs): add 100B packed atomic Ekubo burn and drill sentinel=0/packed flags`
- GitHub Actions CI：[`52677225803`](https://github.com/vimday/oasis-agent/actions/runs/52677225803)（`08d195b`，**首次推送 4/4 全绿**，连续 **14 个 Wave 27–40 全绿通关**：`Rust fastpath kernel` `50s`、`Profit-engine deployment confinement` `1m43s`、`Solidity hook` `2m25s`、`Python safety and accounting` `19m26s`）
- 权限与资金边界：**`execution_eligible: false`、`release_permitted: false`、`promotion_evaluated: false`、`counts_toward_direct_5bps_gate: false`**。本轮未部署合约、未签名广播主网交易、未产生付费 RPC 支出（`rpc_cost_usd = 0`），原直连三池静态 **5 bps** 验收门禁严格未变。

## 1. 工程升级清单（三路零冲突并行交付）

### A. 100B 紧凑定宽原子 Ekubo 执行入口与 Osaka 双参数对照（`08d195b`）

- [OasisAtomicRethBurnExecutor.sol](../../contracts/src/OasisAtomicRethBurnExecutor.sol)、[OasisAtomicRethBurnExecutor.t.sol](../../contracts/test/OasisAtomicRethBurnExecutor.t.sol)（48/48 通过，含 10,000 轮 fuzz；Slither `--fail-pedantic` 0 告警；运行字节码 `22,361 B`，EIP-170 裕度 `2,215 B`）：
  - 在 100% 保持全部既有入口、回调、存储布局与安全守卫不变前提下，新增 0-minipool 固定宽度入口 `executeAtomicBurnEkuboPacked(bytes32 poolConfig, uint256 word0, uint256 word1)`（**100 B** calldata，较 356 B 动态结构体减少 **`-71.9%`**），保留位 `[255] == 0` 强校验、单次 `_hotConfig` SLOAD、EIP-1153 `nonReentrant` + 单次 `_CB_EKUBO` 回调闸门及 scratch-space 零扩张贿赂转账；Foundry 隔离单笔交易实省 **`-2,632 gas`**。
- [run_reth_dynamic_pbs_drill.py](../../scripts/run_reth_dynamic_pbs_drill.py) 与 [test_reth_dynamic_pbs_drill.py](../../tests/unit/test_reth_dynamic_pbs_drill.py)（24/24 通过，含双套真实编译 Osaka Anvil E2E）：
  - 新增 opt-in `--atomic-call-style {struct,packed}`（缺省 `struct`）与 `--inventory-sentinel-wei`（`0..1_000_000_000`，缺省 `1`），缺省参数下与 Wave 38/39 100% 逐字节兼容。

### B. 生产级打包轻库存 PBS 信封与亚百微秒精简裁决共识闸门（`7618940`）

- [pbs_bundle.py](../../src/oasis_agent/fastpath/pbs_bundle.py) 与 [test_pbs_bundle.py](../../tests/unit/test_pbs_bundle.py)：
  - 沉淀一等纯整数打包轻库存原语 `InventoryBurnPackedIntent`、`pack_inventory_burn_words`、`encode_inventory_burn_packed_calldata`（精确 68B `0x03bc8054` / 100B `0x63a44ce1`，与编译版 `OasisInventoryBurnExecutor.json` ABI 逐字节一致）与 `build_inventory_packed_bundle_envelope`（脱敏且结构禁绝 `eth_sendBundle`/`mev_sendBundle`）。
- [reth_arbiter_pbs.py](../../src/oasis_agent/fastpath/reth_arbiter_pbs.py) 与 [test_reth_arbiter_pbs.py](../../tests/unit/test_reth_arbiter_pbs.py)（16/16 通过，含真实编译 Rust 精简裁决 E2E）：
  - 新增 `RustJointVerdictBridge`、`verify_decision_with_rust_joint_verdict` 与 `select_and_lock_pbs_route` 锁前双引擎精简裁决闸门（任意分歧均在锁定 `AntiSelfBidLedger` 之前 fail-closed 抛出 `DualEngineArbitrationMismatchError`）。

### C. 单次 FFI 跨规模最优销毁量与路由扫描内核（`4e35334`）

- [reth_joint_block.rs](../../crates/oasis-core/src/reth_joint_block.rs)、[ffi.rs](../../crates/oasis-core/src/ffi.rs)、[bridge.py](../../src/oasis_agent/fastpath/bridge.py) 与 [test_rust_reth_joint_block_parity.py](../../tests/unit/test_rust_reth_joint_block_parity.py)（Rust 单测增至 **129/129**，`clippy -D warnings` 0 告警；Python 差分套件 **20/20**）：
  - 新增 `oasis_evaluate_reth_joint_block_size_sweep_json` / `FastpathBridge.evaluate_reth_joint_block_size_sweep`（schema `oasis.rust-reth-joint-block-size-sweep.v1`，支持 1–32 档唯一正规模，包括 EIP-4895 父块预测规模）：单次解析 3 直连池 + 2 个 `wstETH` 多 tick 池，单次跑完多档 2-hop 报价，逐档评估直连/两跳/轻库存 + 可选生命周期校准并产出与 Python 及单档 Rust 逐位一致的 `decision_sha256`，确定性选出全局最优 `(best_size_reth_wei, best_route_family, best_decision_sha256)`。
  - **7 档单次 FFI 跨规模扫描发布版实测（含 EIP-4895 定制档 `0.1374219 rETH`，线负载 `4,579 B`）**：
    - **Aleph Intel i7-13700（Linux x86_64）**：`py_enc 14.3 us` / **`ffi 106.5 us`** / `py_dec 15.8 us`，**7 档合计 `total_p50 = 0.1380 ms`（`138.0 us`，合每档仅 `19.7 us`）**、`p95 = 0.1657 ms`，较 7 次 Python（`25.6861 ms`）提速 **`186.18×`**、较 7 次独立精简裁决（`0.3122 ms`）再提速 **`2.26×`**；
    - **Mac 本机**：`py_enc 16.6 us` / **`ffi 120.5 us`** / `py_dec 15.7 us`，**`total_p50 = 0.1556 ms`、`p95 = 0.1674 ms`**，较 7 次 Python（`31.0294 ms`）提速 **`199.44×`**（静默峰值 **`201.87×`**）、较 7 次独立精简裁决提速 **`2.32×`**。

## 2. Aleph 三项真实以太坊主网与全栈实测结果（全部 `rpc_cost_usd = 0`）

### A. Aleph Intel i7-13700 129 项 Rust 单测与 `138.0 us` 7 档扫描实测（零 RPC）

- Linux x86_64 `cargo test` **129/129** 通过（`9.78s`），`test_rust_reth_joint_block_parity.py` **20/20** 通过，`test_pbs_bundle.py` + `test_reth_arbiter_pbs.py` 全通过；7 档单次 FFI 跨规模扫描达 **`138.0 us`（`186.18×` vs Python / `2.26×` vs 7× 精简裁决）**。

### B. 同一主网块 Docker Osaka Anvil 双组实链对照（块 `26,740,669`，`0x420922b4…`，`USD 0` PublicNode）

- 组 A（`73a46b8b…`：`atomic_ekubo struct 356B` + `inventory packed sentinel=1`）vs 组 B（`9c50c5a6…`：`atomic_ekubo packed 100B` + `inventory packed sentinel=0`，`all_three_paths_executed_onchain = true`、`4/4` Rust 共识 `169 us`、`0` 自竞价冲突、四账户 `0 wei` 残差）：
  - **`atomic_ekubo`**：`356 B struct` `195,111 gas` -> **`100 B packed` `192,479 gas`（同块精确净省 `-2,632 gas`，与 Foundry `-2,632 gas` 逐单位一致）** — 较 83 轮主网 `direct_eth_reth` 中位（`352,081`，`n=122`）省 **`-159,602 gas`（`-45.33%`）**、较 p25（`269,074`）省 **`-28.46%`**。
  - **`inventory`**：`68 B packed (sentinel=1)` `148,164 gas` -> **`68 B packed (sentinel=0)` `147,395 gas`（跳过冗余 `balanceOf` 再省 `-769 gas`，较 Wave 38 累计省 `-2,816 gas`）** — 较 83 轮主网 `inventory_only` 中位（`274,570`，`n=616`）省 **`-127,175 gas`（`-46.31%`）**、较 p25（`193,674`）省 **`-23.89%`**（距裸对手 `0x000000003f64...` `144.5k` 仅 `+2.90k gas` 且保留完整双区托管与 EIP-1153 守卫）。
  - **`atomic_wsteth_two_hop`**：新低 **`272,337 gas`** — 较 83 轮主网 `wsteth_two_hop` 中位（`441,498`，`n=73`）省 **`-169,161 gas`（`-38.31%`）**、较 p25（`368,955`）省 **`-26.18%`**，**低于 6.99 天全网最低实测 `285,391` `-13,054 gas`（`-4.57%`，`beats_mainnet_min = true`）**。

### C. 83/84 轮（`98.80%`、`2,006.86 rETH`、`50,101` 零缺口块）战役刷新与 8 产物雷达实测（零 RPC）

- `PID 17609` 连续稳定运行 `6-11:03:55` 零干扰，突破 **83 / 84 轮（`98.80%`，`50,101` 零缺口主网块 `26,690,312..26,740,412`，跨度 `603,900 s = 6.99 天`，`3,383` 笔销毁 / `982` 笔唯一收据 / `811` 笔守恒核验 / `2,006.8564 rETH` 销毁 / `2,365.1293 ETH` 赎回 / `1,662 / 3,500` 请求 / `USD 0`）**。
- 刷新链条：`dashboard`（`3a6511ba…`）-> `attribution`（`ee2f65d0…`）-> **Wave 40 83 轮结项** `reth-campaign-closeout-wave40-83runs-packed-20261230.json`（`report_sha256 = 5c0d583a…`，`<0.1 Gwei` 库存占比 `60.77%` -> `0.3–0.6` `74.46%` -> `0.6–1.5` `78.57%`，`wsteth_eliminated_above_0_6_gwei = true`，`burn_size_direct_whale_share_bps = 0`）-> **Wave 40 8 产物雷达** `opportunity-radar-wave40-83runs-20261230`（`radar_report_sha256 = fddba985…`，14 项 SHA-256 哈希绑定，FastAPI **6/6** `/api/v1/radar/*` HTTP `200`，**`6/6` Rust 差分核全部 `0` 误差**）。

## 3. 本地全量与安全验收结果（`08d195b`）

| 验收项目 | 结果 |
| --- | --- |
| `CARGO_NET_OFFLINE=true make rust-check` | **通过**（**129/129** 单元测试，`clippy -D warnings` 0 告警，Mac + Aleph 双平台通过） |
| `make check`（Solidity + Ruff + Mypy + Pytest + 前端） | **通过**（Foundry **247** 合约测试 [225 + 22]、Python **9,821** 测试 + **138** 子测试、前端 **12** 本地模块链接全通过，仅保留 10 条既有 `os.fork()` 弃用提示） |
| Wave 40 4 核心 Python 文件 `mypy --strict --explicit-package-bases` | **0 错误** |
| `make contract-security-check`（Slither `--fail-pedantic`） | **0 告警**（115 合约 / 94 检测器） |
| `make security-check`（`pip-audit` + `bandit --ignore-nosec` + `check_secrets`） | **0 漏洞 / 0 问题**（**260,530 LOC**）/ 密钥门禁通过 |
| `make live-deployment-check profit-deployment-check` | **通过**（`execution_eligible: false`） |
| GitHub Actions CI (`52677225803`) | **首次推送 4/4 全绿**（连续 14 个 Wave 27–40 全绿） |

## 4. 下一步安全推进建议

1. 待 PR #8 文档 CI 全绿后合入 `main`。
2. `PID 17609` 距 **84 / 84 轮 7.00 天整窗**仅余最后 **1 轮**（`forward_event_span_seconds = 603,900 s`，距 `604,800 s` 仅差 15 分钟，Run 84 预计 13:26 CST 自动落盘）：完成后即可零 RPC 一键封存 **7.00 天 84/84 轮完整终版结项报告**，并将 `evaluate_reth_joint_block_size_sweep`（`138 us` 7 档跨规模扫核）接入实时主网影子与 EIP-4895 预测规模动态择优，全链路保持 `execution_eligible: false`、`release_permitted: false` 及原直连 5 bps 门禁隔离不变。
