# Wave 59 验证记录：PR #26 主干合入、Rust+Python 最小分腿地板对齐（`7 ETH` 误差直降 `222.8×` 至 `0.0106 bps` / `0.328 ms`）、3 请求 `RocketStorage` 动态执行层巡检（捕获 `1 wei` 立即可烧）与 31 产物 / 40 键雷达

- 日期：2027-01-02
- 前序主干合入：[PR #26](https://github.com/vimday/oasis-agent/pull/26) 已正式合入 `origin/main`（`97229ae`，PR 检查全绿）
- 工作分支：`wave59/min-dual-leg-floor-radar-31st-burnable-and-el-watch-rocket-storage`
- 代码提交栈：`70f5e51`（Track 3 执行层 Saturn-1 巡检器可选 `RocketStorage` 动态解析）→ `418d726`（Track 2 第 31 类真实可烧抵押品雷达 / 40 清单键）→ `961b1b9`（Track 1 Rust+Python+Shadow 零默认最小分腿地板）→ `a2dd756`（联调修复：第 28 类雷达后端与纯 DOM 前端接受可选 `burnable_collateral_audit` 与 `RocketStorage` 解析地址）
- GitHub Actions CI（代码 `a2dd756`）：Run [`53166001617`](https://github.com/vimday/oasis-agent/actions/runs/53166001617) **4/4 全绿**（连续 **33 个 Wave 27–59** 全绿！）
  - `Rust fastpath kernel`（`1m13s`）、`Solidity hook`（`2m2s`）、`Profit-engine deployment confinement`（`2m18s`）、`Python safety and accounting`（`19m11s`）
- 权限与资金边界：全程 **只读 / 影子 / 离线 / 本地回环 Docker Osaka Anvil**，零合约字节码改动，零私钥，零主网签名与广播，零付费 RPC（全部 `USD 0` PublicNode），所有工件与 API 永久锁定 `execution_eligible: false`、`release_permitted: false`、`promotion_evaluated: false`、`counts_toward_direct_5bps_gate: false`，直连三池静态 **5 bps** 验收门禁严格未变。

---

## 1. 工程交付摘要（三线并行 + 跨轨实测联调闭环）

1. **Rust + Python + Shadow 零默认可选最小分腿地板（`961b1b9`，直修 Wave 58 Proof 2 实链发现）**
   - 升级 [reth_dual_deep_2tx.rs](../../crates/oasis-core/src/reth_dual_deep_2tx.rs)、[bridge.py](../../src/oasis_agent/fastpath/bridge.py)、[reth_dual_deep_whale.py](../../src/oasis_agent/fastpath/reth_dual_deep_whale.py)、[reth_dual_deep_shadow.py](../../src/oasis_agent/fastpath/reth_dual_deep_shadow.py)、[run_reth_dual_deep_2tx_shadow.py](../../scripts/run_reth_dual_deep_2tx_shadow.py)、[reth_dual_deep_shadow_monitor.py](../../src/oasis_agent/fastpath/reth_dual_deep_shadow_monitor.py) 与 [run_reth_dual_deep_2tx_shadow_monitor.py](../../scripts/run_reth_dual_deep_2tx_shadow_monitor.py)（Rust 150 测 + Python 119 测全过）：
     - 引入零默认可选参数 `--min-dual-leg-reth-wei`（`0..=100 rETH`，默认 `0` 时完全省略键名以逐比特兼容 Wave 52–58 密封哈希 `672c7206…`；推荐对齐实链 Osaka 演练器下限 `100_000_000_000_000_000` = `0.1 rETH`）；
     - Rust 与 Python 采用完全一致的可行域网格 `[floor, max_burnable - floor]`、水填与 128 轮坐标精炼，实现全部 4 组 `(tick_gas × floor)` 组合 **0 wei Rust == Python 对齐**，并在各层 verifier 中对 `dual_2tx` 双腿强制 fail-closed 校验 `q_ek >= floor && q_ws >= floor`。
2. **第 31 类真实可烧抵押品与幻影陷阱雷达（`418d726` + `a2dd756`）**
   - 升级 [run_opportunity_radar.py](../../scripts/run_opportunity_radar.py)、[routers_radar.py](../../src/oasis_agent/server/routers_radar.py)、[radar.js](../../src/oasis_agent/server/static/radar.js) 及三套雷达测试（[test_opportunity_radar.py](../../tests/unit/test_opportunity_radar.py)、[test_server_radar_api.py](../../tests/unit/test_server_radar_api.py)、[test_console_radar.py](../../tests/unit/test_console_radar.py)，雷达套件 1,544 测全过，12 模块 0 `innerHTML`）：
     - 新增 `--reth-burnable-collateral-regime-json`（第 **31** 类：`oasis.reth-burnable-collateral-regime.v1` → `reth_burnable_collateral_regime` + `reth_burnable_collateral_regime_sha256`），清单扩至 **40** 项，FastAPI 与前端纯 DOM 均严格重验 0 wei 抵押守恒、`RocketStorage` 升级一致性、队列锁与幻影陷阱告警；
     - 并在 Aleph 实链联调中实时捕获并修复第 28 类雷达校验器对 `--resolve-rocket-storage` 新增 `burnable_collateral_audit` 段的兼容（`a2dd756`），实现第 28 类与第 31 类全链路同屏互通与 fail-closed `503` 防护。
3. **执行层 Saturn-1 巡检器可选 `RocketStorage` 动态解析与抵押审计（`70f5e51`）**
   - 升级 [reth_saturn_el_balance_watch.py](../../src/oasis_agent/fastpath/reth_saturn_el_balance_watch.py)、[run_reth_saturn_el_balance_watch.py](../../scripts/run_reth_saturn_el_balance_watch.py) 与 [test_reth_saturn_el_balance_watch.py](../../tests/unit/test_reth_saturn_el_balance_watch.py)（99 测含 33 例篡改矩阵）：
     - 保持默认 2 请求路径与历史 Wave 55–58 密封工件 100% 逐比特兼容；
     - 新增 `--resolve-rocket-storage`（`3` 次免费 RPC，`USD 0`：`eth_getBlockByNumber` + `RocketStorage.getAddress` + 合并 `Multicall3`），产出 19 键 `burnable_collateral_audit` 并自动区分 `deposit_pool_surge_is_queue_locked` 与 `immediate_burnable_surge_detected`。

---

## 2. Aleph 四项 2027-01-02 真实以太坊主网零成本实证（全部 `USD 0`）

### A. Proof 1A & 1C：原块 `26,758,124`（`7 ETH`）精确 A/B 修复验证（`0 RPC`，误差骤降 `222.8×`）与 i7-13700 亚毫秒基准

- **Wave 52/53/56 逐比特回归 & 亚毫秒 FFI（Aleph i7-13700，真实主网块 `26,748,313`）**：
  - 默认 `(0, 0, 0)` 输出自哈希仍精确保持 **`672c72066edd89be416bd05833deea0076f5f7e340e67d71c898180a54bf6ffa`**（单块纯 Rust FFI **`0.297 ms`**）；
  - 同时启用 `3,305 gas/tick` + `0.1 rETH` 最小分腿地板后，全 30 单元 **0 wei Rust == Python 对齐**（`5d7c4d40…`），单块纯 Rust FFI 仅 **`0.328 ms`**（亚毫秒无退化）。
- **原 Wave 58 Proof 2 块 `26,758,124`（`7 ETH`、`0.0765 Gwei`）精确同块 A/B 对照（`0 RPC`）**：
  - 修复前（`min_dual_leg_reth_wei = 0`）：选出 `dual_deep_sequential_2tx`（`264 B`、`0.012 rETH` 粉尘分腿）vs 实链 `ekubo_direct_only` → `winner_agreement = false`，绝对误差 **`439,690,397,681,895 wei`（`24 bps`）**，`drift_threshold_exceeded`；
  - 修复后（`min_dual_leg_reth_wei = 0.1 rETH`，捆绑 `becd8c16…` / 监控 `155b9736…`）：选出 **`ekubo_direct_only`（`100 B`）** == 实链 `ekubo_direct_only` → **`winner_agreement = true`**，离线 `0.1857156817 ETH` vs 实链 `0.1857176549 ETH`，绝对误差骤降至 **`1,973,276,274,681 wei`（`0.000001973 ETH` = `0.0106 bps`，误差直降 `222.8×`）**，通过 **`verified_within_threshold`**。

### B. Proof 1B：全新 2027-01-02 实时 `7 ETH` + `0.1 rETH` 地板自动 Docker Osaka EVM 对拍（`3f000272…`，`17` 次免费 RPC，`USD 0`）

- 实时采集块 `26,758,540 .. 26,758,548`（`--surge-eth 7 --min-dual-leg-reth-wei 100000000000000000 --ekubo-per-crossed-tick-gas 3305 --wsteth-per-crossed-tick-gas 3305 --parity-scope selected_route --live-osaka-verify-latest`），报告自哈希 `report_sha256 = 3f00027276d390ed7c84de631b25cdb72c9efef172fc00029aef97b63cf33abf`：
  - **`2/2`（`100%`）选中 `ekubo_direct_only`（`100 B`）**，纯热路径 **`p50 = 6.267 ms`**（Rust `3.262 ms` / Calldata `72 us`）；
  - 全新头部块 **`26,758,548`**（`0x31fc8a2089…`，`0.2621 Gwei`，自动演练 `85bead1b…`）：
    - **`winner_agreement = true`**，离线 `0.1718366036 ETH`（`235,865` gas）vs Docker Osaka EVM `0.1718391917 ETH`（`225,991` gas，`gas_diff = +9,874`），绝对误差 **`0.000002588 ETH`（`0.0151 bps` / `<= 1 bps`）**，且双池对照亦通过 `<= 1 bps`，通过 **`verified_within_threshold`**。

### C. Proof 2：实时 3 请求 `USD 0` 执行层 Saturn-1 巡检 `--resolve-rocket-storage`（`21819ba1…`，块 `26,758,553`）

- 在主网块 **`26,758,553`**（累计推进 `+11,409` 块，`el_requests_used = 3`，`USD 0`，`report_sha256 = 21819ba1cb2dfd6e25c938be207fb898df149ba8d742d7bb07785259050fc41b`）实测：
  - 动态解析 `resolved_deposit_pool_address = 0xce15294273cfb9d9b628f4d61636623decdf4fdc`（`deposit_pool_upgraded_from_legacy = true`）；
  - 实时捕获 `RocketTokenRETH.getTotalCollateral()` 已进一步回落至 **`1 wei`**（`reth_contract_eth_balance_wei = 1` + `deposit_pool_excess_balance_wei = 0`，**0 wei 守恒通过**），而存款池名义余额仍为 `24.336320 ETH`（较 Wave 55 净增 `+8.000000 ETH`，全部被 `2,808.000000 ETH` 节点队列锁死）；
  - 精准输出 **`deposit_pool_surge_is_queue_locked = true`**、**`immediate_burnable_surge_detected = false`**、**`legacy_stale_address_phantom_detected = true`**（4 座 Megapool 总余额维持 `16.782778 ETH`，`early_pre_window_activity_count = 0`）。

### D. Proof 3：Wave 59 31 产物 / 40 键雷达与 FastAPI `6/6` 三组篡改 fail-closed 核验（`f6260b0b…`，`0 RPC`）

- 雷达输出 `opportunity-radar-wave59-31artifacts-burnable-20270102`（同时摄入第 28 类新版 `--resolve-rocket-storage` 执行层巡检 `21819ba1…` 与第 31 类真实可烧抵押分析 `ab9f02d0…`，清单扩至 **`40` 项**，`radar_report_sha256 = f6260b0b0330e606679ba73939e89466433e5d557fddce2f3b2e49003c4aac1f`）：
  - FastAPI 全部 **6/6** `/api/v1/radar/*` 路由返回 HTTP `200`；
  - 对第 31 类原始篡改（`phantom_liquidity_trap_detected`）、第 31 类重签语义守恒篡改（`reth_total_collateral_wei`）以及第 28 类 `burnable_collateral_audit` 重签语义守恒篡改，**全部三组均触发 6/6 路由 fail-closed 返回 HTTP `503`**。

---

## 3. 本地全量与安全验收结果（`a2dd756`）

| 验收项目 | 结果 |
| --- | --- |
| `make check`（Rust + Solidity + Ruff + Mypy + Pytest + 前端） | **通过**（Python **11,706** 通过 / 21 项沙箱 Unix 套接字跳过 / **138** 子测试、Foundry **286** 合约测试、Rust **150** 测试、前端 **12** 本地模块，仅保留 10 条既有 `os.fork()` 弃用提示） |
| `make security-check`（`pip-audit` + `bandit --ignore-nosec` + `check_secrets`） | **0 漏洞 / 0 问题**（**356,706 LOC**）/ 密钥门禁通过 |
| `make contract-security-check`（Slither `--fail-pedantic`） | **0 告警**（115 合约 / 94 检测器） |
| `make live-deployment-check profit-deployment-check` | **通过**（`execution_eligible: false`） |
| GitHub Actions CI ([`53166001617`](https://github.com/vimday/oasis-agent/actions/runs/53166001617)) | **4/4 全绿**（连续 **33 个 Wave 27–59** 全绿！） |

---

## 4. 下一步安全推进建议（Wave 60）

1. **将 `--resolve-rocket-storage` 贯通至 CL+EL 联合滚动巡检器（`run_reth_saturn_joint_watch.py`）**：让单命令 `7` 请求（`4` Beacon + `3` EL，`USD 0`）联合巡检原生区分“队列锁定的名义存款池激增”与“真实立即可烧 `getTotalCollateral()` / Megapool 直接到账激增”，防止 `2027-01-12` 解锁窗口临近前的队列锁假告警。
2. **将 `--min-dual-leg-reth-wei` 透传至 `reth_burnable_collateral_regime.py` 与 `reth_live_deposit_regime.py`**：统一所有前沿扫描工具与实链 Osaka 演练器的 `0.1 rETH` 最小分腿地板，消除小体量交叉 `baseFee` 边界上的粉尘分腿偏差。
3. **持续零成本滚动追踪 `0x3fe49eae…`（`11.3d`）与鲸鱼 `0x39c3911c…`（`12.6d`）解锁窗口并补齐 `radar.js` 第 28 类 `burnable_collateral_audit` 队列锁徽章展示**，确保控制台直接同屏展示真实 `1 wei` 可烧状态与倒计时跃迁。
