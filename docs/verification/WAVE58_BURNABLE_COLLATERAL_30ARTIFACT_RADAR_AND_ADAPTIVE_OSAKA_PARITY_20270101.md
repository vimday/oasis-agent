# Wave 58 验证记录：PR #25 主干合入、Saturn-1 真实可烧抵押品与队列锁幻影陷阱实证（`+0.5767 ETH` 假信号拦截）、自适应 `100 B / 264 B` Osaka EVM 对拍与 30 产物 / 39 键雷达

- 日期：2027-01-01
- 前序主干合入：[PR #25](https://github.com/vimday/oasis-agent/pull/25) 已正式合入 `origin/main`（`6d538a3`，PR 检查 4/4 全绿）
- 工作分支：`wave58/radar-30th-deposit-regime-burnable-collateral-and-adaptive-osaka-drill`
- 代码提交栈：`9e0c8e0`（Track 3 自适应单笔/2-tx Osaka 对拍范围）→ `360b4ef`（Track 1 Saturn-1 立即可烧抵押品与队列锁分析器）→ `e7d4786`（Track 2 第 30 类存款池前沿雷达 / 39 清单键）
- GitHub Actions CI（代码 `e7d4786`）：Run [`53154277048`](https://github.com/vimday/oasis-agent/actions/runs/53154277048) **首次推送 4/4 全绿**（连续 **32 个 Wave 27–58** 全绿！）
  - `Rust fastpath kernel`（`1m5s`）、`Profit-engine deployment confinement`（`1m54s`）、`Solidity hook`（`2m26s`）、`Python safety and accounting`（`22m38s`）
- 权限与资金边界：全程 **只读 / 影子 / 离线 / 本地回环 Docker Osaka Anvil**，零合约字节码改动，零私钥，零主网签名与广播，零付费 RPC（全部 `USD 0` PublicNode），所有工件与 API 永久锁定 `execution_eligible: false`、`release_permitted: false`、`promotion_evaluated: false`、`counts_toward_direct_5bps_gate: false`，直连三池静态 **5 bps** 验收门禁严格未变。

---

## 1. 工程交付摘要（零冲突三线并行）

1. **Saturn-1 真实可烧抵押品与队列锁幻影陷阱分析器（`360b4ef`）**
   - 新增纯整数、零浮点、零 `assert`、单 FFI Rust 驱动模块 [reth_burnable_collateral_regime.py](../../src/oasis_agent/fastpath/reth_burnable_collateral_regime.py)、CLI [run_reth_burnable_collateral_regime.py](../../scripts/run_reth_burnable_collateral_regime.py) 与单测 [test_reth_burnable_collateral_regime.py](../../tests/unit/test_reth_burnable_collateral_regime.py)（schema `oasis.reth-burnable-collateral-regime.v1`，59 测含 48 例篡改矩阵）：
     - 在同块 `10` 次免费 RPC（`USD 0`，`8` 次池快照 + `1` 次 `RocketStorage.getAddress(keccak256("contract.addressrocketDepositPool"))` + `1` 次同块抵押品 `Multicall3`）中动态解析当前活跃 `rocketDepositPool` 地址，严格校验 0 wei 协议守恒等式 `reth_total_collateral_wei == reth_contract_eth_balance_wei + deposit_pool_excess_balance_wei` 与 `deposit_pool_excess_balance_wei <= deposit_pool_balance_wei`；
     - 同步比对旧版预 Saturn-1 `RocketDepositPool`（`0xdd3f50f8a6cafbe9b31a427582963f465e745af8`）的过期 `getExcessBalance()`，自动识别 `phantom_liquidity_trap_detected`、`legacy_stale_address_phantom_detected` 与精确虚增收益 `phantom_profit_overstatement_wei`，并对直连 `RocketTokenRETH` 的 Megapool 流入前沿（`1,5,7,10,16,24,48,72 ETH`）执行 `3,305 gas/tick` 校准扫描。
2. **第 30 类密封雷达工件与 39 清单键（`e7d4786`）**
   - 升级 [run_opportunity_radar.py](../../scripts/run_opportunity_radar.py)、[routers_radar.py](../../src/oasis_agent/server/routers_radar.py)、[radar.js](../../src/oasis_agent/server/static/radar.js) 及三套雷达测试（[test_opportunity_radar.py](../../tests/unit/test_opportunity_radar.py)、[test_server_radar_api.py](../../tests/unit/test_server_radar_api.py)、[test_console_radar.py](../../tests/unit/test_console_radar.py)，雷达套件 1,459 测全过，12 模块 0 `innerHTML`）：
     - 新增 `--reth-live-deposit-regime-json`（第 **30** 类：`oasis.reth-live-deposit-regime.v1` → `reth_live_deposit_regime` + `reth_live_deposit_regime_sha256`），清单扩至 **39** 项，FastAPI 每次读取跨全部 **6/6** 路由执行 55 键纯整数与语义重验，原始与重签语义双组篡改均触发 **6/6** fail-closed HTTP `503` 与陈旧 DOM 清除。
3. **自适应单笔（`100 B / 164 B`）vs `2-tx`（`264 B`）Osaka EVM 胜出路由对拍范围（`9e0c8e0`）**
   - 升级 [reth_dual_deep_shadow_monitor.py](../../src/oasis_agent/fastpath/reth_dual_deep_shadow_monitor.py)、[run_reth_dual_deep_2tx_shadow_monitor.py](../../scripts/run_reth_dual_deep_2tx_shadow_monitor.py) 与单测（[test_reth_dual_deep_shadow_monitor.py](../../tests/unit/test_reth_dual_deep_shadow_monitor.py)、[test_run_reth_dual_deep_2tx_shadow_monitor.py](../../tests/unit/test_run_reth_dual_deep_2tx_shadow_monitor.py)，66 测含 35 例篡改矩阵）：
     - 新增向后兼容参数 `--parity-scope {dual_2tx,selected_route}`（默认 `dual_2tx` 逐比特保持 Wave 54–57 密封格式与哈希不变）；在 `selected_route` 模式下，同时输出 `dual_2tx` 与实际胜出路由的 `selected_route_*` 指标，按相同确定性平局规则计算实链三策略最优胜者 `evm_selected_plan`，并以 `selected_route_within_drift_threshold AND winner_agreement` 作为 fail-closed 对拍门禁。

---

## 2. Aleph 五项 2027-01-01 真实以太坊主网零成本实证（全部 `USD 0`）

### A. Proof 1：主网块 `26,758,123` Saturn-1 真实可烧抵押品与队列锁幻影陷阱实证（`ab9f02d0…`，`10` 次免费 RPC，`USD 0`）

- 实时采集 2027-01-01 主网块 **`26,758,123`**（`0xa7027c8735…`，`effective_base_fee = 68,979,057 wei` = `0.0690 Gwei`，`rETH = 1.178985`，`3,305 gas/tick`，`--verify-python-parity` 全 `80` 单元 **0 wei Rust == Python 对齐**），报告自哈希 `report_sha256 = ab9f02d0484217c4f599958898ff870aa67e3d8bfef1d4fd1920d60ac94dbc17`：
  - **关键协议实链发现**：`RocketStorage`（`0x1d8f8f00cfa6758d7be78336684788fb0ee0fa46`）已将 `rocketDepositPool` 从旧地址 `0xdd3f50f8a6cafbe9b31a427582963f465e745af8` 升级为 Saturn-1 地址 **`0xce15294273cfb9d9b628f4d61636623decdf4fdc`**（`deposit_pool_upgraded_from_legacy = true`）；
  - 当前 `resolved_dp.getBalance()` = **`24.336320 ETH`**，但 Saturn-1 节点队列需求 `getNodeBalance()` = **`2,808.000000 ETH`**，真实可提取超额 `getExcessBalance()` = **`0 wei`**（全部 `24.336320 ETH` 处于队列锁定 `queue_locked_deposit_pool_wei = 24.336320 ETH`）；
  - `RocketTokenRETH.getTotalCollateral()` = **`730,182,629,195 wei`（`0.000000730 ETH`）** == `eth_balance(rETH) (730,182,629,195) + dp.getExcessBalance() (0)`（**0 wei 守恒通过**，`immediate_actionability = unprofitable_at_live_base_fee`）；
  - **幻影陷阱实测拦截**：旧地址 `0xdd3f50f8…` 的 `getExcessBalance()` 仍错误返回 `24.336320 ETH`（`legacy_stale_address_phantom_detected = true`）；若按名义 `24.336320 ETH` 余额触发交易会虚报 **`phantom_profit_overstatement_wei = +0.576704 ETH`**（`phantom_liquidity_trap_detected = true`）并在链上直接回滚，实证了为何绕过存款队列、直接向 `RocketTokenRETH` 打款的 Saturn-1 Megapool 解锁才是真实立即可烧套利来源；
  - 同块 Megapool 直连流入前沿：`1 ETH` / `5 ETH` 下单笔 `ekubo_direct_only` 胜出（`+0.027734 ETH` / `+0.134678 ETH`），`7 ETH`（匹配鲸鱼 Megapool `0x39c3911c…` `6.95 ETH` 解锁）在 `0.0690 Gwei` 极低费率下紧贴单笔/双池临界线（`crossover = 0.0767 Gwei`），`24 / 48 / 72 ETH` 下 `dual_deep_sequential_2tx` 分别录得 `+0.569903 / +1.029233 / +1.442242 ETH`（相对单池净增 `+0.000170 / +0.072938 / +0.244760 ETH`）。

### B. Proof 2B：`5 ETH` 单笔 `100 B` Ekubo 直烧自适应 Osaka EVM 实链对拍通过（`6d29dafe…`，`17` 次免费 RPC，`USD 0`）

- 实时采集块 `26,758,134 .. 26,758,142`（`--surge-eth 5 --parity-scope selected_route --live-osaka-verify-latest --ekubo-per-crossed-tick-gas 3305 --wsteth-per-crossed-tick-gas 3305`），报告自哈希 `report_sha256 = 6d29dafe029ae5763093bd934d00a03a42750ca9f54bc52b4d14f76908abd831`：
  - **`2/2`（`100%`）选中 `ekubo_direct_only`（`100 B` 单笔 Calldata）**，纯热路径 **`p50 = 6.121 ms`**（Rust `3.123 ms` / Calldata `0.084 ms`）；
  - 头部块 **`26,758,142`**（`0xab2809bf61…`，`0.0940 Gwei`，自动演练 `f146c2b6…`）：
    - **`winner_agreement = true`**（`ekubo_direct_only == ekubo_direct_only`）；
    - 离线 Rust `0.1359999081 ETH`（`232,560` gas）vs 实时未改字节码 Docker Osaka EVM `executeAtomicBurnEkuboPacked` `0.1360020182 ETH`（`210,298` gas，`gas_diff = +22,262` 保守上界）→ 绝对净利误差 **`0.000002110 ETH`（`0.0155 bps` / `<= 1 bps`）**，通过 **`verified_within_threshold`**（而旧 `dual_2tx` 口径因 `5 ETH` 并非双池策略会误报 `41 bps`）。

### C. Proof 3：`24 ETH` 临界边界 `264 B` `2-tx` 自适应 Osaka EVM 实链对拍通过（`901fe4fc…`，`17` 次免费 RPC，`USD 0`）

- 实时采集块 `26,758,122 .. 26,758,130`（`--surge-eth 24 --parity-scope selected_route --live-osaka-verify-latest --ekubo-per-crossed-tick-gas 3305 --wsteth-per-crossed-tick-gas 3305`），报告自哈希 `report_sha256 = 901fe4fc8dc5774fde9ff210e493e6478ff8d14da8c8a0f526a64bb35a8b25d1`：
  - **`2/2`（`100%`）选中 `dual_deep_sequential_2tx`（`264 B` 双笔 Calldata）**，纯热路径 **`p50 = 6.159 ms`**；
  - 头部块 **`26,758,130`**（`0x3f1c60733b…`，`0.0713 Gwei`，自动演练 `5bdfdc1a…`）：
    - **`winner_agreement = true`**（`dual_deep_sequential_2tx == dual_deep_sequential_2tx`），拆单占比 `98.27%` vs 实链 `98.25%`（仅差 `2 bps`）；
    - 离线 Rust `0.5699015152 ETH`（`593,495` gas）vs Docker Osaka EVM `0.5699040415 ETH`（`558,212` gas）→ 绝对净利误差 **`0.000002526 ETH`（`0.0044 bps` / `<= 1 bps`）**，通过 **`verified_within_threshold`**。

### D. Proof 2（真实 Fail-Closed 捕获）：`7 ETH` 极低费率边界暴露 `0.1 rETH` 最小分腿地板差异（`59f4c9c5…`，`17` 次免费 RPC，`USD 0`）

- 在块 **`26,758,124`**（`0x7f1203f020…`，`7 ETH`，`0.0765 Gwei`，报告 `59f4c9c5fea5ad9d4c34af159a74fcfd2db2b33d2196c59694e7662748d27797`，自动演练 `a0a7479c…`），新建 `--parity-scope selected_route` 门禁真实拦截了一处细粒度执行偏差（`winner_agreement = false`、`24 bps` 漂移、`parity_status = drift_threshold_exceeded`）：
  - 离线 Rust 核未施加最小分腿下限，在 `0.0765 Gwei` 临界点选择了 `99.80% / 0.20%`（仅 `0.012 rETH` 粉尘分腿）以博取 `+84.5 nano-ETH` 的 `dual_deep_sequential_2tx`；
  - 实链 Osaka 演练器强制 `DEFAULT_MIN_DUAL_LEG_RETH_WEI = 0.1 rETH`（`1.69%`，`evm_ekubo_share_bps = 9,831`），致使实链 `dual_2tx` 净利低于单笔 `ekubo_direct_only`（`evm_selected_plan = ekubo_direct_only`）。该真实 fail-closed 发现直接锁定 Wave 59 核级修复目标：为 Rust + Python 2-tx 核引入统一零默认可选 `min_dual_leg_reth_wei` 约束以消除粉尘分腿假阳性。

### E. Proof 4A & 4B：Saturn-1 跨日 `~19h` 第 3 轮联合巡检（`13120b23…`）+ 30 产物 / 39 键雷达与 FastAPI `6/6` 双重篡改核验（`e0b7b236…`）

- **Saturn-1 联合巡检 Tick #3**（`6` 次免费 RPC，`USD 0`，`report_sha256 = 13120b23eb020cdab3f632f642b3e5892a6d637edfe755e43a923ff34f2d31d1`，链式衔接 Wave 56 Tick #2 `b68e7f53…`）：
  - 推进至主网块 **`26,758,138`** / Slot **`15,999,272`**（累计 `+6,437` 执行块 / `+7,460` 信标 Slot，`rolling_history_count = 3`）；
  - 实时捕获 `RocketDepositPool` 较上一轮净增 **`+8.000000 ETH`**（`16.336320 -> 24.336320 ETH`，`joint_verdict = deposit_pool_surge_observed`），最早 Megapool `0x3fe49eae…` 解锁倒计时推进至 **`982,176 s`（`11d 8h 49m 36s`）**，4 座追踪 Megapool 总余额维持 `16.782778 ETH`（较基线自然累积 `+0.015425 ETH`）。
- **Wave 58 30 产物 / 39 键雷达**（`opportunity-radar-wave58-30artifacts-deposit-regime-20270101`，`0 RPC`）：
  - 清单扩展至 **`39` 项**（`radar_report_sha256 = e0b7b236f2a1a776a4f32c27118de6ce558cd510a47070b443ce047d249f2e0f`，第 29 项 `13120b23…`，第 30 项 `reth_live_deposit_regime_sha256 = 7aa9d13d6f…`）；
  - FastAPI 全部 **6/6** `/api/v1/radar/*` 路由返回 HTTP `200`；对第 30 类产物执行原始篡改（`live_winner`）与重签 `radar_report_sha256` 语义篡改（`frontier_cell_count = 999`），均触发全部 **6/6** 路由 fail-closed 返回 HTTP `503`。

---

## 3. 本地全量与安全验收结果（`e7d4786`）

| 验收项目 | 结果 |
| --- | --- |
| `make check`（Rust + Solidity + Ruff + Mypy + Pytest + 前端） | **通过**（Python **11,575** 通过 / 21 项沙箱 Unix 套接字跳过 / **138** 子测试、Foundry **286** 合约测试、Rust **149** 测试、前端 **12** 本地模块，仅保留 10 条既有 `os.fork()` 弃用提示） |
| `make security-check`（`pip-audit` + `bandit --ignore-nosec` + `check_secrets`） | **0 漏洞 / 0 问题**（**354,430 LOC**）/ 密钥门禁通过 |
| `make contract-security-check`（Slither `--fail-pedantic`） | **0 告警**（115 合约 / 94 检测器） |
| `make live-deployment-check profit-deployment-check` | **通过**（`execution_eligible: false`） |
| GitHub Actions CI ([`53154277048`](https://github.com/vimday/oasis-agent/actions/runs/53154277048)) | **首次推送 4/4 全绿**（连续 **32 个 Wave 27–58** 全绿！） |

---

## 4. 下一步安全推进建议（Wave 59）

1. **修复 Proof 2 实链暴露的粉尘分腿地板差异**：在 Rust `reth_dual_deep_2tx.rs` + Python `reth_dual_deep_whale.py` + Shadow 编排器引入零默认可选 `min_dual_leg_reth_wei`（对齐 Osaka 演练器 `0.1 rETH` 实链下限），消除 `7 ETH` 极低费率边界的 `99.80% / 0.20%` 粉尘分腿假阳性并复测 `winner_agreement = true`。
2. **第 31 类雷达密封工件（`39 -> 40` 清单键）**：将 `oasis.reth-burnable-collateral-regime.v1` 接入 Opportunity Radar CLI / API / 纯 DOM 控制台，在仪表盘显式高亮 `RocketStorage` 升级地址、真实可烧 `getTotalCollateral()`、队列锁 `2,808 ETH` 与幻影陷阱告警。
3. **升级 `reth_saturn_el_balance_watch.py` 动态解析 `RocketStorage`**：在不破坏历史 Wave 55–57 密封工件的前提下，支持可选动态 `RocketStorage.getAddress` 解析与同批 `getTotalCollateral()` / `getExcessBalance()` 读取，持续追踪 `0x3fe49eae…`（`11.4d`）与鲸鱼 `0x39c3911c…` 解锁倒计时。
