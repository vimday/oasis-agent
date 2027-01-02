# Wave 64 验证记录：PR #31 主干合入、单块 `26,761,807` 零漂移四协议同采 5 池隔离评估（`112 ETH` `+0.1166 ETH` / `+608 bps`）、防拆包 `3-tx` PBS 逆瀑布末笔贿赂规范（`+252 bps` 集中提升）与 36 产物 / `45` 键机会雷达

- 日期：2027-01-02
- 前序主干合入：[PR #31](https://github.com/vimday/oasis-agent/pull/31)（Wave 63）已正式合入 `origin/main`（`13db72d`，PR 检查 8/8 全绿，含文档 CI [`53237162738`](https://github.com/vimday/oasis-agent/actions/runs/53237162738) 4/4 全绿）
- 工作分支：`wave64/disjoint-3tx-fluid-curve-pbs-and-radar-45key`
- 代码提交栈：`27df625`（Track 3 0-RPC 防拆包 5 池隔离 `3-tx` PBS 包规范与 `tx3 -> tx2 -> tx1` 逆瀑布末笔贿赂引擎）→ `bf37299`（Track 1 单块零漂移四协议同采 + 零共享池四策略 Fluid+Curve 评估器与 Monolithic vs Companion-Tx3 EIP-170 架构裁决）→ `31b05b7`（Track 2 第 35 类三深池 Curve 评估与第 36 类 Fluid Pool #1 首跳探针接入 Opportunity Radar `45` 键清单、后端纵深校验与纯 DOM 面板）
- GitHub Actions CI（代码 `31b05b7`）：Run [`53240609135`](https://github.com/vimday/oasis-agent/actions/runs/53240609135) **4/4 首次推送全绿**（连续 **38 个 Wave 27–64** 全绿！）
  - `Rust fastpath kernel`（`1m22s`）、`Profit-engine deployment confinement`（`1m54s`）、`Solidity hook`（`2m4s`）、`Python safety and accounting`（`30m3s`）
- 权限与资金边界：全程 **只读 / 影子 / 离线**，零合约字节码改动，零私钥，零主网签名与广播，零付费 RPC（全部 `USD 0` PublicNode），所有工件与 API 永久锁定 `execution_eligible: false`、`release_permitted: false`、`promotion_evaluated: false`、`counts_toward_direct_5bps_gate: false`，直连三池静态 **5 bps** 验收门禁严格未变。

---

## 1. 工程交付摘要（三线零冲突并行合入，+261 项新测）

1. **单块零漂移四协议同采与零共享池四策略 Fluid+Curve 评估器（`bf37299`）**
   - 新增 [reth_tri_deep_fluid_disjoint.py](../../src/oasis_agent/fastpath/reth_tri_deep_fluid_disjoint.py)、[analyze_reth_tri_deep_fluid_disjoint.py](../../scripts/analyze_reth_tri_deep_fluid_disjoint.py) 与 [test_reth_tri_deep_fluid_disjoint.py](../../tests/unit/test_reth_tri_deep_fluid_disjoint.py)（75 测含 38 例篡改矩阵，schema `oasis.reth-tri-deep-fluid-disjoint.v1`）：
     - 同时支持 **0-RPC 四工件离线模式**与 **`--live-same-block` `14` 请求 `USD 0` 单块同采模式**（先锁定单一块高与块哈希，在原 SQLite `RpcBudget` 账本执行最坏 14 次预检扣额、零重试，将 `cl_probe` / `wsteth_pools` / `curve_venues` / `fluid_probe` 全部固定至**同一块高、同一块哈希**，彻底消除跨块漂移，`same_block_all_four == true`、`max_block_drift == 0`）；
     - 纯整数同网格（`24 / 28 / 56 / 84 / 112 ETH` × `0.05..2.00 Gwei`）对比四策略：**Incumbent A**（`dual_deep_sequential_2tx`）、**Candidate B**（`ekubo_plus_curve_wsteth_2tx`）、**Candidate C**（`tri_deep_shared_ekubo_3tx`，共享 `Ekubo ETH/wstETH` 首跳消耗）与 **Candidate D**（`tri_deep_fluid_disjoint_3tx`，`tx3` 经 Fluid Pool #1 `ETH -> wstETH` 再走 Curve `0x2570f1bd…`，保守无外推上界 `ceil` 报价、`515,000` Gas、程序化证明 **5 池完全隔离 `shared_pool_count == 0`**）；
     - 客观输出 Monolithic（`2,429 - 2,100 = 329 B < 1,024 B` 安全线）vs **Companion-Tx3**（独立 `tx3` 合约 `24,576 - 6,500 = 18,076 B` 裕量，主执行器 `2,429 B` 零改动）四分支 EIP-170 架构裁决。
2. **0-RPC 防拆包 5 池隔离 `3-tx` PBS 包规范与逆瀑布末笔贿赂引擎（`27df625`）**
   - 新增 [reth_tri_deep_3tx_pbs.py](../../src/oasis_agent/fastpath/reth_tri_deep_3tx_pbs.py)、[build_reth_tri_deep_3tx_shadow_bundle.py](../../scripts/build_reth_tri_deep_3tx_shadow_bundle.py) 与 [test_reth_tri_deep_3tx_pbs.py](../../tests/unit/test_reth_tri_deep_3tx_pbs.py)（70 测含 46 例原始+重签篡改矩阵，schema `oasis.reth-tri-deep-3tx-shadow-bundle.v1`）：
     - 覆盖 `titan`、`beaverbuild`、`buildernet`、`flashbots` 四大构块商，强锁 `tx_count = 3`、`revertingTxHashes = []`、`droppingTxHashes = []`、`canRevert = [false, false, false]`、连续递增 Nonce `[base, base+1, base+2]`、Titan `refundIndex = 2`、Beaverbuild `refundTxHashes = [tx3_placeholder_hash]` 与 5 池零碰撞账本（`self_bid_collisions_admitted = 0`）；
     - 实现 0 wei 严格守恒的 `proportional_net_profit` 与 `reverse_waterfall_final_tx`（`tx3 -> tx2 -> tx1` 逆瀑布填充，在保证每笔交易扣 Gas+贿赂后净利 `>= 0` 不回滚前提下最大化末笔 `tx3` 贿赂占比，精确量化 `bribe_concentration_lift_bps`）。
3. **第 35 类三深池 Curve 评估 & 第 36 类 Fluid Pool #1 探针接入 Opportunity Radar（`43 -> 45` 键清单，`31b05b7`）**
   - 升级 [run_opportunity_radar.py](../../scripts/run_opportunity_radar.py)、[routers_radar.py](../../src/oasis_agent/server/routers_radar.py)、[radar.js](../../src/oasis_agent/server/static/radar.js) 及三套雷达测试（[test_opportunity_radar.py](../../tests/unit/test_opportunity_radar.py)、[test_server_radar_api.py](../../tests/unit/test_server_radar_api.py)、[test_console_radar.py](../../tests/unit/test_console_radar.py)，1,912 测含 116 项 Wave 64 新测，12 模块 0 `innerHTML`）：
     - 新增 `--reth-tri-deep-curve-eval-json`（第 **35** 类 → 32 键 `reth_tri_deep_curve_eval` + `reth_tri_deep_curve_eval_sha256`）与 `--reth-fluid-wsteth-probe-json`（第 **36** 类 → 31 键 `reth_fluid_wsteth_probe` + `reth_fluid_wsteth_probe_sha256`），清单扩至 **`45`** 项，完整向后兼容 40/41/43 键清单，任意篡改或跨字段不变量违例均 fail-closed 返回 HTTP `503` 并清空 DOM。

---

## 2. Aleph 四项 2027-01-02 真实以太坊主网零成本实证（全部 `USD 0`）

### A. Proof 1：实时 `14` 请求单块 `26,761,807` 零漂移四协议同采与四策略实证（`121c7656…` + 0-RPC 回放 `9c8d1ca5…`）

- 首次在主网单块 **`26,761,807`** 上完成全部 4 类协议同块采集（`rpc_requests_used = 14`、`USD 0`、`same_block_all_four = true`、`max_block_drift = 0`、6 组两两块差全 `+0`，`report_sha256 = 121c7656114d2a50dde1d5a20f555f5bf7f8daacaa95f08c27a037e37014ad55`，离线 0-RPC 回放 `9c8d1ca5…` 17/17 评估键与 30/30 单元逐比特一致）：
  - **5 池完全隔离验证通过**（`candidate_d_disjoint_pools_verified = true`、`unique_pool_count = 5`、`shared_pool_count = 0`）；
  - **30/30** 单元全部胜过 Incumbent A（胜出分布：Incumbent A `0` / Cand B `4` / Cand C `20` / **Cand D `6`**，Candidate D 在 `112 ETH` 全 6 档 Gas 净胜 Candidate C）：

| 体量（`0.25 Gwei`） | 胜出策略 | Incumbent A | Cand B | Cand C（共享 Ekubo） | **Cand D（5 池隔离 Fluid+Curve）** | D 相对 A 净增 | D 相对 C 净差 | 共享首跳滑点 |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `24 ETH` | `ekubo_plus_curve_wsteth_2tx` | `0.506687 ETH` | `0.521399 ETH` | `0.521390 ETH` | `0.520638 ETH` | `+0.013951 ETH` | `-0.000751 ETH` | `+0.000000 ETH` |
| `28 ETH` | `tri_deep_shared_ekubo_3tx` | `0.582882 ETH` | `0.599296 ETH` | `0.601314 ETH` | `0.600582 ETH` | `+0.017700 ETH` | `-0.000731 ETH` | `+0.000020 ETH` |
| `56 ETH` | `tri_deep_shared_ekubo_3tx` | `1.079261 ETH` | `1.073199 ETH` | `1.120660 ETH` | `1.120197 ETH` | `+0.040936 ETH` | `-0.000462 ETH` | `+0.000288 ETH` |
| `84 ETH` | `tri_deep_shared_ekubo_3tx` | `1.520909 ETH` | `1.329342 ETH` | `1.599108 ETH` | `1.598753 ETH` | `+0.077843 ETH` | `-0.000354 ETH` | `+0.001293 ETH` |
| **`112 ETH`** | **`tri_deep_fluid_disjoint_3tx`** | `1.917685 ETH` | `1.375068 ETH` | `2.033697 ETH` | **`2.034323 ETH`** | **`+0.116638 ETH`（`+608 bps`）** | **`+0.000626 ETH`** | `+0.002274 ETH` |

- **客观 EIP-170 架构裁决验证**：在块 `26,761,807`（当时 Ekubo `ETH/wstETH` 容量较深达 `132.70 wstETH`，共享滑点仅 `+0.002274 ETH`）下，Candidate D 虽在 `112 ETH` 全 6 档 Gas 净胜 C（`+0.000626 ETH`，`0.05 Gwei` 达 `+0.000635 ETH`），但未达 `0.0010 ETH` 的 Fluid 单独建合约门槛，故分析器客观输出 **`monolithic_curve_only_without_fluid`**（单片仅加 Curve 剩余 `1,229 B >= 1,024 B`，单片同加两者仅余 `329 B < 1,024 B` 不安全；而 Companion-Tx3 独立合约保留 **`18,076 B`** 裕量且主执行器 `2,429 B` 零改动，专用于如 Wave 62 块 `26,761,117` 那类 Ekubo 浅深度 `+0.0143 ETH` 悬崖状态）。

### B. Proof 2：0-RPC 同块 `26,761,807` 防拆包 `3-tx` 5 池隔离 PBS 包规范与逆瀑布贿赂对比（`031842b3…` / `a12f5fcc…`）

- 基于块 `26,761,807` 同块 0 漂移快照（`2b1ecb4c…` + `507797f0…`）构建未签名 `3-tx` 阴影包规范（4 构块商 `revertingTxHashes = []`、`droppingTxHashes = []`、`canRevert = [false, false, false]`、5 池零碰撞 `self_bid_collisions_admitted = 0`、0 wei 贿赂守恒、逐笔不亏损）：
  - **`112 ETH`（`0.25 Gwei`，`031842b3…` vs 比例分配 `3c983aa7…`）**：总净利 `2.034320 ETH`，总政策贿赂 `1.830888 ETH`（`90%`）；逆瀑布策略将 **`+0.046073 ETH`（`+252 bps`）**集中推至末笔 `tx3`（`22.64% -> 25.16%`，`tx3 = 0.460738 ETH` / `tx2 = 0.982949 ETH` / `tx1 = 0.387200 ETH`，留存利润 `+0.203432 ETH` 全部安全落袋于 `tx1`），Fluid 首跳扣 Gas 净胜共享 Ekubo `+0.000623 ETH`。
  - **`56 ETH`（`0.25 Gwei`，`a12f5fcc…`）**：总净利 `1.120197 ETH`，总政策贿赂 `1.008177 ETH`；逆瀑布将 **`+0.021509 ETH`（`+213 bps`）**集中推至末笔 `tx3`（`19.20% -> 21.33%`，`tx3 = 0.215092 ETH`），3 笔全部严格偿付。

### C. Proof 3：实时 7 请求 `USD 0` Tick #8 CL+EL 联合巡检（块 `26,761,815` / Slot `16,002,980`，`f52f2e14…`）

- 链式续采 Tick #7（`879ce722…`），累计推进 **`+10,114` EL 块 / `+11,168` CL slots**（`sequence_index = 8`，`4` Beacon + `3` EL = `7` 次免费 RPC，`report_sha256 = f52f2e14ca61a627bb848743b26835d44b675cde276523154deb23af79a51dad`）：`0x3fe49eae…` 倒计时推进至 **`10d 20h 28m`**（`2027-01-12T23:44:23Z`），`immediately_burnable_eth_wei = 90,152,660,607 wei`（0 wei 守恒通过），`legacy_stale_address_phantom_detected = true`、`deposit_pool_surge_is_queue_locked = true`。

### D. Proof 4：Wave 64 **36 产物 / `45` 键**机会雷达与 FastAPI `6/6` 八重篡改 fail-closed 核验（`9d9576f9…`）

- 建成 **36 产物 / `45` 键**雷达 `opportunity-radar-wave64-36artifacts-tri-fluid-20270102`（`radar_report_sha256 = 9d9576f9f75f1704086a88835ae77961d1c8dd4175bb7865dde3ec0b5e94fc29`，摄入 Tick #8 `f52f2e14…`、同块 0 漂移第 35 类 `2b1ecb4c…` 与同块第 36 类 Fluid 实测 `507797f0…`）：
  - FastAPI **6/6** 路由全部返回 HTTP `200`，准确输出第 35 类 `same_block_all_three = true` / `+0.116106 ETH`（`+605 bps`）与第 36 类 `9,929.28 wstETH` / `crossover_size_eth = 112`；
  - 全部 **8 组篡改**（`35th_raw_unresealed`、`35th_cell_sum_break`、`35th_eip170_margin_break`、`35th_manifest_sha`、`36th_auth_unlock`、`36th_manifest_sha`、`36th_zero_quotable_conflict`、`34th_manifest_sha`）均触发 **6/6 路由 fail-closed 返回 HTTP `503`**。

---

## 3. 本地全量与安全验收结果（`31b05b7`）

| 验收项目 | 结果 |
| --- | --- |
| `make check`（Rust + Solidity + Ruff + Mypy + Pytest + 前端） | **通过**（Python **`12,550`** 通过 / 21 项沙箱 Unix 套接字跳过 / **138** 子测试、Foundry **286** 合约测试、Rust **150** 测试、前端 **12** 本地模块 0 `innerHTML`，仅保留 10 条既有 `os.fork()` 弃用提示） |
| `make security-check`（`pip-audit` + `bandit --ignore-nosec` + `check_secrets`） | **0 漏洞 / 0 问题**（**386,785 LOC**，`0` `#nosec`）/ 密钥门禁通过 |
| `make contract-security-check`（Slither `--fail-pedantic`） | **0 告警**（115 合约 / 94 检测器） |
| `make live-deployment-check profit-deployment-check` | **通过**（`execution_eligible: false`） |
| GitHub Actions CI ([`53240609135`](https://github.com/vimday/oasis-agent/actions/runs/53240609135)) | **4/4 首次推送全绿**（连续 **38 个 Wave 27–64** 全绿！） |

---

## 4. 下一步安全推进建议（Wave 65）

1. **CI Python 门禁双分片提速（`30m -> ~14m`）**：当前 Python 测试已突破 **12,550** 项，单机 Runner 耗时升至 `30m3s`；在 `.github/workflows/ci.yaml` 对单元测试按确定性分片并行（同时保持 100% 全覆盖与安全/格式门禁完整执行），为后续 Wave 留足稳定裕量。
2. **多块时序滚动的同块 4 协议深度监控器（`oasis.reth-tri-deep-fluid-disjoint-monitor.v1`）**：基于 Wave 64 已验证的 `14` 请求单块四协议同采，按时间窗口追踪 Ekubo `ETH/wstETH` 深度波动（本次块 `26,761,807` 为 `132.70 wstETH`，Wave 62 块 `26,761,117` 曾低至 `61.69 wstETH`），统计真实主网触发 `evaluate_companion_tx3_fluid_curve_executor` 与 `monolithic_curve_only_without_fluid` 的频次占比，为是否立项 Companion-Tx3 独立合约提供多块样本外证据（继续零合约改动）。
3. **将第 37 类同块四策略评估（`oasis.reth-tri-deep-fluid-disjoint.v1`）与第 38 类 3-tx PBS 阴影包规范（`oasis.reth-tri-deep-3tx-shadow-bundle.v1`）接入 Opportunity Radar（扩至 `47` 键）**，并在 PR `#32` CI 全绿后合入 `origin/main`，持续零成本跟踪 `0x3fe49eae…` 退出倒计时。
