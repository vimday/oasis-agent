# Wave 28 · Rust `wstETH` 两跳热路径、PBS 对抗演练与主网自然成交实测

- 日期：2026-12-29
- 分支：`wave28/rust-wsteth-pbs-drill-and-natural-forward`（基于 Wave 27 绿线 `f891657`，未改动 `main` 与主工作区并行未提交变更）
- 核心代码提交：
  - `991b747` — `feat(reth,radar): add opt-in natural UniV4 wstETH swap capture/replay and Wave 27/28 radar ingestion`
  - `1eb6209` — `feat(pbs): add atomic_wsteth_two_hop executor mode and adversarial Osaka Anvil fork drill`
  - `cd05d1d` — `feat(rust,fastpath): add checked-U256/U512 wstETH two-hop multi-tick quoter, FFI, and 0-wei bridge parity`
- GitHub Actions CI：[`52432593273`](https://github.com/vimday/oasis-agent/actions/runs/52432593273)（`cd05d1d`，**4/4 全绿**：`Solidity hook` `1m53s`、`Profit-engine deployment confinement` `1m36s`、`Rust fastpath kernel` `57s`、`Python safety and accounting` `13m24s`）
- 权限与资金边界：**`execution_eligible: false`、`release_permitted: false`、`promotion_evaluated: false`、`shadow_only: true`**。本轮未部署合约、未签名广播主网交易、未产生付费 RPC 支出（`rpc_cost_usd = 0`），原直连三池静态 **5 bps** 验收门禁严格未变且两跳/预言机/自然 Swap 通道均保持 `counts_toward_direct_5bps_gate: false`。

## 1. 工程升级清单（零冲突并行交付）

### A. Rust 纯整数 `ETH -> wstETH -> rETH` 两跳跨 Tick 报价内核（`cd05d1d`）

- 新增 [wsteth_two_hop.rs](../../crates/oasis-core/src/wsteth_two_hop.rs) 并注册于 [lib.rs](../../crates/oasis-core/src/lib.rs) 与 C-ABI [ffi.rs](../../crates/oasis-core/src/ffi.rs)（`oasis_evaluate_wsteth_two_hop_json`，`schema = oasis.rust-wsteth-two-hop-eval.v1`）：
  - 全链路采用受检 `U256`/`U512` 整数运算（零浮点、零 `panic`、`#[serde(deny_unknown_fields)]`），完整复刻 `@uniswap/v4-core` 1.0.2 `Pool.swap` + `SwapMath` + 256-tick `TickBitmap` 字边界分段 + 方向协议费（Leg 2：`UniV4 0xf24af07c` `lp_fee=100, ts=1` 与 `0x5a28ed79` `lp_fee=2500, ts=25`）以及 Ekubo Core Q128 下行跨 tick 步进（Leg 1：`0xb89fdd4f` `fee_u64=922_337_203_685_478, ts=100`）。
  - 单次 FFI 调用批量评估 `1..32` 档规模（预构建 tick 分段、最优池选择、竞品 Gas 盈亏平衡对比），严格隔离 `ETH_wei` / `wstETH_wei` / `rETH_wei` 单位与锁死 `counts_toward_direct_5bps_gate: false`。
- 在 [bridge.py](../../src/oasis_agent/fastpath/bridge.py) 接入 `FastpathBridge.evaluate_wsteth_two_hop`，严格拒绝浮点、布尔伪装整数、未知字段及篡改权限标志。
- 新增 [test_rust_wsteth_two_hop_parity.py](../../tests/unit/test_rust_wsteth_two_hop_parity.py)：覆盖真实主网块 `26,725,708` 全 19 档 `STANDARD_SIZES_WEI`（含 `1.0 rETH` 时 `0xf24af07c` `multi_tick_boundary` 自动切至 `0x5a28ed79`）、Wave 23 主网 slot0 快照、1–4 跳跨 tick、tick-512 256-tick 字边界、`0x5a28ed79` 零流动性空洞 `[625, 650)`、高流动性 `L > Q96`、负价差向下取整 bps 及恶意输入 fail-closed 回归，全部与 Python [reth_wsteth_quoter.py](../../src/oasis_agent/fastpath/reth_wsteth_quoter.py) **0 wei 精确一致**。
- **发布版延迟实测（19 档全三池跨 tick 阶梯，单次 FFI）**：
  - Mac 本机：`p50 = 1.488 ms`，`p95 = 1.751 ms`（`< 2.0 ms`）。
  - Aleph Intel i7-13700：`p50 = 1.144 ms`，`p95 = 1.226 ms`（`5 passed in 0.36s`，零 RPC）。

### B. 第 7 种 PBS Bundle 执行器模式与五场景 Osaka Anvil 对抗演练（`1eb6209`）

- 在 [pbs_bundle.py](../../src/oasis_agent/fastpath/pbs_bundle.py) 新增 `atomic_wsteth_two_hop` 模式、`WstethTwoHopBurnIntent`、与 `OasisAtomicRethBurnExecutor.sol` 字节对齐的纯整数编码器 `encode_wsteth_two_hop_burn_calldata`，以及 fail-closed 影子信封构筑器 `build_wsteth_two_hop_bundle_envelope`（强制 `eth_callBundle` / `mev_simBundle` 原始签名交易脱敏、`wstETH` 0-wei 守恒与全三资产残差核验）。
- 在 [run_pbs_bundle_fork_drill.py](../../scripts/run_pbs_bundle_fork_drill.py) 接入 `--executor atomic_wsteth_two_hop`，在恢复的 `evm_snapshot` 上执行 1 组准入主网分叉场景 + 4 组负对照（10x 费率爆炸拦截、不可能 `minNetEthAfterBribe` 零回滚贿赂、超限 `bribeWei > maxBribeWei` 预模拟拦截 + 链上 `BribeExceedsCap` 选择器验证、紧缩 `maxEthOwed = 1` 触发链上 `TwoHopEthOwedExceedsMax` 回滚且零状态变更）。
- [test_pbs_bundle.py](../../tests/unit/test_pbs_bundle.py) 扩展至 36 项测试（含离线 Osaka Anvil 端到端测试），原有 6 种执行器模式 100% 向后兼容。

### C. `UniV4` 自然买单 Opt-In 捕获/回放与机会雷达接入（`991b747`）

- [run_reth_wsteth_forward_shadow.py](../../scripts/run_reth_wsteth_forward_shadow.py) 新增 opt-in `--capture-natural-v4-swaps`：每块紧随 `TokensBurned` 之后发起 1 次预算预留的 `blockHash` 绑定 `eth_getLogs`（`UNIV4_POOL_MANAGER` 过滤 `0xf24af07c` / `0x5a28ed79` `Swap` 事件），保持 Wave 26/27 首条日志时间上界不变。
- [replay_reth_wsteth_forward.py](../../scripts/replay_reth_wsteth_forward.py) 新增独立 `natural_v4_swap_validation` 统计分池自然 `wstETH -> rETH` 买单 Leg-2 误差（使用精确 `Fraction` bps，绝不混入 `two_hop_validation` 或直连 5 bps 门禁）。
- [run_opportunity_radar.py](../../scripts/run_opportunity_radar.py) 新增 `--reth-minipool-oracle-json` 与 `--reth-wsteth-forward-json`（强制自哈希 `report_sha256`、schema、非授权与隔离标记核验），完整兼容 `/api/v1/radar/*` 控制台接口；新增回归于 [test_reth_wsteth_forward.py](../../tests/unit/test_reth_wsteth_forward.py) 与 [test_opportunity_radar.py](../../tests/unit/test_opportunity_radar.py)。

## 2. Aleph 真实主网与本地实测结果（全部 `rpc_cost_usd = 0`）

### A. 7 天只读主网战役刷新（`PID 17609`，零中断运行 `5-09:25:11`）

- 截至 Run `0070-26732067-26732662`：连续零缺口观察 **`42,351` 块（`26,690,312..26,732,662`、`510,444 s` / `5.91 天`）**，累计 `3,090` 笔销毁、`834` 份唯一收据（`1,410 / 3,500` 请求）。
- 覆盖全部 3 座直连池共 **`90` 笔直接成交**（Ekubo `78`、`c1acf514` `7`、`e8cd99d0` `5`）与 **`66` 笔已核验 `wsteth_two_hop` 销毁**（中位毛价差 **`76 bps`**，`p75 = 125 bps`，最高 `207 bps`；对手中位 Gas **`419,655`**，`gas_share = 99.98%`）。
- 报告自哈希：`dashboard.json = 9ccd1eb54e311614308024ce2900b1da497b14bcc17a17f219ae86f1c6c52e56`，`wsteth_attribution = d8aca191…`。

### B. Aleph Docker Osaka Anvil 真实主网块 `26,732,973` PBS 五场景对抗演练

- 产物：`reports/research/pbs-wsteth-two-hop-osaka-drill-wave28-20261229.json`（`report_sha256 = c5eabab27b1360e3b3c2620d74545bd5b0867f3e53369a18c84f62bb749c5d80`，`fork_block_hash = 0x13a6b36b…3dcf`，`real_state_only: false`：使用 `0.2 ETH` 合成回滚流动性模拟同块后置跟单，零库存起手）。
- **`all_scenarios_passed: true`、`all_invariants_passed: true`**（5/5 场景全部通关）：

| 场景 | 结果 | 关键实测指标 |
| --- | --- | --- |
| `admitted_pbs_bundle` | 通过（`status=1`） | **`272,340 gas`**（较 70 轮主网中位 `419,655` 降 **`-35.1%`**）；`ekubo_eth_owed = 115,460,160,692,237,155 wei`，`wstETH` 三方守恒 **`92,219,124,396,455,274 wei`（0 wei 误差）**，`eth_redeemed = 117,869,506,063,608,162 wei`，毛利 `2,409,345,371,371,007 wei`（`204.4 bps`），净利 `2,309,345,371,371,007 wei`（含 `0.0001 ETH` coinbase 贿赂，Gas 仅占毛利 `0.35%`），ETH/rETH/wstETH/coinbase/operator 全项 **0 wei 残差**，`raw_signed_tx_redacted: true` |
| `negative_control_a_bid_explosion` | 通过（拦截） | 10x 费率爆炸在模拟前拒绝，分叉块高未变更 |
| `negative_control_b_zero_revert` | 通过（拒绝） | 不可能最小净利在分叉上回滚（`status=0`，`286,617 gas`），coinbase 实付 **0 wei** |
| `negative_control_c_bribe_cap` | 通过（拦截） | 超额贿赂在模拟前拦截，并额外核验链上 `BribeExceedsCap` 错误选择器 |
| `negative_control_d_max_eth_owed_revert` | 通过（拒绝） | `maxEthOwed = 1` 在分叉上精确回滚（`status=0`，`110,473 gas`），核验 `TwoHopEthOwedExceedsMax` 选择器 |

### C. Aleph 120 块主网跨 Tick + 父块 Minipool 预测实测（`26,732,784..26,732,903`）

- 连续零断点观察 **120 块**（`621 / 680` 请求，零故障，`shadow_report_sha256 = 570caf0f…`，`plan_sha256 = cc2789f4…`，`verified_sha256 = 2fb3a293…`，`oracle_sha256 = d802512b…`，`wsteth_sha256 = 0e07ce6b…`）。
- **跨 Tick 深度解锁**：Ekubo `0x964a1828` 在 119/119 及时父子对上新增 `+519` 个可报档位（`2,961 -> 3,480`，可报上限由 `1.0 rETH` 解锁至 `10.0 rETH`）。
- **关键实证发现 1（机器人安全折减行为）**：120 块内捕获 3 笔真实销毁，其中 2 笔为父块 EIP-4895 Minipool 提款触发（`matched_parent_withdrawal_deposits = 2/3`），`strictly_causal_onchain_verified = true`，报价提前量 **`>= 8,322 ms`**：
  - 块 `26,732,897`（`0x349746d2…`）：父块预言机提前预测 `3,920,522,442,001,434` rETH wei，实际销毁 `3,916,601,828,075,558` wei — 比例精确为 **`99.9000%`（-10 bps 安全折减）**，余留的 `0.1%`（`4.62e12 wei`）直接成为下一块存款池余额；
  - 块 `26,732,898`（`0xc3a095d6…`）：父块预言机提前预测 `3,916,984,408,595,449` wei，实际销毁 `3,916,983,996,922,061` wei — 仅差 `411,673,388 wei`（**`0.00105 bps` / 千万分之一**），而静态 `standard_19` / `natural_32` 最近档位误差高达 **`27.6%`（2,765 bps）**！
  - 注：两笔均非静态直连 5 bps 池直接成交，原直连 5 bps 门禁继续诚实保持 `insufficient_evidence`（退出码 `3`）。
- **关键实证发现 2（缓存刷新与池可用性）**：`0xe8cd99d0` 在 `--bitmap-refresh-blocks 20` 缓存模式下出现 `bitmap_not_revalidated: 6`（严格逐块复核需要更频密刷新或同块复核）；`0xc1acf514` 在该主网区间处于活跃 tick 流动性归零状态（`pool_unusable: 6`）。

### D. Aleph 60 块 `UniV4` 自然买单前向捕获（`26,732,977..26,733,036`）与只读机会雷达核验

- 连续零断点观察 **60 块**（`392 / 450` 请求，零故障，**`59/59` 及时发布确认**，`0` 迟报，`plan_sha256 = 5d28c765…`，`shadow_report_sha256 = 3b49ad8d…`，`verified_sha256 = c8454eba…`），捕获 `3` 笔销毁（`2` 笔 `inventory_only`、`1` 笔 `other_multi_venue`）。
- 该 60 块窗口内 `0xf24af07c` / `0x5a28ed79` 自然 Swap 为 `0` 笔（原 5 bps 与自然 Swap 门禁均诚实报告 `insufficient_evidence`）。另经 1 次免费 `eth_getLogs` 独立核对：同一过滤器在窗口前 5 块（`26,732,970..26,732,972`）精确命中 **5 笔真实 `0xf24af07c` Swap**（证明过滤器 100% 有效，自然成交呈突发簇状分布）。
- 只读机会雷达 `scripts/run_opportunity_radar.py` 在 Aleph 零 RPC 完成全部 4 份真实主网自哈希报告接入（`radar_report_sha256 = 6d1e081aa883ebee3e3b3911a542a728fa12afdedd5a3819cde4c4c95a3de2d5`，`evidence_manifest.json` 完整记录 `reth_dashboard_sha256`、`reth_direct_replay_sha256`、`reth_minipool_oracle_sha256`、`reth_wsteth_forward_sha256`，`execution_eligible: false`）。

## 3. 全量工程门禁核验

| 检查项 | 结果 |
| --- | --- |
| `CARGO_NET_OFFLINE=true make rust-check` + `cargo build --release --locked` | 通过：**88/88** Rust 测试通过，fmt / clippy `-D warnings` 零告警 |
| `make contract-security-check` (`slither --fail-pedantic`) | 通过：0 告警 |
| `make security-check` (`pip-audit` + `bandit -r src scripts --ignore-nosec` + `scripts.check_secrets`) | 通过：`224,425` 行代码 **0 安全发现**（0 `#nosec`），密钥检查通过 |
| `make live-deployment-check profit-deployment-check` | 通过 |
| `mypy --strict`（Wave 28 全部 10 个新增/修改 Python 文件） | 通过：0 错误 |
| 完整 `make check`（Foundry + Ruff + Mypy + Pytest + 前端 12 模块） | 通过：Foundry **227/227**、Pytest **9,153 passed + 138 subtests**（保留 10 条既有 `os.fork` 弃用告警）、前端 12 模块通过 |
| `git diff --check f891657..HEAD` | 清洁（无空白/冲突标记） |
| GitHub Actions CI `52432593273` (`cd05d1d`) | **4/4 全绿** |

## 4. 未解决阻碍与下一安全动作

1. **原直连三池 5 bps 验收门禁仍未通过（证据不足）**：主网高价差时段大量套利走库存或两跳通道，且 `0xc1acf514` 活跃流动性间歇归零；`0xe8cd99d0` 在缓存模式下触发 `bitmap_not_revalidated`。保持原 5 bps 门槛绝不放松。
2. **下一安全只读动作**：
   - 为父块预言机增加可选的 `-10 bps` (`999/1000`) 竞品折减候选档（并验证对 Wave 24 51 笔与 Wave 28 2 笔的提升），同时对 `0xe8cd99d0` 引入父块存在验证 Minipool 时的自动同块 bitmap 复核；
   - 在 Aleph 执行更长窗口（如 240–360 块 / 48–72 分钟）的 `--capture-natural-v4-swaps` 只读采集以稳定跨越 `0xf24af07c` 自然买单突发簇，实测真实主网 Leg-2 事前报价误差 bps；
   - 待 7 天只读战役（`PID 17609`，当前 `5.91/7.00` 天）跑满 84 轮后生成最终 7 天全景归因与竞争经济学终报。
