# Wave 62 验证记录：PR #29 主干合入、32 产物 / `41` 键退出本金雷达、单分叉 5 档 `16..56 ETH` 实链 Osaka 分界对拍与末笔集中贿赂（`56 ETH` 超额 `+0.1653 ETH` / `0.0073 bps`）、及后 BIP-928 Curve 4 池实测（`curve_wsteth_reth_crypto` 领先 UniV4 `+9 bps`）

- 日期：2027-01-02
- 前序主干合入：[PR #29](https://github.com/vimday/oasis-agent/pull/29)（Wave 61）已正式合入 `origin/main`（`751ab20`，PR 检查 8/8 全绿）
- 工作分支：`wave62/radar-32nd-exit-forecast-final-tx-bribe-and-secondary-venues`
- 代码提交栈：`07beb7b`（Track 3 3 请求 `USD 0` Curve `rETH` & `wstETH/rETH` 4 池深度与 EIP-170 适配器裁决探针）→ `8312473`（Track 1 第 32 类 Saturn-1 退出本金预测产物接入 Opportunity Radar 41 键清单、后端纵深校验与纯 DOM 面板）→ `d0180d6`（Track 2 可选 `--concentrate-bribe-on-final-tx` 末笔集中贿赂与单次采集/单次分叉 `--surge-sweep-eth` 多体量对拍）→ `d5fab5c`（将 `test_reth_curve_venues.py` 规范断言改为 AST 校验以满足 `test_no_future_annotations_imports` 门禁）
- GitHub Actions CI（代码 `d5fab5c`）：Run [`53227679915`](https://github.com/vimday/oasis-agent/actions/runs/53227679915) **4/4 全绿**（连续 **36 个 Wave 27–62** 全绿！）
  - `Rust fastpath kernel`（`1m6s`）、`Profit-engine deployment confinement`（`2m9s`）、`Solidity hook`（`2m27s`）、`Python safety and accounting`（`17m41s`）
- 权限与资金边界：全程 **只读 / 影子 / 离线 / 本地回环 Docker Osaka Anvil**，零合约字节码改动，零私钥，零主网签名与广播，零付费 RPC（全部 `USD 0` PublicNode），所有工件与 API 永久锁定 `execution_eligible: false`、`release_permitted: false`、`promotion_evaluated: false`、`counts_toward_direct_5bps_gate: false`，直连三池静态 **5 bps** 验收门禁严格未变。

---

## 1. 工程交付摘要（三线零冲突并行合入）

1. **第 32 类 Saturn-1 退出本金预测雷达与 `41` 键清单（`8312473`）**
   - 升级 [run_opportunity_radar.py](../../scripts/run_opportunity_radar.py)、[routers_radar.py](../../src/oasis_agent/server/routers_radar.py)、[radar.js](../../src/oasis_agent/server/static/radar.js) 及三套雷达测试（[test_opportunity_radar.py](../../tests/unit/test_opportunity_radar.py)、[test_server_radar_api.py](../../tests/unit/test_server_radar_api.py)、[test_console_radar.py](../../tests/unit/test_console_radar.py)，1,678 测含 67 项 Wave 62 新测，12 模块 0 `innerHTML`）：
     - 新增 `--reth-saturn-exit-settlement-forecast-json`（第 **32** 类：`oasis.reth-saturn-exit-settlement-forecast.v1` → 54 键 `reth_saturn_exit_settlement_forecast` 与清单键 `reth_saturn_exit_settlement_forecast_sha256`，清单扩至 **`41`** 项，完全向后兼容历史 40 键清单）；
     - 后端与前端纯 BigInt 同步执行 0 wei `rETH` 抵押守恒、0 wei DepositPool 队列需求/超额/缺口等式、目标缓冲缺口与 `retained + swept == total_exiting_to_user`、队列绕过语义、`abi_version`（`v1.4_6arg` / `upgraded_check_v141_gloas_abi`）、`dual + ekubo + below == tracked_megapool_count` 与 7 天 NO 独占窗口强校验，任意篡改均 fail-closed 返回 HTTP `503` 并清空 DOM。
2. **可选末笔集中贿赂（`--concentrate-bribe-on-final-tx`）与单采集/单分叉多体量对拍（`--surge-sweep-eth`）（`d0180d6`）**
   - 升级 [reth_dual_deep_shadow.py](../../src/oasis_agent/fastpath/reth_dual_deep_shadow.py)、[run_reth_dual_deep_2tx_shadow.py](../../scripts/run_reth_dual_deep_2tx_shadow.py)、[run_reth_dual_deep_2tx_shadow_monitor.py](../../scripts/run_reth_dual_deep_2tx_shadow_monitor.py) 及配套测试（[test_reth_dual_deep_shadow.py](../../tests/unit/test_reth_dual_deep_shadow.py)、[test_run_reth_dual_deep_2tx_shadow_monitor.py](../../tests/unit/test_run_reth_dual_deep_2tx_shadow_monitor.py)，94/94 测通过）：
     - 新增零默认 `concentrate_bribe_on_final_tx: bool = False`（默认 `False` 逐比特保持 Wave 53–61 兼容）：开启后将 `tx2_bribe_wei` 推进至 `min(combined_bribe_wei, tx2_max_bribe_headroom_wei)`（严格以 `tx2` 独立扣 Gas 后净利与 `uint64` 上限封顶，确保 `tx2` 永不亏损回滚），精确 0 wei 保持 `tx1_bribe + tx2_bribe == combined_bribe`，实时回写紧缩 Calldata 与 `pbs_bundle_spec`，并新增 `bribe_concentration_policy` fail-closed 核验；
     - 新增 `--surge-sweep-eth`（2..16 档严格递增体量，schema `oasis.reth-dual-deep-2tx-crossover-sweep.v1`）：仅需 `8` 次免费 RPC（1 组同块快照）+ **1 次 Docker Osaka Anvil 分叉**即可对整条体量梯队完成全量 `selected_route` 实链对拍与单调分界测定。
3. **后 BIP-928 Curve `rETH` & `wstETH/rETH` 4 池流动性深度与 EIP-170 适配器裁决探针（`07beb7b` + `d5fab5c`）**
   - 新增 [reth_curve_venues.py](../../src/oasis_agent/fastpath/reth_curve_venues.py)、[probe_reth_curve_venues.py](../../scripts/probe_reth_curve_venues.py) 与 [test_reth_curve_venues.py](../../tests/unit/test_reth_curve_venues.py)（56 测含 32 例篡改矩阵，schema `oasis.reth-curve-venues-probe.v1`）：
     - 面向主网 Curve `MetaRegistry` 实证的 4 座活跃 `rETH` 池（直连 `0x9efe1a1c…` / `0x0f315981…` + 二跳 `0x447ddd49…` / `0x2570f1bd…`），以 `3` 次免费 RPC（`USD 0`，另支持 0-RPC 离线回放）动态核验 `coins(0)/coins(1)`、实采 `(1, 5, 10, 24, 28, 56)` ETH `get_dy` 曲线，并支持 0-RPC 同块对比 Ekubo+UniV4 基线产出客观 EIP-170 适配器决策（保护 `OasisAtomicRethBurnExecutor` 剩余 `2,429 B` 字节码裕量）。

---

## 2. Aleph 四项 2027-01-02 真实以太坊主网零成本实证（全部 `USD 0`）

### A. Proof 2：单次采集（`8` RPC）+ 单次 Docker Osaka Anvil 分叉 5 档 `16..56 ETH` 精确分界对拍 + 末笔集中贿赂（块 `26,761,117`，`4a8e8089…`）

- 一次 `8` 请求主网快照 + **1 次 Docker Osaka Anvil 分叉**（`total_rpc_requests_used = 8`、`osaka_drill_invocations = 1`、`USD 0`，`block_number = 26,761,117`，`baseFee = 0.2828 Gwei`，`report_sha256 = 4a8e80899bfddd315fef9548d22cc4291794b43130a05200ad163ddfea2ba904`）：
  - 达成 **`5/5`（`100%`）`winner_agreement = true`**、**`5/5` `<= 1 bps` 精确对拍通过**，首次在单分叉实链上确立严格单调分界 **`largest_single_tx_eth_wei = 20.00 ETH` → `smallest_dual_2tx_eth_wei = 24.00 ETH`（`monotonic_crossover = true`）**：

| 体量 | 胜出路线 | Calldata | 离线净利 | Osaka EVM 实链净利 | 绝对误差 | `2-tx` 相对单池净增 | 末笔 `tx2` 贿赂占比（集中后） |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `16 ETH` | `ekubo_direct_only` | `100 B` | `0.377793 ETH` | `0.377798 ETH` | `0.000004661 ETH`（`0.0123 bps`） | `-0.000163 ETH` | `100.00%`（单笔） |
| `20 ETH` | `ekubo_direct_only` | `100 B` | `0.460692 ETH` | `0.460693 ETH` | `0.000001194 ETH`（`0.0026 bps`） | `-0.000016 ETH` | `100.00%`（单笔） |
| `24 ETH` | `dual_deep_sequential_2tx` | `264 B` | `0.540491 ETH` | `0.540504 ETH` | `0.000013433 ETH`（`0.0249 bps`） | **`+0.002146 ETH`** | `12.58%`（`tx2` 满额 `0.061222 ETH`） |
| **`28 ETH`**（1 座 Saturn-1 退出） | `dual_deep_sequential_2tx` | `264 B` | `0.618816 ETH` | `0.618830 ETH` | `0.000013426 ETH`（`0.0217 bps`） | **`+0.008128 ETH`** | `21.10%`（`tx2` 满额 `0.117561 ETH`） |
| **`56 ETH`**（2 座同块退出） | `dual_deep_sequential_2tx` | `264 B` | **`1.127847 ETH`** | **`1.127855 ETH`** | `0.000008195 ETH`（`0.0073 bps`） | **`+0.165315 ETH`（`+17.17%`）** | **`49.24%`**（`tx2` 满额 `0.499869 ETH`） |

### B. Proof 1：实时 3 请求 `USD 0` Curve 4 池深度实测与头对头基线裁决（块 `26,761,120`，`72b386ff…` + 0-RPC 回放 `5f42a95f…`）

- 实时采集块 **`26,761,120`**（`el_requests_used = 3`，`USD 0`，`report_sha256 = 72b386ffb7873f3de18c16fe19b561697cdf627e01bf96fdda431734bb659f3e`）并与离线 0-RPC 回放（`5f42a95f…`）共享完全一致的 **`probe_binding_sha256 = a0b6b46e6ed25051d451e3359f060b1078394bc670d9462827e9880e9501ac47`**，同时头对头比对 Proof 2 同分钟主网 Ekubo+UniV4 快照：
  - 4 座 Curve 池合计持有 **`119.20 rETH`**（`197.69 ETH` 总 TVL），其中直连池（`18.31 rETH`）在 `24 ETH` 严重枯竭（`-4,852 bps` 落后 Ekubo），确认**直连仍完全保持 Ekubo Core**；
  - **重大实链发现**：二跳池 **`curve_wsteth_reth_crypto`（`0x2570f1bd5d2735314fc102eb12fc1afe9e6e7193`，`47.34 rETH` 储备，与 `0x447ddd49…` 合计 `100.89 rETH`）在 `24 ETH` 录得 `+194 bps` 毛利，领先实时 UniV4 `wstETH/rETH` 基线 `+9 bps`**（`28 ETH` 仅差 `-10 bps`），触发客观裁决 **`adapter_verdict = evaluate_curve_wsteth_second_leg_adapter`**，锁定为 Wave 63 第三独立深池离线/分叉评估目标！

### C. Proof 3A & 3B：实时 7 请求 Tick #6 巡检（`fbc6929b…`）与 3 请求退出本金预测刷新（`c6f70ad7…`）

- **Tick #6**（块 **`26,761,121`** / Slot **`16,002,281`**，累计推进 `+9,420` 块 / `+10,469` slots，`sequence_index = 6`，`report_sha256 = fbc6929bce1cacffd34ba12f9d2a7e4834f0919b91bee302d82d84400612ae84`）：`0x3fe49eae…` 倒计时推进至 **`946,068 s`（`10d 22h 47m`）**，`immediately_burnable_eth_wei = 1 wei`（0 wei 守恒通过），队列锁判定持续稳定。
- **退出本金预测刷新**（同块 **`26,761,121`**，`report_sha256 = c6f70ad77d4480a33bc7b690e65598f9583ecf80f7eabdb68dfae15c4866be46`）：`abi_version = v1.4_6arg`、`collateral_shortfall = 3,420.756263 ETH`、`69` 退出验证者 = **`1,932.000000 ETH` `toUser` 100% 留存立即可烧**、`0` 扫入 `22,464 ETH` 队列。

### D. Proof 4：Wave 62 **32 产物 / `41` 键**雷达与 FastAPI `6/6` 六重篡改 fail-closed 核验（`c85ca284…`）

- 首次建成 **32 产物 / `41` 键**雷达 `opportunity-radar-wave62-32artifacts-exit-forecast-20270102`（`radar_report_sha256 = c85ca284f82d726961f99eaee48163213974f34e2ede48b5242c70f1d4c10558`，摄入第 32 类 `c6f70ad7…` 与 Tick #6 29 类 `fbc6929b…`）：
  - FastAPI **6/6** 路由返回 HTTP `200`，`/api/v1/radar/reth-burn` 准确返回第 32 类 `total_exiting_to_user_eth_wei = 1932000000000000000000`、`aggregate_bypasses_deposit_pool_queue = true`、`abi_version = v1.4_6arg`；
  - 全部 **6 组篡改**（`32nd_raw`、`32nd_conservation_resealed`、`32nd_queue_demand_resealed`、`32nd_retention_resealed`、`31st_floor_resealed`、`29th_audit_resealed`）均触发 **6/6 路由 fail-closed 返回 HTTP `503`**。

---

## 3. 本地全量与安全验收结果（`d5fab5c`）

| 验收项目 | 结果 |
| --- | --- |
| `make check`（Rust + Solidity + Ruff + Mypy + Pytest + 前端） | **通过**（Python 突破 **`12,033`** 通过 / 21 项沙箱 Unix 套接字跳过 / **138** 子测试、Foundry **286** 合约测试、Rust **150** 测试、前端 **12** 本地模块，仅保留 10 条既有 `os.fork()` 弃用提示） |
| `make security-check`（`pip-audit` + `bandit --ignore-nosec` + `check_secrets`） | **0 漏洞 / 0 问题**（**368,982 LOC**）/ 密钥门禁通过 |
| `make contract-security-check`（Slither `--fail-pedantic`） | **0 告警**（115 合约 / 94 检测器） |
| `make live-deployment-check profit-deployment-check` | **通过**（`execution_eligible: false`） |
| GitHub Actions CI ([`53227679915`](https://github.com/vimday/oasis-agent/actions/runs/53227679915)) | **4/4 全绿**（连续 **36 个 Wave 27–62** 全绿！） |

---

## 4. 下一步安全推进建议（Wave 63）

1. **三深池（Ekubo Direct + UniV4 `wstETH/rETH` + Curve `0x2570f1bd…` `wstETH/rETH` CryptoSwap）`28–112 ETH` 离线+分叉经济增益评估（先不改任何合约字节码！）**：针对 Proof 1 发现的 **`+9 bps`（`24 ETH`）与 `47.34 rETH` 独立深度**，量化在 `28 / 56 / 84 / 112 ETH` 多座 Saturn-1 Megapool 同块退出时引入 Curve 二跳作为第 3 条独立深池的真实净收益增量与 Gas 权衡，再决定是否值得消耗部分 EIP-170 字节码裕量。
2. **将第 33 类 Curve 流动性探针（`oasis.reth-curve-venues-probe.v1`）与第 34 类多体量分界对拍（`oasis.reth-dual-deep-2tx-crossover-sweep.v1`）接入 Opportunity Radar（清单扩至 43 项）**，在控制台直接呈现实时分界线（`20 -> 24 ETH`）与 Curve 相对基线价差裁决。
3. **继续零成本追踪 `0x3fe49eae…`（已进入 `10d 22h` 区间）并调研 Fluid DEX `wstETH-ETH`（`0.009%` 费率）作为 `ETH -> wstETH` 第一跳替代 Ekubo `0.50 bps` 的潜在降本空间**。
