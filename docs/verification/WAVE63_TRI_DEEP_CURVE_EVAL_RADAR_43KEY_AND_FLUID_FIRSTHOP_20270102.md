# Wave 63 验证记录：PR #30 主干合入、三深池 Curve 共享首跳经济评估（`112 ETH` `+0.1200 ETH` / `+608 bps`）、2-RPC Fluid DEX Pool #1 首跳实测（`9,939.79 wstETH` / `56 ETH` 净反超 & 消除 `112 ETH` Ekubo 悬崖）与 34 产物 / `43` 键机会雷达

- 日期：2027-01-02
- 前序主干合入：[PR #30](https://github.com/vimday/oasis-agent/pull/30)（Wave 62）已正式合入 `origin/main`（`8a107f5`，PR 检查 8/8 全绿，含文档 CI [`53229824877`](https://github.com/vimday/oasis-agent/actions/runs/53229824877) 4/4 全绿）
- 工作分支：`wave63/tri-deep-curve-eval-radar-43key-and-fluid-firsthop`
- 代码提交栈：`64a5e80`（Track 3 2 请求 `USD 0` Fluid DEX Pool #1 `wstETH/ETH` 首跳流动性与 Ekubo 头对头探针）→ `859bf27`（Track 1 0-RPC 三深池 Curve 二跳与共享 `Ekubo ETH/wstETH` 首跳消耗及 EIP-170 字节码经济评估器）→ `195f545`（Track 2 第 33 类 Curve 4 池深度探针与第 34 类多体量分界对拍接入 Opportunity Radar `43` 键清单、后端纵深校验与纯 DOM 面板）
- GitHub Actions CI（代码 `195f545`）：Run [`53234611158`](https://github.com/vimday/oasis-agent/actions/runs/53234611158) **4/4 首次推送全绿**（连续 **37 个 Wave 27–63** 全绿！）
  - `Rust fastpath kernel`（`1m0s`）、`Solidity hook`（`2m1s`）、`Profit-engine deployment confinement`（`2m24s`）、`Python safety and accounting`（`20m49s`）
- 权限与资金边界：全程 **只读 / 影子 / 离线**，零合约字节码改动，零私钥，零主网签名与广播，零付费 RPC（全部 `USD 0` PublicNode），所有工件与 API 永久锁定 `execution_eligible: false`、`release_permitted: false`、`promotion_evaluated: false`、`counts_toward_direct_5bps_gate: false`，直连三池静态 **5 bps** 验收门禁严格未变。

---

## 1. 工程交付摘要（三线零冲突并行合入，+256 项新测）

1. **0-RPC 三深池 Curve 二跳共享首跳消耗与 EIP-170 经济评估器（`859bf27`）**
   - 新增 [reth_tri_deep_curve_eval.py](../../src/oasis_agent/fastpath/reth_tri_deep_curve_eval.py)、[analyze_reth_tri_deep_curve_eval.py](../../scripts/analyze_reth_tri_deep_curve_eval.py) 与 [test_reth_tri_deep_curve_eval.py](../../tests/unit/test_reth_tri_deep_curve_eval.py)（65 测含 30 例 fail-closed 篡改矩阵，schema `oasis.reth-tri-deep-curve-eval.v1`）：
     - 在零 RPC 条件下，以纯整数同网格（`24 / 28 / 56 / 84 / 112 ETH` × `0.05..2.00 Gwei`）对比基线 **Incumbent A**（`dual_deep_sequential_2tx`：Ekubo 直连 + UniV4 `wstETH/rETH`）、**Candidate B**（`ekubo_plus_curve_wsteth_2tx`：Ekubo 直连 + Curve `0x2570f1bd…`）与 **Candidate C**（`tri_deep_sequential_3tx`：Ekubo 直连 + UniV4 + Curve 三池顺序分流）；
     - 严格使用**无外推保守分段线性下界**对 Curve `get_dy` 梯队建模（硬封顶于 `max_safe_size_eth` 与 `<= 90%` 储备），对 Candidate C **精确执行共享 `Ekubo ETH/wstETH` 首跳的合并消耗报价**（`W_v4 + W_curve` 合并走 `quote_ekubo_eth_wsteth_exact_out`，杜绝深度重复计算），量化 `shared_first_hop_marginal_slippage_wei`、显式记录跨块偏移 `block_drift_curve_vs_cl`，并输出保护 `OasisAtomicRethBurnExecutor` 剩余 `2,429 B` 裕量的客观 EIP-170 裁决 `curve_adapter_contract_verdict`。
2. **2-RPC `USD 0` Fluid DEX Pool #1（`wstETH/ETH`）首跳流动性与 Ekubo 头对头探针（`64a5e80`）**
   - 新增 [reth_fluid_wsteth_probe.py](../../src/oasis_agent/fastpath/reth_fluid_wsteth_probe.py)、[probe_reth_fluid_wsteth_firsthop.py](../../scripts/probe_reth_fluid_wsteth_firsthop.py) 与 [test_reth_fluid_wsteth_probe.py](../../tests/unit/test_reth_fluid_wsteth_probe.py)（77 测含 37 例重签篡改矩阵，schema `oasis.reth-fluid-wsteth-probe.v1`）：
     - 先在主网通过 `FluidDexFactory`（`0x91716c4e…`，51 池全扫）实证 Fluid 全网仅存在 1 座 `wstETH/ETH` 池（**Pool #1 `0x0b1a513ee24972daef112bc777a5610d4325c9e7`**，无 `rETH` 池），并实证 `swapIn(False, amt, 0, 0x...dead)` 在零 `msg.value` 下经 `Multicall3.aggregate3(allowFailure=True)` 返回的 `FluidDexSwapResult(uint256)`（`0xb3bfda99`）与带真值 `ETH` 调用逐 wei 0 误差一致；
     - 仅需 **`2` 次免费 RPC**（块头 + 单次 `Multicall3.aggregate3` 同块打包链 ID/块高/父哈希守卫、`FluidDexReservesResolver2` `0xc93876c0…` 27 字调整后储备、`wstETH.stEthPerToken()` 与 `(1, 5, 10, 24, 28, 56, 112)` ETH 七档实盘报价），另支持 0-RPC 离线回放及对 `--wsteth-pools-json` 中 Ekubo `ETH/wstETH`（`0.50 bps`）的纯整数二分头对头净 Gas 比拼与 EIP-170 裁决。
3. **第 33 类 Curve 4 池深度探针 & 第 34 类多体量分界对拍接入 Opportunity Radar（`41 -> 43` 键清单，`195f545`）**
   - 升级 [run_opportunity_radar.py](../../scripts/run_opportunity_radar.py)、[routers_radar.py](../../src/oasis_agent/server/routers_radar.py)、[radar.js](../../src/oasis_agent/server/static/radar.js) 及三套雷达测试（[test_opportunity_radar.py](../../tests/unit/test_opportunity_radar.py)、[test_server_radar_api.py](../../tests/unit/test_server_radar_api.py)、[test_console_radar.py](../../tests/unit/test_console_radar.py)，1,796 测含 114 项 Wave 63 新测，12 模块 0 `innerHTML`）：
     - 新增 `--reth-curve-venues-probe-json`（第 **33** 类：`oasis.reth-curve-venues-probe.v1` → 27 键 `reth_curve_venues_probe` 与清单键 `reth_curve_venues_probe_sha256`）与 `--reth-dual-deep-crossover-sweep-json`（第 **34** 类：`oasis.reth-dual-deep-2tx-crossover-sweep.v1` → 34 键 `reth_dual_deep_crossover_sweep` 与清单键 `reth_dual_deep_crossover_sweep_sha256`），清单扩至 **`43`** 项并完整向后兼容历史 40/41 键清单；
     - 后端纯整数校验（零 `scripts.*` 跨层导入、零浮点、锁死全部非授权标志）与前端纯 BigInt/纯 DOM 面板同步渲染 Curve 4 池深度/EIP-170 裁决与 `16..56 ETH` 分界对拍/末笔集中贿赂徽章，任意篡改均 fail-closed 返回 HTTP `503` 并清空 DOM。

---

## 2. Aleph 四项 2027-01-02 真实以太坊主网零成本实证（全部 `USD 0`）

### A. Proof 1：0-RPC 三深池 Curve 二跳共享首跳经济评估（`9a56bfaf…`，跨块漂移 `+3` 透明披露）

- 基于 Wave 62 同分钟主网实采快照（块 `26,761,117` Ekubo+UniV4 `3085450b…`/`a2ecf2e3…` 与块 `26,761,120` Curve `72b386ff…`，`same_block_all_three = false`、`block_drift_curve_vs_cl = +3`、`0 RPC`、`report_sha256 = 9a56bfaf775712a09ac190dac7dd6adc8714411c13e5abdf49436dcc4e2319eb`、`eval_binding_sha256 = 82993524330162648c537a74d25a097d7c1c54bf87aff6fa94b712d00e98ffbf`）：
  - **30/30** 个 `(体量, baseFee)` 单元全部优于 Incumbent A（`dual_deep_sequential_2tx`）：其中 Candidate B 胜出 `8/30`、**Candidate C（`tri_deep_sequential_3tx`）胜出 `22/30`**；
  - 触发客观 EIP-170 裁决 **`evaluate_curve_adapter_bytecode_budget`**（剩余 `2,429 B` - 预估 `1,200 B` = `1,229 B`，最大净增为 `0.0050 ETH` 门槛的 **24 倍**）：

| 体量（`0.25 Gwei`） | 胜出策略 | Incumbent A 净利 | Cand B 净增 | Cand C 净增 | 最优相对增幅 | 共享 Ekubo 首跳边际滑点 |
| ---: | --- | ---: | ---: | ---: | ---: | ---: |
| `24 ETH` | `ekubo_plus_curve_wsteth_2tx` | `0.540517 ETH` | **`+0.015139 ETH`** | `+0.015113 ETH` | `+280 bps` | `+0.000000 ETH` |
| `28 ETH`（1 座退出） | `ekubo_plus_curve_wsteth_2tx` | `0.618843 ETH` | **`+0.019657 ETH`** | `+0.019631 ETH` | `+317 bps` | `+0.000000 ETH` |
| `56 ETH`（2 座同块） | **`tri_deep_sequential_3tx`** | `1.127877 ETH` | `+0.021991 ETH` | **`+0.044416 ETH`** | **`+393 bps`** | `+0.000444 ETH` |
| `84 ETH`（3 座同块） | **`tri_deep_sequential_3tx`** | `1.578924 ETH` | `-0.115162 ETH` | **`+0.086385 ETH`** | **`+547 bps`** | `+0.002131 ETH` |
| **`112 ETH`**（4 座同块） | **`tri_deep_sequential_3tx`** | `1.973431 ETH` | `-0.411762 ETH` | **`+0.120023 ETH`** | **`+608 bps`** | **`+0.014343 ETH`**（未共享潜力 **`+0.134366 ETH`**） |

- **关键结构发现**：在 `112 ETH` 下，`Ekubo ETH/wstETH` 首跳触及 `61.6859 wstETH` 深度天花板（`hit_tick_cap = True`），仅因 `tx2` 与 `tx3` 共用 `Ekubo ETH/wstETH` 首跳就损失 **`+0.014343 ETH`** 边际滑点！

### B. Proof 2：2-RPC `USD 0` Fluid DEX Pool #1（`wstETH/ETH`）主网实测与 Ekubo 头对头比拼（块 `26,761,519`，`4623c7f8…` + 0-RPC 回放 `6f59fae0…`）

- 实时采集块 **`26,761,519`**（`el_requests_used = 2`，`USD 0`，`baseFee = 0.2536 Gwei`，`report_sha256 = 4623c7f8149b35143857d32792b83d75bf000995df8c8b4460127b8402ff6f96`）并与离线 0-RPC 回放（`6f59fae0…`）共享完全一致的 **`probe_binding_sha256 = 3fd93cce089ffd0532ae985baf8ab15098d3285e2b95e3481d2eba0be81b97fb`**：
  - Pool #1 实测可用容量高达 **`9,939.79 wstETH`**（可提取 `5,740.14` + 可借出 `4,199.65 wstETH`）与 **`6,447.63 ETH`**，费率 `1.00 bps`，预言机中心价 `1.253553 ETH/wstETH` 与 `stEthPerToken()` 偏差 **`0.000 bps`**；
  - `7/7` 档位全获精确 `FluidDexSwapResult(uint256)` 报价，`112 ETH` 相对 `1 ETH` 价格冲击仅 **`+0.023 bps`**，在 **`56 ETH`** 净 Gas 反超 Ekubo（扣除 `45,000` Gas 增量后净胜 `+0.001298 ETH`），并在 **`112 ETH`** 彻底消除 Ekubo 深度悬崖（`89.387673` vs `61.685900 wstETH`，**`+27.701773 wstETH` / `+4,490.778 bps`**），触发客观裁决 **`evaluate_fluid_first_hop_for_multi_exit_surges`**：

| 体量 | Fluid 输出 (`wstETH`) | Fluid 冲击 vs `1 ETH` | Ekubo 输出 (`wstETH`) | Ekubo 跨 tick | Fluid − Ekubo (`wstETH`) | 毛差 (`bps`) | 扣 Gas 净差 (`ETH`) | Fluid 净胜 |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `1 ETH` | `0.798106` | `0.000 bps` | `0.798150` | `0` | `-0.000044` | `-0.552 bps` | `-0.000066 ETH` | `False` |
| `24 ETH` | `19.154536` | `+0.004 bps` | `19.155125` | `0` | `-0.000588` | `-0.308 bps` | `-0.000749 ETH` | `False` |
| `28 ETH` | `22.346957` | `+0.005 bps` | `22.347549` | `0` | `-0.000592` | `-0.265 bps` | `-0.000753 ETH` | `False` |
| **`56 ETH`** | **`44.693889`** | **`+0.011 bps`** | `44.692843` | `2` | **`+0.001045`** | **`+0.233 bps`** | **`+0.001298 ETH`** | **`True`** |
| **`112 ETH`** | **`89.387673`** | **`+0.023 bps`** | `61.685900`（悬崖） | `3` | **`+27.701773`** | **`+4,490.778 bps`** | **`+34.725647 ETH`** | **`True`** |

- **Proof 1 + Proof 2 战略闭环**：Proof 1 量化共享 `Ekubo ETH/wstETH` 在 `112 ETH` 损失 `+0.014343 ETH`；Proof 2 实证 Fluid Pool #1 在 `56..112 ETH` 净反超且与 Ekubo **100% 池隔离**，由此锁定 Wave 64 核心架构 —— **零共享池三路隔离 `3-tx`**（`tx1` Ekubo 直连 + `tx2` Ekubo `ETH/wstETH` → UniV4 + `tx3` Fluid `ETH/wstETH` → Curve `0x2570f1bd…`）！

### C. Proof 3：实时 7 请求 `USD 0` Tick #7 CL+EL 联合巡检（块 `26,761,532` / Slot `16,002,696`，`879ce722…`）

- 链式续采 Tick #6（`fbc6929b…`），累计推进 **`+9,831` EL 块 / `+10,884` CL slots**（`sequence_index = 7`，`4` Beacon + `3` EL = `7` 次免费 RPC，`report_sha256 = 879ce722dc562ca419106919e3be3cd52dca47467cb1c1e1be4eb7d69eda5062`，`joint_binding_sha256 = 49a5e74166f5c90cdffb9c8bca1c4dd662c7063c69bb5cf2eef8361534ce1b26`）：`0x3fe49eae…` 倒计时推进至 **`10d 21h 24m`**（`2027-01-12T23:44:23Z`），`immediately_burnable_eth_wei = 1 wei`（0 wei 守恒通过），`legacy_stale_address_phantom_detected = true`、`deposit_pool_surge_is_queue_locked = true` 持续稳定。

### D. Proof 4：Wave 63 **34 产物 / `43` 键**机会雷达与 FastAPI `6/6` 七重篡改 fail-closed 核验（`6015b8b5…`）

- 建成 **34 产物 / `43` 键**雷达 `opportunity-radar-wave63-34artifacts-curve-sweep-20270102`（`radar_report_sha256 = 6015b8b5b3e71d60d4c6c9b4cb24e2d9eb4ba36a4a88010edaf45ee2f1632c44`，摄入 Tick #7 `879ce722…`、第 33 类 Curve 实测 `72b386ff…`、第 34 类单分叉对拍 `4a8e8089…`）：
  - FastAPI **6/6** 路由（`/summary`、`/catalysts`、`/engines`、`/portfolio`、`/capacity`、`/reth-burn`）全部返回 HTTP `200`，精确呈现第 33 类 `adapter_verdict = evaluate_curve_wsteth_second_leg_adapter` / `best_wsteth_edge_bps = 194` 与第 34 类 `surge_count = 5` / `20 -> 24 ETH` `monotonic_crossover = true` / `all_osaka_winner_agreed = true`；
  - 全部 **7 组篡改**（`33rd_raw_unresealed`、`33rd_verified_pool_gt_count`、`33rd_auth_unlock`、`33rd_manifest_sha`、`34th_sweep_mono_break`、`34th_manifest_sha`、`32nd_exit_conservation`）均触发 **6/6 路由 fail-closed 返回 HTTP `503`**。

---

## 3. 本地全量与安全验收结果（`195f545`）

| 验收项目 | 结果 |
| --- | --- |
| `make check`（Rust + Solidity + Ruff + Mypy + Pytest + 前端） | **通过**（Python **`12,289`** 通过 / 21 项沙箱 Unix 套接字跳过 / **138** 子测试、Foundry **286** 合约测试、Rust **150** 测试、Ruff `1,289` 文件 0 告警、Mypy `472` 源文件 0 告警、前端 **12** 本地模块 0 `innerHTML`，仅保留 10 条既有 `os.fork()` 弃用提示） |
| `make security-check`（`pip-audit` + `bandit --ignore-nosec` + `check_secrets`） | **0 漏洞 / 0 问题**（**377,128 LOC**，`0` `#nosec`）/ 密钥门禁通过 |
| `make contract-security-check`（Slither `--fail-pedantic`） | **0 告警**（115 合约 / 94 检测器） |
| `make live-deployment-check profit-deployment-check` | **通过**（`execution_eligible: false`） |
| GitHub Actions CI ([`53234611158`](https://github.com/vimday/oasis-agent/actions/runs/53234611158)) | **4/4 首次推送全绿**（连续 **37 个 Wave 27–63** 全绿！） |

---

## 4. 下一步安全推进建议（Wave 64）

1. **零共享池三路隔离 `3-tx`（Ekubo Direct + Ekubo `ETH/wstETH` → UniV4 + Fluid `ETH/wstETH` → Curve `0x2570f1bd…`）同块捕获与纯整数经济/大阪分叉评估（继续零合约改动！）**：将 Wave 63 的 `reth_fluid_wsteth_probe` 与 `reth_tri_deep_curve_eval` 耦合，并支持单块同高同步捕获（消除 `+3` 块跨块漂移），验证 `56 / 84 / 112 ETH` 下通过 Fluid 首跳彻底收回 `+0.014343 ETH` 共享首跳滑点后的真实净增量与 EIP-170 拆包/独立辅助合约可行性。
2. **将第 35 类三深池 Curve 评估（`oasis.reth-tri-deep-curve-eval.v1`）与第 36 类 Fluid Pool #1 首跳探针（`oasis.reth-fluid-wsteth-probe.v1`）接入 Opportunity Radar（清单扩至 `45` 项）**，在控制台同屏呈现三池净增、共享首跳滑点与 Fluid `56 ETH` 交叉点。
3. **继续零成本追踪 `0x3fe49eae…`（已进入 `10d 21h` 区间，1 月 12 日首次 Saturn-1 退出解锁倒计时）与 `RocketStorage` 动态余额守恒**，为实链退出窗口提前固化只读观测基线。
