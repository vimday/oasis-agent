# Wave 61 验证记录：`/deep-research` 驱动的 Saturn-1 退出本金与缓冲预测器（实证 69 验证者 `1,932 ETH` 按 `28 ETH`/人直进 `rETH` 且绕过 `22,464 ETH` 队列）、防拆包 `2-tx` PBS 规范 + `16/28 ETH` 实链 Osaka 分界对拍（`<= 0.018 bps`）及第 30/31 类雷达分腿地板徽章

- 日期：2027-01-02
- 前序主干合入：[PR #28](https://github.com/vimday/oasis-agent/pull/28)（Wave 60）已正式合入 `origin/main`（`07a4ff3`，PR CI Run [`53175249605`](https://github.com/vimday/oasis-agent/actions/runs/53175249605) 4/4 全绿）
- 工作分支：`wave61/saturn-exit-forecaster-pbs-2tx-crossover-and-radar-floors`
- 代码提交栈：`35541a3`（Track 3 第 30/31 类雷达可选 `min_dual_leg_reth_wei` 摄入、后端双键集 fail-closed 重验与纯 DOM 徽章）→ `dc591a3`（Track 2 非拆包 `2-tx` 顺序 PBS 规范 + 修复 `run_reth_dual_deep_2tx_shadow_monitor.py` 三个实链对拍参数透传缺陷）→ `63e1d67`（Track 1 3 请求 `USD 0` 纯整数 Saturn-1 Megapool 退出本金与 `targetCollateral` 缓冲预测器）
- GitHub Actions CI（代码 `63e1d67`）：Run [`53179780376`](https://github.com/vimday/oasis-agent/actions/runs/53179780376) **4/4 首次推送全绿**（连续 **35 个 Wave 27–61** 全绿！）
  - `Rust fastpath kernel`（`1m7s`）、`Solidity hook`（`2m0s`）、`Profit-engine deployment confinement`（`2m17s`）、`Python safety and accounting`（`26m29s`）
- 权限与资金边界：全程 **只读 / 影子 / 离线 / 本地回环 Docker Osaka Anvil**，零合约字节码改动，零私钥，零主网签名与广播，零付费 RPC（全部 `USD 0` PublicNode），所有工件与 API 永久锁定 `execution_eligible: false`、`release_permitted: false`、`promotion_evaluated: false`、`counts_toward_direct_5bps_gate: false`，直连三池静态 **5 bps** 验收门禁严格未变。

---

## 1. `/deep-research` 一手源码与主网核心发现

1. **Rocket Pool Saturn-1（`v1.4` `fb7d9c42` / `v1.4.1` `db059d94`）Megapool 退出本金直进 `RocketTokenRETH`**：
   - 核对 `RocketMegapoolDelegate.sol:628-723` 与 `RocketTokenRETH.sol:136-154` 证实：标准 4 ETH 保证金 Saturn-1 验证者退出结算 `notifyFinalBalance()` 将 **`toUser = 28 ETH`** 经 `_sendToRETH(toUser)` **直接打入 `RocketTokenRETH`**（而非 `RocketDepositPool`），随后同笔调用 `depositExcessCollateral()`；只要 `getCollateralRate() <= getTargetRethCollateralRate()`，该函数为空操作，**100% 留存在 `RocketTokenRETH` 立即可烧，完全绕过 `RocketDepositPool` 队列**。
   - 实时读取主网块 `26,759,050` / `26,759,161` 证实：线上 `targetCollateralRate = 1.00%`（RPIP-16 生效，RPIP-71 `0%` 尚未上线）、`rETH` 总估值 `342,077.67 ETH` → 目标抵押缓冲 **`3,420.78 ETH`**（当前缺口 `3,420.78 ETH`），而 `deposit.pool.requested.total = 22,464 ETH`（`702 × 32 ETH`）；因此 4 座观察 Megapool 合计 **69 位退出中验证者 = `1,932.000000 ETH` `toUser`（单验证者 `28 ETH` 精准落在 `>= 24 ETH` `dual_deep_sequential_2tx` 胜出区间！）将 100% 留存在 `RocketTokenRETH` 立即可烧**，大幅改写此前仅按 `~11.8 ETH` 累积奖励估算的预期体量。
2. **L1 构建者 `2-tx` 防拆包规则（Titan / Beaverbuild / BuilderNet v1.3+）与生态时点**：
   - Titan 与 Beaverbuild 文档明确将 `revertingTxHashes` 视作同时授权**丢弃/移除**该交易；因此 `2-tx` 顺序捆绑必须同时锁空 **`revertingTxHashes: []` 与 `droppingTxHashes: []`**（以及 `mev_sendBundle` `canRevert: [false, false]`），且默认退返基线取末笔交易（`tx2`）。
   - Balancer v2/v3 已于 2026 年底依 BIP-928 进入有序收尾，确认不在 `OasisAtomicRethBurnExecutor` 有限 EIP-170 字节码裕量中引入 Balancer 适配器；Glamsterdam（`EIP-7732` ePBS + `EIP-7928` BALs）排期 2027-01-26，主网当前仍处于 `RocketPool v1.4` 6 参 `notifyFinalBalance` ABI（`0xf2CCd522…`）。

---

## 2. 工程交付摘要（三线零冲突并行合入）

1. **Saturn-1 退出本金与抵押缓冲预测器（`63e1d67`）**
   - 新增 [reth_saturn_exit_settlement.py](../../src/oasis_agent/fastpath/reth_saturn_exit_settlement.py)、[run_reth_saturn_exit_settlement_forecast.py](../../scripts/run_reth_saturn_exit_settlement_forecast.py) 与 [test_reth_saturn_exit_settlement.py](../../tests/unit/test_reth_saturn_exit_settlement.py)（61 测含 36 例 fail-closed 篡改矩阵，schema `oasis.reth-saturn-exit-settlement-forecast.v1`）：
     - 以 `3` 次免费 RPC（`eth_getBlockByNumber` + 2 批 `Multicall3.aggregate3`，`USD 0`，同时支持 0-RPC `--offline-snapshot-json` 回放）动态解析 `RocketStorage` 7 项合约地址、`deposit.pool.requested.total`、`minipoolQueue.getEffectiveCapacity()`、`getTargetRethCollateralRate()`、`userDistributeDelay`（`1,575` epochs = 7 天 NO 独占窗口）与每座 Megapool `getUserCapital()`/`getNodeBond()`/`getDebt()`/`getExitingValidatorCount()`；
     - 强制校验 0 wei `rETH` 抵押守恒与 0 wei `DepositPool` 超额余额等式，精准核算每座及汇总退出 `toUser` 在 `targetCollateral` 缺口下的可烧留存与 `dual_deep_sequential_2tx` 区间归属，并自动识别 `v1.4_6arg` vs `upgraded_check_v141_gloas_abi`。
2. **非拆包 `2-tx` PBS 规范与 `16..28 ETH` 实链对拍缺陷修复（`dc591a3`）**
   - 升级 [pbs_bundle.py](../../src/oasis_agent/fastpath/pbs_bundle.py)、[reth_dual_deep_shadow.py](../../src/oasis_agent/fastpath/reth_dual_deep_shadow.py)、[run_reth_dual_deep_2tx_shadow_monitor.py](../../scripts/run_reth_dual_deep_2tx_shadow_monitor.py)、[run_reth_dual_deep_2tx_osaka_drill.py](../../scripts/run_reth_dual_deep_2tx_osaka_drill.py) 及配套测试（[test_pbs_bundle.py](../../tests/unit/test_pbs_bundle.py)、[test_reth_dual_deep_shadow.py](../../tests/unit/test_reth_dual_deep_shadow.py)、[test_run_reth_dual_deep_2tx_shadow_monitor.py](../../tests/unit/test_run_reth_dual_deep_2tx_shadow_monitor.py)、[test_run_reth_dual_deep_2tx_osaka_drill.py](../../tests/unit/test_run_reth_dual_deep_2tx_osaka_drill.py)，8 套件 207 测通过）：
     - 在 `pbs_bundle.py` 新增 `dual_deep_sequential_2tx` 模式、`buildernet` 目录项及独立隔离的 `UnsignedSequential2TxPbsBundleSpec`（`oasis.pbs-unsigned-sequential-2tx-spec.v1`，保持 `eth_sendBundle`/`mev_sendBundle` 传输禁令不变），强制 `reverting_tx_hashes == []`、`dropping_tx_hashes == []`、`can_revert_flags == [False, False]`、`unsigned_only == True`、`raw_signed_tx_present == False`，并记录 `final_tx_bribe_share_bps` / `bribe_concentrated_on_final_tx` 退返对齐遥测；通过可选 `--include-pbs-bundle-spec`（默认关闭保持 Wave 53–60 逐比特兼容）接入影子捆绑与 fail-closed 核验；
     - 修复 `run_reth_dual_deep_2tx_shadow_monitor.py` 全部三处对拍透传缺陷：（1）显式透传 `min_dual_leg_reth_wei`（含 `0`，消除静默回落 `0.1 rETH` 的约束错配）；（2）自定义 `LiveOsakaDrillRunner` 兼容透传全部对拍参数；（3）全量透传 `ekubo_per_crossed_tick_gas`、`wsteth_per_crossed_tick_gas`、`split_grid_steps`、`bribe_share_bps` 与 `slippage_bps` 至自动 Docker Osaka 演练器。
3. **第 30 / 31 类雷达 `min_dual_leg_reth_wei` 摄入、后端重验与纯 DOM 徽章（`35541a3`）**
   - 升级 [run_opportunity_radar.py](../../scripts/run_opportunity_radar.py)、[routers_radar.py](../../src/oasis_agent/server/routers_radar.py)、[radar.js](../../src/oasis_agent/server/static/radar.js) 及三套雷达测试（[test_opportunity_radar.py](../../tests/unit/test_opportunity_radar.py)、[test_server_radar_api.py](../../tests/unit/test_server_radar_api.py)、[test_console_radar.py](../../tests/unit/test_console_radar.py)，1,611 测通过，12 本地模块 0 `innerHTML`）：
     - 对第 30 类（`reth_live_deposit_regime`）与第 31 类（`reth_burnable_collateral_regime`）条件透传可选 `min_dual_leg_reth_wei`（缺失时完全省略键名以 100% 兼容 Wave 57–60 雷达快照）；后端与前端纯 BigInt 均执行边界（`1 .. 100 rETH`）、`available=false` 非空拒绝与 `dual_deep_sequential_2tx` 下 `max_burn >= 2 * min_dual_leg` 语义防篡改校验，并在双面板同屏渲染 `min_leg=...` 纯 DOM 徽章。

---

## 3. Aleph 四项 2027-01-02 真实以太坊主网零成本实证（全部 `USD 0`）

### A. Proof 1：实时 3 请求 `USD 0` Saturn-1 退出本金与抵押缓冲预测（块 `26,759,161`，`8c6f3966…` + 0-RPC 回放 `f9ff17b7…`）

- 实时采集块 **`26,759,161`**（`0x63ae73ea9b…`，`el_requests_used = 3`，`USD 0`，`report_sha256 = 8c6f39662d31848281d29f6d43f65600f580076f7633228bef24971d8efb6c20`）与离线 `0 RPC` 快照回放（`f9ff17b7…`）产出完全一致的 **`forecast_binding_sha256 = f4e740a1f8ec1619354d35a5f44ded0cbe253840f95ecc50393a90c3d9b4f1dd`**：
  - `abi_version = v1.4_6arg`、`target_collateral_rate_wad = 10^16`（`1.00%`）、`target_collateral_eth_wei = 3,420.776682 ETH`、`collateral_shortfall_eth_wei = 3,420.776682 ETH`（`rETH` 实持 `59,063,753,772 wei`，**0 wei 守恒通过**）；
  - `queue_total_demand_wei = 22,464.000000 ETH`、`deposit_pool_excess_balance_wei = 0`（**0 wei 队列等式通过**，`queue_deficit_to_excess_wei = 22,439.663680 ETH`）；
  - 4 座 Megapool 合计 **`69`** 位退出验证者（`50 + 10 + 8 + 1`）→ **`1,932.000000 ETH` `toUser`（`100%` 留存在 `RocketTokenRETH` 立即可烧、`0` 扫入队列、`aggregate_bypasses_deposit_pool_queue = true`、`4/4` 位于 `dual_deep_sequential_2tx_zone`）**，解锁后剩余缓冲缺口仍达 `1,488.776682 ETH`，NO 独占期 `1,575` epochs（`604,800 s` = 7 天）。

### B. Proof 2A & 2B：实时 `28 ETH`（单座 Saturn-1 退出）与 `16 ETH`（分界下侧）自动 Docker Osaka EVM 对拍 + 非拆包 `2-tx` PBS 规范（全部 `USD 0`）

- **Proof 2A · `28 ETH` 单验证者退出对拍（块 `26,759,161`，`0.2489 Gwei`，`9` 次免费 RPC，`cb55c506…`）**：
  - 选出 **`dual_deep_sequential_2tx`（`264 B`、`75.20%` Ekubo vs 实链 `75.21%`）**，离线净利 `0.6107541461 ETH` vs Docker Osaka EVM `0.6107651636 ETH`（`542,616` gas、`0 wei` 残差、无共享池），绝对误差仅 **`0.000011018 ETH`（`0.0180 bps` / `<= 1 bps`）**，**`winner_agreement = true`**、通过 `verified_within_threshold`；
  - 同步产出经验证的非拆包 `2-tx` PBS 规范（`spec_sha256 = 01068128…`、`reverting_tx_hashes = []`、`dropping_tx_hashes = []`、`can_revert_flags = [false, false]`、`builders = [buildernet, titan, beaverbuild, flashbots]`、`unsigned_only = true`、`raw_signed_tx_present = false`），并实时暴露 `final_tx_bribe_share_bps = 2496`（`bribe_concentrated_on_final_tx = false`，直接锁定 Wave 62 末笔集中贿赂优化项）。
- **Proof 2B · `16 ETH` 分界下侧对拍（块 `26,759,165`，`0.2346 Gwei`，`9` 次免费 RPC，`e7714c33…`）**：
  - 选出 **`ekubo_direct_only`（`100 B`、`100.00%`）**，离线净利 `0.3716849764 ETH` vs Docker Osaka EVM `0.3716880698 ETH`（`225,991` gas），绝对误差仅 **`0.000003093 ETH`（`0.0083 bps` / `<= 1 bps`）**，**`winner_agreement = true`**、通过 `verified_within_threshold`，实链双向闭环验证 `16 ETH -> 100 B` 与 `28 ETH -> 264 B 2-tx` 精确转换。

### C. Proof 3：实时 7 请求 `USD 0` Saturn-1 CL+EL 联合巡检 Tick #5（`--resolve-rocket-storage`，块 `26,759,172` / Slot `16,000,320`，`637b5300…`）

- 链式续采 Wave 60 Tick #4（`d98ec804…`）推进至 `sequence_index = 5`、`rolling_history_count = 5`（`joint_binding_sha256 = 677f1bfe…`，`7` 次免费 RPC，`USD 0`）：
  - `0x3fe49eae…` 解锁倒计时推进至 **`969,600 s`（`11d 5h 20m`，UTC `2027-01-12T23:44:23Z`）**，捕获 `immediately_burnable_eth_wei = 59,063,753,772 wei`（精确 sub-`10^12 wei` 粉尘，**0 wei 守恒通过**），`deposit_pool_surge_is_queue_locked = true`、`immediate_burnable_surge_detected = false`、`legacy_stale_address_phantom_detected = true`。

### D. Proof 4A & 4B：`0.1 rETH` 实时存款池前沿（`f09e4494…`）与 Wave 61 31 产物 / `40` 键雷达 + FastAPI `6/6` 五重篡改 fail-closed 核验（`af55c900…`）

- **Proof 4A**：在主网块 **`26,759,173`**（`0.2568 Gwei`，`9` 次免费 RPC，`USD 0`）运行 `run_reth_live_deposit_regime`（`3,305 gas/tick + 0.1 rETH` 地板，`report_sha256 = f09e4494…`），全 **`56/56`** 单元 **0 wei Rust == Python 对齐**；
- **Proof 4B**：生成 Wave 61 31 产物 / `40` 键雷达 `opportunity-radar-wave61-31artifacts-floor-ui-20270102`（同时摄入 `28 ETH` 26 类监控 `cb55c506…`、Tick #5 29 类 `637b5300…`、`0.1 rETH` 30 类 `f09e4494…` 与 `0.1 rETH` 31 类 `1cbe2aab…`，`radar_report_sha256 = af55c900b6f26c1f2c345ae68e2cd58f2f99944537e159e62516b18dc704d94c`）：
  - FastAPI **6/6** 路由返回 HTTP `200`，`/api/v1/radar/reth-burn` 同步透出第 30/31 类 `"min_dual_leg_reth_wei": "100000000000000000"` 及第 29 类 `"immediately_burnable_eth_wei": "59063753772"`；
  - 全部 **5 组重签篡改**（`30th_floor_resealed`、`31st_floor_resealed`、`31st_floor_semantic_2x`、`29th_audit_resealed`、`28th_audit_resealed`）均触发 **6/6 路由 fail-closed 返回 HTTP `503`**。

---

## 4. 本地全量与安全验收结果（`63e1d67`）

| 验收项目 | 结果 |
| --- | --- |
| `make check`（Rust + Solidity + Ruff + Mypy + Pytest + 前端） | **通过**（Python **11,902** 通过 / 21 项沙箱 Unix 套接字跳过 / **138** 子测试、Foundry **286** 合约测试、Rust **150** 测试、前端 **12** 本地模块，仅保留 10 条既有 `os.fork()` 弃用提示） |
| `make security-check`（`pip-audit` + `bandit --ignore-nosec` + `check_secrets`） | **0 漏洞 / 0 问题**（**362,101 LOC**）/ 密钥门禁通过 |
| `make contract-security-check`（Slither `--fail-pedantic`） | **0 告警**（115 合约 / 94 检测器） |
| `make live-deployment-check profit-deployment-check` | **通过**（`execution_eligible: false`） |
| GitHub Actions CI ([`53179780376`](https://github.com/vimday/oasis-agent/actions/runs/53179780376)) | **4/4 全绿**（连续 **35 个 Wave 27–61** 全绿！） |

---

## 5. 下一步安全推进建议（Wave 62）

1. **将第 32 类 Saturn-1 退出本金预测产物（`oasis.reth-saturn-exit-settlement-forecast.v1`）接入 Opportunity Radar（清单扩至 41 项）**：在控制台同屏直显 `1,932 ETH` / 69 位退出验证者 `toUser`、`3,420.78 ETH` 目标缓冲缺口、`v1.4` vs `v1.4.1` Gloas ABI 版本警戒与 7 天 NO 独占窗口倒计时。
2. **在 `reth_dual_deep_shadow.py` / `pbs_bundle.py` 新增可选 `--concentrate-bribe-on-final-tx` 策略（响应 Proof 2A 遥测 `final_tx_bribe_share_bps = 2496`）**：在 `tx2` 毛利覆盖范围内把 `2-tx` 捆绑条件贿赂集中至末笔 `tx2`（并在 `tx2` 毛利不足时精确记录可集中上限与残余分摊），实现 Titan `refundIndex` / Beaverbuild `refundTxHashes` 最优原子退返对齐，并做 `28 ETH` / `56 ETH`（2 座同块批量退出）Osaka EVM 实链对拍。
3. **补齐多体量单次分叉扫描（`--surge-sweep-eth "16,20,24,28,56"`）与后 BIP-928 Curve `StableSwap-NG` / Fluid DEX `wstETH-ETH` 只读流动性快照探针**，为 2027-01-12 解锁波峰与 2027-01-26 Glamsterdam `EIP-7732`/`EIP-7928` 升级提前完成只读深度与延迟基准准备。
