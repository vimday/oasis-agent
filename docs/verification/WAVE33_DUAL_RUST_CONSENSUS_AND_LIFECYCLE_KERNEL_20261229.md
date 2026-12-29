# Wave 33 · 双 Rust 实盘联合差分、PBS 双引擎共识闸门与 0.36 ms 生命周期衰减核

- 日期：2026-12-29
- 分支：`wave33/dual-rust-joint-shadow-and-lifecycle-kernel`（基于 Wave 32 绿线 `6a4de6b`，Wave 32 文档 CI [`52477008214`](https://github.com/vimday/oasis-agent/actions/runs/52477008214) 已 4/4 全绿；未改动 `main` 与主工作区并行未提交变更）
- 核心代码提交：
  - `85c2ab4` — `feat(fastpath): wire dual-engine Rust arbiter consensus gate before PBS lock`
  - `9180463` — `feat(fastpath): wire opt-in --rust-arbiter-mode shadow into joint arbiter & replay`
  - `3d77309` — `feat(fastpath): add compiled pure checked-integer Rust opportunity lifecycle kernel and FFI parity suite`
- GitHub Actions CI：[`52503577125`](https://github.com/vimday/oasis-agent/actions/runs/52503577125)（`3d77309`，**4/4 全绿**：`Rust fastpath kernel` `51s`、`Solidity hook` `2m19s`、`Profit-engine deployment confinement` `2m24s`、`Python safety and accounting` `13m51s`）
- 权限与资金边界：**`execution_eligible: false`、`release_permitted: false`、`promotion_evaluated: false`、`counts_toward_direct_5bps_gate: false`**。本轮未部署合约、未签名广播主网交易、未产生付费 RPC 支出（`rpc_cost_usd = 0`），原直连三池静态 **5 bps** 验收门禁严格未变。

## 1. 工程升级清单（三路零冲突并行交付）

### A. Rust 纯受检整数机会生命周期与衰减校准内核（`3d77309`）

- 新增 [opportunity_lifecycle.rs](../../crates/oasis-core/src/opportunity_lifecycle.rs)（`oasis.opportunity-lifecycle-model.v1`），注册于 [lib.rs](../../crates/oasis-core/src/lib.rs) 与 panic-safe C-ABI [ffi.rs](../../crates/oasis-core/src/ffi.rs)（`oasis_calibrate_opportunity_lifecycle_json`），并在 [bridge.py](../../src/oasis_agent/fastpath/bridge.py) 接入 `FastpathBridge.calibrate_opportunity_lifecycle`：
  - 全链路采用受检 `U256`/`U512`/`SignedU512` 与 Stein-GCD 约分 `ExactU64Ratio`（零浮点、零 `panic`、`#[serde(deny_unknown_fields)]`），实现严格 O(n) 双指针连续区块 `(H, H+k)` 配对（永不跨缺口插值）、精确向下取整中位数与 nearest-rank p95、四档调度分类器（`fast_only`/`bounded_combo`/`deep_combo`/`insufficient_evidence`）及全部 7 种原因串，单遍生成与 Python [opportunity_lifecycle.py](../../src/oasis_agent/fastpath/opportunity_lifecycle.py) `verify_lifecycle_model_seal` 逐位一致的规范 JSON 与 `model_sha256` 封签。
  - Rust 单测突破百项大关（**108/108 通过**，含 12 项新增 `opportunity_lifecycle` 与 C-ABI 闭环测试）。
- **发布版单次 FFI 延迟实测（4 池 × 345 块 = 1,380 观测）**：
  - Mac 本机：`py_enc 0.6307 ms` / `ffi 0.1753 ms` / `py_dec 0.0516 ms`，**`total_p50 = 0.8532 ms`、`total_p95 = 1.0290 ms`**，较 Python `7.9528 ms` 提速 **`9.32×`**。
  - **Aleph Intel i7-13700**：`py_enc 0.3666 ms` / **`ffi 0.1412 ms`** / `py_dec 0.0447 ms`，**`total_p50 = 0.5369 ms`、`total_p95 = 0.6056 ms`**，较 Python `5.6135 ms` 提速 **`10.46×`**。
  - **真实 345 块主网归档（735 条真实池-块观测，4 池）逐位一致验证**：Rust `calibrate_opportunity_lifecycle` 输出与 Wave 32 Python 报告 `opportunity-lifecycle-wave32-345blk-20261229.json` 实现 **`exact_dict_equality = true`** 与 **`exact_bit_for_bit_sha256_match = true`**（`model_sha256 = 17d8c68d8c569c8bef4b516dc082f757368d8fc6d5042525d8ea455421541da3`），Aleph i7-13700 实测 **`p50 = 359 us`（`0.359 ms`）、`p95 = 426 us`（`0.426 ms`）**。

### B. 联合主网观测与零 RPC 回放接入双 Rust 实时差分（`9180463`）

- [run_reth_joint_arbiter_shadow.py](../../scripts/run_reth_joint_arbiter_shadow.py) 与 [replay_reth_joint_arbiter.py](../../scripts/replay_reth_joint_arbiter.py)：新增 opt-in `--rust-arbiter-mode {off,shadow}`（默认 `off` 与 Wave 30/32 100% 逐字节兼容；启用 `shadow` 时写入 `plan.json` 并在同时启用 `--rust-two-hop-mode shadow` 时复用同一 `FastpathBridge` 实例），逐块同步比对主仲裁、全部压力 base-fee 档与两两 `family_crossovers` 的 0 wei 数值与 **`decision_sha256`** 封签；离线回放器独立校验 `rust_arbiter_shadow` 并对诚实差异返回退出码 `3`、对篡改返回退出码 `2`（[test_reth_joint_arbiter_shadow.py](../../tests/unit/test_reth_joint_arbiter_shadow.py) 30/30 全通过）。

### C. 动态仲裁 -> PBS 锁前双引擎（Python + Rust）共识闸门（`85c2ab4`）

- [reth_arbiter_pbs.py](../../src/oasis_agent/fastpath/reth_arbiter_pbs.py) 与 [run_reth_dynamic_pbs_drill.py](../../scripts/run_reth_dynamic_pbs_drill.py)：新增 `DualEngineArbitrationMismatchError`、`verify_decision_with_rust_arbiter` 与 `select_and_lock_pbs_route(..., rust_consensus_check=...)`，在构建 PBS 信封与锁定 `AntiSelfBidLedger` **之前**强制核验 Python 与编译态 Rust `reth_arbiter.rs` 在路线选择、EV、最大出价容量与 `decision_sha256` 上逐位一致（任一 1 bit / 1 wei 分歧即 fail-closed 拒绝且零修改账本），并将 `rust_consensus` 封入 `selection_sha256` 防伪校验；演练脚本新增 opt-in `--rust-arbiter-verify`（[test_reth_arbiter_pbs.py](../../tests/unit/test_reth_arbiter_pbs.py) 10/10 全通过）。

## 2. Aleph 真实主网、Osaka Anvil 与 7 天战役实测结果（全部 `rpc_cost_usd = 0`）

### A. 25 块实时主网双 Rust 联合影子采集与零 RPC 回放（`26,735,477..26,735,501`）

- **首次尝试诚实留存（`reth-dual-rust-joint-wave33-25blk-20261229`）**：于第 6 块后因公共 RPC `PublicNode` 触发传输层 `ReadError`（`stage = poll_head`）按规则零重试 fail-closed 停机（`blocks_observed = 6`、`requests_used = 43`、`report_sha256 = f65cb9a9…`，6/6 块双 Rust 0 误差），离线回放器按规范拒绝认证带故障会话（`exit 2: refused: shadow session did not complete cleanly without fault`）。原记录完整保留。
- **清洁满额实测（`reth-dual-rust-joint-wave33-25blk-clean-20261229`）**：
  - 采集参数：`--confirmations 1 --rust-two-hop-mode shadow --rust-arbiter-mode shadow --inventory-reth-wei 200000000000000000 --haircut-bps 10 --lifecycle-model-json opportunity-lifecycle-wave32-345blk-20261229.json --capture-burn-receipts`。
  - 采集与回放封签：`plan_sha256 = 7fdac05e…`、`shadow_report_sha256 = 52289061…`、`verified_replay_sha256 = 5a89a595…`，`blocks_verified = 25/25`、`overlap_blocks_count = 25/25`、`requests_used = 157`（USD 0）、`fault = null`、`zero_wei_replay_verified = true`。
  - **双 Rust 实时主网零差验证**：
    - `wsteth_two_hop.rs`：`25/25` 块、**`475/475` 档 `0 wei` 精确一致**（`max_abs_diff_wei = 0`、`total_mismatches = 0`，中位 Python `6,370 us` -> Rust `1,691 us`）；
    - `reth_arbiter.rs`：`25/25` 主决策 + **`100/100` 压力区制** + **`75/75` 临界点** 全部 **0 误差且 `decision_sha256` 逐位一致**（`all_exact_sha256_matched = true`，中位 Python `380 us` -> Rust **`213 us`**，总耗时 `9,903 us -> 5,375 us`）。
  - **主网经济与收据观测**：`minipool_parent_blocks_observed = 2`（校验 3 座 Minipool / 52 笔 EIP-4895 提款），原字节捕获 2 笔真实销毁收据（`1` `direct_eth_reth` `0x04c503dc…` + `1` `other_multi_venue`，`unverified_conservation = 0`）；`direct_single vs light_inventory` 中位精确临界点 **`1.54335235 Gwei`**（压力扫频在 `2.0 Gwei` 时 `25/25` 块全部切换至 `light_inventory`）；`self_bid_collisions_admitted = 0`。

### B. Aleph Docker Osaka Anvil 双引擎共识三区制 PBS 分叉演练（主网块 `26,735,502`）

- 产物：`reth-dynamic-pbs-dual-consensus-wave33-20261229.json`（`report_sha256 = 1458f48b6fb56e19128dc746f91f265d380fe2c718ad51e1fd48e8b5a70cfd9a`，主网分叉块 `26,735,502` / 状态块 `26,735,506` / 目标块 `26,735,507`，硬分叉 `osaka`，`--rust-arbiter-verify`）。
- **核心结果**：`all_scenarios_passed = true`、`all_invariants_passed = true`、**`rust_dual_engine_consensus_passed = true`（`3/3` 场景 `all_sha256_matched = true`，Rust 共识中位耗时 `156 us`）**、`dynamic_regime_switching_verified = true`、`self_bid_collisions_admitted = 0`、`self_bid_collisions_prevented = 4`。
- **三区制逐项实测**（`0.1 rETH` 探针，实时链上报价 Ekubo `0x964a1828` 毛差 `+0.00243282 ETH` 优于两跳 `+0.00241129 ETH`，`direct_single vs light_inventory` 临界点 `1.543362584 Gwei`）：
  1. `regime_low_base_fee`（`0.01 Gwei`）：双引擎共识选定 `direct_single`（`atomic_ekubo`，`decision_sha256 = 9e9a6700…`，`rust_arbiter_us = 247`），Osaka Anvil 真实链上执行 **`195,113 gas`**、全资产/coinbase/日志残差均 **`0 wei`**，阻断竞争 `atomic_wsteth_two_hop`（`submission_in_flight_locked`）；
  2. `regime_normal_base_fee`（`0.10 Gwei`）：双引擎共识选定 `direct_single`（`atomic_ekubo`，`decision_sha256 = 25fabb6a…`，`rust_arbiter_us = 156`），Osaka Anvil 真实链上执行 **`195,113 gas`**、残差 **`0 wei`**，阻断竞争 `atomic_wsteth_two_hop`；
  3. `regime_high_base_fee_inventory`（`2.00 Gwei`）：双引擎共识切换至 `light_inventory`（`inventory`，`decision_sha256 = a05e9170…`，`rust_arbiter_us = 151`），验证库存 PBS 信封并同时阻断两路竞争原子单（`2` 拦截）。

### C. 7 天只读战役巡检与 74 轮全量原始收据路径归因（零新增 RPC）

- `PID 17609` 连续稳定运行 `5-17:41:58`，已完成 **74 / 84 轮**（最新 `0074-26734448-26735047`）：**`44,736` 个零缺口连续主网块（`26,690,312..26,735,047`、`6.23 / 7.00 天`）**、`3,166` 笔销毁事件、`888` 笔唯一收据、`1,496 / 3,500` 请求（面板 `dashboard_sha256 = 236fc1d0…`）。
- 零 RPC 扫描全部 **74/74 轮原始 `rpc/` 日志**（`reth-burn-campaign-wsteth-attribution-wave33-74runs-20261229.json`），888 笔唯一销毁收据（合计销毁 `1,463.68 rETH`）精确路径构成如下：

| 路径分类 | 唯一收据数 | 笔数占比 | 销毁总量（rETH） | 细粒度池分布与战略含义 |
| --- | ---: | ---: | ---: | --- |
| `inventory_only`（轻库存直烧） | **582** | **65.54%** | **775.24** | 笔数与体量双主导，印证高 gas 与大额场景下轻库存的物理 gas 优势 |
| `direct_eth_reth`（直连单池） | **109** | **12.27%** | **4.40** | `97` Ekubo `0x964a1828` + `12` UniV4，集中在小额低 gas 场景 |
| `other_multi_venue`（跨场所/聚合） | **95** | **10.70%** | **425.70** | 大额跨路由/多场所复合销毁 |
| `wsteth_two_hop`（`wstETH` 两跳） | **66** | **7.43%** | **29.93** | **`65` 经 `0xb89fdd4f -> 0xf24af07c`（`98.5%`）** + `1` 经 `0x5a28ed79`，销毁量达直连单池 **`6.8×`**，验证两跳是深流动性原子主路径 |
| `unverified_conservation` | **36** | **4.05%** | 228.41 | 诚实保留，未强行归类 |

## 3. 本地全量与安全验收结果（`3d77309`）

| 验收项目 | 结果 |
| --- | --- |
| `CARGO_NET_OFFLINE=true make rust-check` | **通过**（`cargo fmt`、`clippy -D warnings` 0 告警、**108/108** 单元测试通过，Mac + Aleph Linux x86_64 双平台通过） |
| `make check`（Solidity + Ruff + Mypy + Pytest + 前端） | **通过**（Foundry **227** 合约测试、Python **9,405** 测试 + **138** 子测试、前端 **12** 模块全通过，仅保留 10 条既有 `os.fork()` 弃用提示） |
| Wave 33 10 文件 `mypy --strict --explicit-package-bases` | **0 错误** |
| `make contract-security-check`（Slither `--fail-pedantic`） | **0 告警**（115 合约 / 94 检测器） |
| `make security-check`（`pip-audit` + `bandit --ignore-nosec` + `check_secrets`） | **0 漏洞 / 0 问题**（242,880 LOC）/ 密钥门禁通过 |
| `make live-deployment-check profit-deployment-check` | **通过**（`execution_eligible: false`） |
| GitHub Actions CI (`52503577125`) | **4/4 全绿** |

## 4. Wave 27–33 合并审阅总览（PR-Readiness Summary）

自 Wave 26 绿线（`a973bfc`）起，连续 **7 个 Wave（Wave 27–33）** 在隔离分支上按零冲突微迭代交付、全部首次推送即获 **GitHub CI 4/4 全绿**，并均附有 Aleph 真实主网 / Osaka Anvil 零付费实证：

| Wave | 核心分支与基线提交 | CI 状态 | 核心工程交付 | Aleph 实证里程碑（USD 0） |
| --- | --- | --- | --- | --- |
| **Wave 27** | `wave27/reth-minipool-oracle-and-wsteth-forward` (`f891657`) | [`52206376273`](https://github.com/vimday/oasis-agent/actions/runs/52206376273) 4/4 | 父块 EIP-4895 Minipool 数量预言机 + `wstETH` 两跳独立前向与三腿回放 | 父块 0-wei 命中 `0/51 -> 37/51`（`72.5%`）；80 块因果及时率 `78/78` |
| **Wave 28** | `wave28/rust-wsteth-pbs-drill-and-natural-forward` (`5292e3a`) | [`52432593273`](https://github.com/vimday/oasis-agent/actions/runs/52432593273) 4/4 | Rust `wsteth_two_hop.rs` + PBS 第 7 模式 `atomic_wsteth_two_hop` + 自然 Swap 雷达接入 | Osaka Anvil `26,732,973` 5/5 对抗通过（`272,340 gas`）；发现实盘 `-10 bps` 安全折减 |
| **Wave 29** | `wave29/oracle-haircut-rust-shadow-and-arbiter` (`6615dd7`) | [`52438843533`](https://github.com/vimday/oasis-agent/actions/runs/52438843533) 4/4 | `-10 bps` 折减档 + bitmap 重验 + 实时 Rust 影子 + 跨路径 `reth_burn_arbiter.py` 与 `AntiSelfBidLedger` | 样本外新块 `0.222 bps` 命中（合并 3/3 `within_1_bps`）；40 块 `760/760` Rust 0-wei |
| **Wave 30** | `wave30/joint-arbiter-confirmations-and-live-proof` (`dd1aee3`) | [`52452965507`](https://github.com/vimday/oasis-agent/actions/runs/52452965507) 4/4 | Rust `wsteth_two_hop.rs` Turbo（Knuth `U512` + 紧凑线协议）+ 同块联合观测器 + `--confirmations 1` | 19 档压至 **`0.203 ms`（FFI `51 us`）**；45 块首次测得三路线精确临界点三角、`90` 自竞价拦截 |
| **Wave 31** | `wave31/dynamic-pbs-arbiter-and-long-window` (`d853ec1`) | [`52466015632`](https://github.com/vimday/oasis-agent/actions/runs/52466015632) 4/4 | 动态仲裁 -> PBS 影子路由 + 机会生命周期衰减模型 + 雷达控制台 Wave 27–30 API/UI | Osaka Anvil `26,734,269` 三区制实链切换（`272,428` -> `195,113 gas` -> `inventory`） |
| **Wave 32** | `wave32/lifecycle-radar-rust-arbiter-and-clean-180blk` (`6a4de6b`) | [`52474814922`](https://github.com/vimday/oasis-agent/actions/runs/52474814922) 4/4 | Rust `reth_arbiter.rs`（`0.1318 ms` / FFI `48.9 us`）+ 6 产物雷达闭环 + 联合生命周期/收据采集 | 180 块零故障 `3,420/3,420` Rust 0-wei（`353 us`）；345 块 `wstETH` 波动 `13.2×` Ekubo |
| **Wave 33** | `wave33/dual-rust-joint-shadow-and-lifecycle-kernel` (`3d77309`) | [`52503577125`](https://github.com/vimday/oasis-agent/actions/runs/52503577125) 4/4 | Rust `opportunity_lifecycle.rs`（108 测、`0.359 ms` 真实 345 块零差）+ 双 Rust 联合影子 + PBS 锁前双引擎共识闸门 | 25 块双 Rust 0 误差；Osaka Anvil `26,735,502` 3/3 共识（`156 us`）；74 轮 888 收据全量归因 |

### 合并前注意事项与下一安全步骤

1. **未触碰主干与并发变更**：`wave33/dual-rust-joint-shadow-and-lifecycle-kernel` 完整包含 Wave 27–33 全部 21 个评审提交，可直接面向 `main` 发起 PR（等待主工作区未提交并发改动收口或独立审阅后合入）；未修改远端 `main`。
2. **保持非实盘边界**：7 天战役 `PID 17609` 尚余最后 10 轮（约 18 小时即满 84/84 轮 7.00 天整窗）；原直连三池静态 **5 bps** 验收继续诚实维持证据不足，所有 `rETH` / PBS / 雷达路径保持 `execution_eligible: false`、`release_permitted: false`。
3. **下一步建议**：待 84/84 轮满 7 天封窗后，生成终版 7 天全景研究结项报告 + 将 `FastpathBridge.calibrate_opportunity_lifecycle` 接入 `scripts/analyze_opportunity_lifecycle.py`（opt-in `--rust-lifecycle-mode shadow`），并在获明确授权后执行 `wave33` -> `main` 审阅合入。
