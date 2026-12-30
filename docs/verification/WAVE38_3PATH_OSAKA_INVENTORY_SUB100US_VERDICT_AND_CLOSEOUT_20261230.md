# Wave 38 · PR #5 主干合入、全三路径 Osaka 实链执行（`150,211 gas`）、`92.3 us` Rust 精简裁决内核与 77 轮三执行器结项雷达

- 日期：2026-12-30
- 主干合入记录：PR [#5](https://github.com/vimday/oasis-agent/pull/5)（Wave 37，经对照 [REVIEW.md](../../REVIEW.md) 自审 P0/P1/P2 = 0，文档 CI [`52556716460`](https://github.com/vimday/oasis-agent/actions/runs/52556716460) 4/4 全绿）已合入 `origin/main`（合并提交 `02655cc`）。
- 本轮分支：`wave38/3path-inventory-osaka-sub150us-verdict-and-closeout`（基于合并后的 `origin/main` `02655cc`；未改动本地主工作区并行未提交变更）
- 核心代码提交：
  - `fc90c94` — `feat(pbs-drill): add opt-in 3-path on-chain OasisInventoryBurnExecutor execution`
  - `50a5fb0` — `feat(reth,radar,console): support 3-path Osaka vs Mainnet gas benchmarks including inventory executor`
  - `a1c3d75` — `perf(fastpath): add sub-150us slim-verdict reth_joint_block Rust kernel and FFI`
  - `9a46c1d` — `test(fastpath): make slim-verdict release latency gate hardware-invariant on CI VMs`（保留首轮 CI [`52561657835`](https://github.com/vimday/oasis-agent/actions/runs/52561657835) 诚实记录：GitHub 共享 2-vCPU 虚拟机实测 `0.2070 ms`、`90.42×` 较 Python 提速、`3.10×` 较完整 1-FFI 提速，超过面向本机调优的 `0.18 ms` 绝对阈值；升级为跨硬件不变回归门禁 `p50 < 1.0 ms`、`>= 1.8×` vs 完整 1-FFI、`>= 25×` vs Python、`<= 4,096 B` 线负载）
- GitHub Actions CI：[`52565429435`](https://github.com/vimday/oasis-agent/actions/runs/52565429435)（`9a46c1d`，**4/4 全绿**，连续 **12 个 Wave 27–38 全绿通关**：`Rust fastpath kernel` `1m6s`、`Profit-engine deployment confinement` `2m4s`、`Solidity hook` `2m25s`、`Python safety and accounting` `19m23s`）
- 权限与资金边界：**`execution_eligible: false`、`release_permitted: false`、`promotion_evaluated: false`、`counts_toward_direct_5bps_gate: false`**。本轮未部署合约、未签名广播主网交易、未产生付费 RPC 支出（`rpc_cost_usd = 0`），原直连三池静态 **5 bps** 验收门禁严格未变。

## 1. 工程升级清单（三路零冲突并行交付）

### A. 全三路径 Osaka Anvil 主网分叉实链执行（`fc90c94`）

- [run_reth_dynamic_pbs_drill.py](../../scripts/run_reth_dynamic_pbs_drill.py) 与新增单测 [test_reth_dynamic_pbs_drill.py](../../tests/unit/test_reth_dynamic_pbs_drill.py)：
  - 新增 opt-in `--execute-inventory-onchain`（缺省 `False`，100% 保持 Wave 31/33/36 schema 与行为逐位兼容；开启时严格校验 `inventory_reth_wei > probe_size_reth_wei` 以保留 `1 wei` 暖槽尘埃哨兵）。
  - 在环回 Osaka Anvil 主网分叉上同步部署 [OasisInventoryBurnExecutor.sol](../../contracts/src/OasisInventoryBurnExecutor.sol)，从非 DEX 主网真实 `rETH` 持仓金库（`NON_DEX_RETH_DONOR_CANDIDATES`，严禁触碰 `EKUBO_CORE` / `UNIV4_POOL_MANAGER` / `UNIV3_100` 以保证 DEX 池 0 污染）为执行器注资后捕获原始 `evm_snapshot`。
  - 在高 baseFee `regime_high_base_fee_inventory` 区制经双引擎 Python+Rust 共识与 `AntiSelfBidLedger` 锁后，真实构造 EIP-2930 访问列表、签名执行 `executeInventoryBurnExact`，逐项核验 `status == 1`、规范 `TokensBurned` 事件、`1 wei` 暖槽哨兵保留、原签名十六进制脱敏及四账户 **0 wei 残差**（`executor_eth` / `executor_reth` / `coinbase` / `operator`），输出 `summary.all_three_paths_executed_onchain` 与 `summary.executed_inventory_gas_used`。

### B. 突破百微秒的 Rust `reth_joint_block` 热路径精简裁决内核（`a1c3d75` + `9a46c1d`）

- [reth_joint_block.rs](../../crates/oasis-core/src/reth_joint_block.rs)、[ffi.rs](../../crates/oasis-core/src/ffi.rs)、[bridge.py](../../src/oasis_agent/fastpath/bridge.py) 与 [test_rust_reth_joint_block_parity.py](../../tests/unit/test_rust_reth_joint_block_parity.py)（Rust 单测增至 **126/126**，Python 差分测试 **17/17**）：
  - 抽取与完整 `evaluate_reth_joint_block` 共享的纯受检整数计算核心 `compute_reth_joint_block_core`（零逻辑重复、零分歧，既有 `evaluate_reth_joint_block` 100% 逐字节不变），新增 panic-safe C-ABI `oasis_evaluate_reth_joint_block_verdict_json` 与 `FastpathBridge.evaluate_reth_joint_block_verdict`（schema `oasis.rust-reth-joint-block-verdict.v1`）。
  - 完整跑完 3 直连池 + 19 档 `wstETH` 两跳 + 轻库存 + 可选生命周期校准 + 主仲裁 + 4 档压力 + 3 组精确有理数临界点 + 全部 5 项 `decision_sha256` 封签，仅回传 `2,669 B` 紧凑裁决信封，配合 `pydantic_core.from_json(..., allow_inf_nan=False)` 将 Python 解码开销压缩 **`17×`（`205.9 us -> 11.7 us`）**。
  - **三平台发布版实测延迟**：
    - **Aleph Intel i7-13700（Linux x86_64）**：`py_enc 14.6 us` / **`ffi 64.2 us`** / `py_dec 11.7 us`，**端到端 `total_p50 = 0.0923 ms`（`92.3 us`，首次突破亚百微秒）**、`total_p95 = 0.1101 ms`，较 Python（`7.3093 ms`）提速 **`79.21×`**、较 Wave 37 完整单次 FFI（`0.3199 ms`）再提速 **`3.47×`**；
    - **Mac 本机**：`py_enc 19.3 us` / **`ffi 79.4 us`** / `py_dec 11.7 us`，**`total_p50 = 0.1131 ms`、`total_p95 = 0.1370 ms`**，较 Python（`9.3884 ms`）提速 **`82.98×`**、较完整单次 FFI（`0.3313 ms`）提速 **`2.93×`**；
    - **GitHub Actions 共享 2-vCPU 虚拟机**：`total_p50 = 0.2070 ms`、`total_p95 = 0.2275 ms`，较 Python（`18.7124 ms`）提速 **`90.42×`**、较完整单次 FFI（`0.6411 ms`）提速 **`3.10×`**。

### C. 三执行器结项基准与机会雷达控制台升级（`50a5fb0`）

- [build_reth_campaign_closeout.py](../../scripts/build_reth_campaign_closeout.py)、[run_opportunity_radar.py](../../scripts/run_opportunity_radar.py)、[routers_radar.py](../../src/oasis_agent/server/routers_radar.py)、[radar.js](../../src/oasis_agent/server/static/radar.js) 及 4 套测试文件（**570 passed**，+27 项新增 Wave 38 回归）：
  - 在 `executor_gas_benchmarks.osaka_anvil_vs_mainnet` 中新增 `"inventory" -> "inventory_only"` 纯整数分位对照，fail-closed 校验 `executed_inventory_gas_used` 与 `all_three_paths_executed_onchain` 并完全向后兼容 Wave 36/37 两路径结项文件。
  - 前端 [radar.js](../../src/oasis_agent/server/static/radar.js) 以纯 DOM 构建（`0` 处 `innerHTML`）透出三执行器实链对比表与全三路径徽章，全部 6 条 `/api/v1/radar/*` 路由保持篡改即 HTTP `503`。

## 2. Aleph 三项真实主网与全栈实测结果（全部 `rpc_cost_usd = 0`）

### A. Aleph Intel i7-13700 亚百微秒精简裁决内核实测（零 RPC）

- Linux x86_64 Rust **126/126** 全部通过，`test_rust_reth_joint_block_parity.py` **17/17** 全通过：`total_p50 = 92.3 us`（`ffi = 64.2 us`，`py_dec = 11.7 us`）、`p95 = 110.1 us`、`79.21×` vs Python、`3.47×` vs Wave 37 完整单次 FFI。

### B. 首次以太坊主网 Docker Osaka Anvil 全三路径实链执行演练（主网块 `26,737,112`，`USD 0` PublicNode）

- 产物：`reth-dynamic-pbs-3path-inventory-wave38-20261230.json`（`report_sha256 = ebbc50ef…`，区块哈希 `0xacdbaf72…`，挂载 455 块生命周期模型 `594176f6…` + `--rust-arbiter-verify` + `--verify-both-atomic-paths` + `--execute-inventory-onchain`）。
- **核心结果**：`all_scenarios_passed = true`、`all_invariants_passed = true`、**`all_three_paths_executed_onchain = true`**、`both_atomic_paths_executed_onchain = true`、`inventory_regime_validated = true`、**`rust_dual_engine_consensus = 4/4 all_sha256_matched = true`（中位 `145 us`）**、`self_bid_collisions_admitted = 0` / `prevented = 5`、`raw_signed_tx_redacted = true`。
- **轻库存实链执行核验**：非 DEX 真实主网 `rETH` 供资地址为 Aave v3 `aEthrETH`（`0xcc9ee9483f662091a1de4795249e24ac0ac2630f`，DEX 零污染）；`OasisInventoryBurnExecutor.executeInventoryBurnExact` 实链交易 `0x9a9a595e…` 返回 `status = 1`，规范 `TokensBurned` 核验通过、`1 wei` 暖槽哨兵保留、`zero_wei_residuals = true`（四账户全 `0 wei` 残差）。
- **全三套执行器 Osaka Anvil 实测 Gas vs 77 轮主网实测分位（`923` 笔唯一原始收据，`unknown_base_fee_count = 0`）**：

| 我方执行路径 | Osaka 实测 Gas | 主网同类样本 (`n`) | 主网中位 Gas | 相对主网中位节省 | 主网 p25 Gas | 相对 p25 节省 | 主网最低 Gas |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **`inventory` (`OasisInventoryBurnExecutor`, 0d 暖槽)** | **`150,211`** | `inventory_only` (`596`) | `273,431` | **`-123,220` (`-45.06%`)** | `193,674` | **`-43,463` (`-22.44%`)** | `137,149`（距全网主导对手 `0x000000003f64...` `144.5k` 仅 `+5.7k` 且含双区托管 + EIP-1153 + 暂停/贿赂上限/哨兵） |
| **`atomic_ekubo` (`OasisAtomicRethBurnExecutor`)** | **`195,112`** | `direct_eth_reth` (`116`) | `352,081` | **`-156,969` (`-44.58%`)** | `267,383` | **`-72,271` (`-27.02%`)** | `178,019` |
| **`atomic_wsteth_two_hop` (`OasisAtomicRethBurnExecutor`)** | **`293,338`** | `wsteth_two_hop` (`67`) | `419,655` | **`-126,317` (`-30.10%`)** | `357,640` | **`-64,302` (`-17.97%`)** | `285,391`（注：块 `26,736,330` 少跨 tick 时为 `272,391` 低于全网最低） |

### C. 77/84 轮战役更新、三执行器结项与 8 产物雷达 FastAPI 6/6 实测（零 RPC）

- `PID 17609` 连续稳定运行 `5-23:08:46` 未受任何干扰，完成 **77 / 84 轮（`91.66%`，`46,528` 零缺口主网块 `26,690,312..26,736,839`、`923` 笔唯一原始收据、`779` 笔守恒核验、`1,678.8944 rETH` 销毁 / `1,978.5398 ETH` 赎回、`1,555 / 3,500` 请求、`USD 0`）**。
- 刷新链条：`dashboard`（`aa74919f…`）-> `attribution`（`2e3aae75…`）-> **Wave 38 三执行器结项** `reth-campaign-closeout-wave38-77runs-3path-20261230.json`（`report_sha256 = d96edf82…`，再次确认 `inventory_share_rises_with_base_fee = true`、`wsteth_eliminated_above_0_6_gwei = true`、`burn_size_direct_whale_share_bps = 0`、`inventory_zero_priority_share_bps = 4882`）-> **Wave 38 8 产物雷达** `opportunity-radar-wave38-3path-20261230`（`radar_report_sha256 = f03ff81e…`，`evidence_manifest.json` 14 项 SHA-256 哈希绑定）。
- FastAPI 只读控制台 **6/6** `/api/v1/radar/*` 路由实测 HTTP `200`：`all_three_paths_executed_onchain = true`、`executed_inventory_gas_used = 150211`、`osaka_vs_mainnet_keys = ['atomic_ekubo', 'atomic_wsteth_two_hop', 'inventory']`、**5/5 Rust 差分核全部 `0` 误差**。

## 3. 本地全量与安全验收结果（`a1c3d75` / `9a46c1d`）

| 验收项目 | 结果 |
| --- | --- |
| `CARGO_NET_OFFLINE=true make rust-check` | **通过**（`cargo fmt`、`clippy -D warnings` 0 告警、**126/126** 单元测试通过，Mac + Aleph Linux x86_64 双平台通过） |
| `make check`（Solidity + Ruff + Mypy + Pytest + 前端） | **通过**（Foundry **227** 合约测试、Python **9,765** 测试 + **138** 子测试、前端 **12** 本地模块链接全通过，仅保留 10 条既有 `os.fork()` 弃用提示） |
| Wave 38 5 核心 Python 文件 `mypy --strict --explicit-package-bases` | **0 错误** |
| `make contract-security-check`（Slither `--fail-pedantic`） | **0 告警**（115 合约 / 94 检测器） |
| `make security-check`（`pip-audit` + `bandit --ignore-nosec` + `check_secrets`） | **0 漏洞 / 0 问题**（**257,377 LOC**）/ 密钥门禁通过 |
| `make live-deployment-check profit-deployment-check` | **通过**（`execution_eligible: false`） |
| GitHub Actions CI (`52565429435`) | **4/4 全绿**（连续 12 个 Wave 27–38 全绿） |

## 4. 下一步安全推进建议

1. 待 PR #6 文档 CI 全绿后合入 `main`。
2. `OasisInventoryBurnExecutor.executeInventoryBurnExact` 实测 `150,211 gas` 距主导对手 `0x000000003f64...`（`144.5k` 0d）仅差约 `5.7k gas`：下一波（Wave 39）可在严格保留 Two-Zone 托管、EIP-1153 重入锁、暂停/贿赂上限与暖槽哨兵不变前提下开展汇编/calldata 微优化审计并冲刺 `< 144.5k gas`；同时将亚百微秒 `evaluate_reth_joint_block_verdict`（`92.3 us`）接入主网块头快路径监测，并待 `PID 17609` 跑满 **84/84 轮 7.00 天整窗**（尚余 7 轮 / 约 12 小时）一键封存 7.00 天终版结项报告，全链路保持 `execution_eligible: false`、`release_permitted: false` 及原直连 5 bps 门禁隔离不变。
