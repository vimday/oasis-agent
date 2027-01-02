# Wave 65 验证记录：PR #32 主干合入、3 块同块四协议滚动监控（`3/3` `monolithic_curve_only_without_fluid` → `prioritize_monolithic_curve_only_first`）、确定性双分片 CI 提速 `2.15×`（`30m3s -> 13m56s`）与 38 产物 / `47` 键机会雷达

- 日期：2027-01-02
- 前序主干合入：[PR #32](https://github.com/vimday/oasis-agent/pull/32)（Wave 64）已正式合入 `origin/main`（`6b1c479`，PR 检查 8/8 全绿，含文档 CI [`53243922123`](https://github.com/vimday/oasis-agent/actions/runs/53243922123) 4/4 全绿）
- 工作分支：`wave65/multi-block-monitor-radar-47key-and-dual-shard-ci`
- 代码提交栈：`efd5e4b`（Track 3 确定性零遗漏双分片 Python CI 与独立静态/安全门禁）→ `0a25f10`（Track 1 多块时序滚动同块四协议深度与 EIP-170 架构监控器）→ `f6a3456`（Track 2 第 37 类同块 5 池隔离 Fluid+Curve 评估与第 38 类 3-tx PBS 阴影包规范接入 Opportunity Radar `47` 键清单、后端纵深校验与纯 DOM 面板）
- GitHub Actions CI（代码 `f6a3456`）：Run [`53247359624`](https://github.com/vimday/oasis-agent/actions/runs/53247359624) **6/6 首次推送全绿**（连续 **39 个 Wave 27–65** 全绿，墙钟耗时由 Wave 64 的 `30m3s` 压缩至 **`13m56s`，提速 `2.15×` / `-53.6%`**！）
  - `Rust fastpath kernel`（`50s`）、`Profit-engine deployment confinement`（`2m20s`）、`Solidity hook`（`2m28s`）、`Python static, frontend & security`（`2m37s`）、`Python safety and accounting (shard 1/2)`（`10m44s`）、`Python safety and accounting (shard 2/2)`（`13m56s`）
- 权限与资金边界：全程 **只读 / 影子 / 离线**，零合约字节码改动，零私钥，零主网签名与广播，零付费 RPC（全部 `USD 0` PublicNode），所有工件与 API 永久锁定 `execution_eligible: false`、`release_permitted: false`、`promotion_evaluated: false`、`counts_toward_direct_5bps_gate: false`，直连三池静态 **5 bps** 验收门禁严格未变。

---

## 1. 工程交付摘要（三线零冲突并行合入，+250 项新测）

1. **多块时序滚动同块四协议深度与 EIP-170 架构监控器（`0a25f10`）**
   - 新增 [reth_tri_deep_fluid_monitor.py](../../src/oasis_agent/fastpath/reth_tri_deep_fluid_monitor.py)、[run_reth_tri_deep_fluid_monitor.py](../../scripts/run_reth_tri_deep_fluid_monitor.py) 与 [test_reth_tri_deep_fluid_monitor.py](../../tests/unit/test_reth_tri_deep_fluid_monitor.py)（77 测含 45 例篡改矩阵，schema `oasis.reth-tri-deep-fluid-disjoint-monitor.v1`）：
     - 自由组合离线 0-RPC `--existing-eval-json`（`1..64` 份，严格去重、校验与升序排列）及在线 `--live-sample-offsets`（`1 + 14 * K` 次免费 RPC，原 SQLite `RpcBudget` 预检扣额、零重试、严格 `same_block_all_four == true` / `max_block_drift == 0`）；
     - 纯整数统计多块 Ekubo `ETH/wstETH` 容量与 tick-cap 悬崖率、Fluid 可用深度、Curve 储备、共享首跳滑点、Candidate C/D/D-vs-C 净增益（`min` / 下中位数 / `max` 与 `bps` 占比）及四分支 EIP-170 样本外分布，输出客观 `rolling_architecture_recommendation`。
2. **确定性零遗漏双分片 Python CI 提速（`efd5e4b`）**
   - 升级 [.github/workflows/ci.yaml](../../.github/workflows/ci.yaml) 并新增 [run_ci_python_shard.py](../../scripts/run_ci_python_shard.py) 与 [test_ci_python_shard.py](../../tests/unit/test_ci_python_shard.py)（42 测，本地 `Makefile` 零改动）：
     - 纯标准库 LPT 字节权重装箱算法对全部 `tests/**/test_*.py` 与 `*_test.py` 进行确定性双分片，并在执行前数学证明**并集全覆盖、两两零重叠、零符号链接逃逸**；
     - 在 CI 中拆分独立 `Python static, frontend & security`（`compileall` / `ruff` / `mypy` / `--verify-all-shards` / `frontend-check` / `pip-audit` / `bandit` / `check_secrets`，仅 `2m37s`）与 2 路并行 `Python safety and accounting (shard 1/2 & 2/2)`，保持 100% 安全与测试覆盖的同时将 CI 总耗时由 `30m3s` 降至 **`13m56s`**。
3. **第 37 类 5 池隔离 Fluid+Curve 评估 & 第 38 类 3-tx PBS 阴影包规范接入 Opportunity Radar（`45 -> 47` 键清单，`f6a3456`）**
   - 升级 [run_opportunity_radar.py](../../scripts/run_opportunity_radar.py)、[routers_radar.py](../../src/oasis_agent/server/routers_radar.py)、[radar.js](../../src/oasis_agent/server/static/radar.js) 及三套雷达测试（[test_opportunity_radar.py](../../tests/unit/test_opportunity_radar.py)、[test_server_radar_api.py](../../tests/unit/test_server_radar_api.py)、[test_console_radar.py](../../tests/unit/test_console_radar.py)，2,043 测含 131 项 Wave 65 新测，12 模块 0 `innerHTML`）：
     - 新增 `--reth-tri-deep-fluid-disjoint-json`（第 **37** 类 → 36 键 `reth_tri_deep_fluid_disjoint` + `reth_tri_deep_fluid_disjoint_sha256`）与 `--reth-tri-deep-3tx-shadow-bundle-json`（第 **38** 类 → 32 键 `reth_tri_deep_3tx_shadow_bundle` + `reth_tri_deep_3tx_shadow_bundle_sha256`），清单扩至 **`47`** 项并完整向后兼容 40/41/43/45 键清单，任意 1-wei 贿赂守恒漂移、池隔离违例或权限解锁均 fail-closed 返回 HTTP `503` 并清空 DOM。

---

## 2. Aleph 四项 2027-01-02 真实以太坊主网零成本实证（全部 `USD 0`）

### A. Proof 1：实时 `29` 请求 3 块同块四协议滚动深度与 EIP-170 架构监控（`6efe8092…` + 0-RPC 回放 `32aa2dd7…`）

- 组合 Wave 64 留存单块 `26,761,807` 与本次实时 `--live-sample-offsets 20,0`（`1` 次块头 + `2 × 14` 次单块四协议同采 = `29` 次免费 RPC，`USD 0`，`report_sha256 = 6efe80928c73a6f5fe004249c6d145bbc59ebcc09ee15978656708679457d6c6`，`monitor_binding_sha256 = 2ecd473ccc05e6779c1580a62ccb4fdb3e7142da383444f0a40e683cdb2669d6`，离线 0-RPC 回放 `32aa2dd7…` 14/14 核心数值与裁决键逐比特一致）：
  - **跨越 `328` 块、全部 `3/3`（`100%`）零漂移单块同采（`max_block_drift = 0`）**：

| 块高 | 块哈希 | 来源 | Ekubo 首跳容量（悬崖） | Fluid 可用 `wstETH` | Curve `rETH` 储备 | Max D vs C | 共享首跳滑点 | D 胜 C 单元 | EIP-170 裁决 |
| ---: | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `26,761,807` | `0x81753a55` | 留存单块 | `132.70 wstETH` (`ok`) | `9,929.28 wstETH` | `45.80 rETH` | `+0.000635 ETH` | `+0.002274 ETH` | `6/30` | `monolithic_curve_only_without_fluid` |
| `26,762,115` | `0xd592b967` | 实时同采 | `132.70 wstETH` (`ok`) | `9,944.11 wstETH` | `46.05 rETH` | `-0.001026 ETH` | `+0.000923 ETH` | `0/30` | `monolithic_curve_only_without_fluid` |
| `26,762,135` | `0x55ab209e` | 实时同采 | `132.70 wstETH` (`ok`) | `9,944.11 wstETH` | `46.05 rETH` | `-0.001025 ETH` | `+0.000924 ETH` | `0/30` | `monolithic_curve_only_without_fluid` |

- **样本外多块架构结论**：3 块全窗口中 Curve 二跳相对双池稳定贡献 **`+0.116105 .. +0.118897 ETH`**（下中位数 `+0.118807 ETH`），而 Ekubo 首跳持续维持 `132.70 wstETH` 深流动性（`0/3` 悬崖），因 Ekubo 费率 `0.50 bps` 低于 Fluid `1.00 bps`，Candidate D 仅在 `1/3`（`33.33%`）区块微幅胜过 C；监控器给出 **`3/3`（`100.00%`）`monolithic_curve_only_without_fluid` → 滚动建议 `prioritize_monolithic_curve_only_first`**，以客观实证保护 `OasisAtomicRethBurnExecutor` `1,229 B` 安全 EIP-170 裕量、避免过早立项 Companion-Tx3。

### B. Proof 2：跨 OS 确定性双分片 CI 覆盖验证（macOS ↔ Aleph Linux）

- 在 macOS 本地与 Aleph Linux 上执行 `python -m scripts.run_ci_python_shard --shard-index 1 --shard-count 2 --verify-all-shards` 得到完全一致的 **`partition_sha256 = acc47ebe3822d32730cdd82dc92039c1c4359525dd6d7a8022e63e7ffa17974e`**：全部 **`557`** 个测试文件拆分为 `278` 文件（`6,479,390 B`）vs `279` 文件（`6,479,475 B`），两片权重仅差 **`85 B`（`0.00066%`）**，零重叠、零遗漏。

### C. Proof 3：实时 7 请求 `USD 0` Tick #9 CL+EL 联合巡检（块 `26,762,146` / Slot `16,003,311`，`99175670…`）

- 链式续采 Tick #8（`f52f2e14…`），累计推进 **`+10,445` EL 块 / `+11,499` CL slots**（`sequence_index = 9`，`4` Beacon + `3` EL = `7` 次免费 RPC，`report_sha256 = 991756706266fd53af28c54e013f605efbbf2986b63c4f9beb72576fee833d0b`）：
  - **实时捕获 `+0.006255 ETH` Megapool skimming 流入**（`0x39c3911c…` 余额由 `9.247766 -> 9.254021 ETH`，4 座 Megapool 总额由 `16.786567 -> 16.792822 ETH`，较 Tick #1 累计 `+0.010044 ETH`）；
  - `0x3fe49eae…` 倒计时推进至 **`10d 19h 21m`**，`immediately_burnable_eth_wei = 993,942,930,449 wei`（0 wei 守恒通过），队列锁与旧地址幻影告警持续稳定。

### D. Proof 4：Wave 65 **38 产物 / `47` 键**机会雷达与 FastAPI `6/6` 九重篡改 fail-closed 核验（`99d74ee5…`）

- 建成 **38 产物 / `47` 键**雷达 `opportunity-radar-wave65-38artifacts-disjoint-pbs-20270102`（`radar_report_sha256 = 99d74ee54b399d450b7cfde460fe72e8071175977f0b517ce6c15c23641741a7`，摄入 Tick #9 `99175670…`、第 37 类同块 5 池隔离评估 `121c7656…` 与第 38 类 3-tx 逆瀑布 PBS 包 `031842b3…`）：
  - FastAPI **6/6** 路由全部返回 HTTP `200`，准确输出第 37 类 `5` 池隔离 / `d_gain_bps = 608` / `companion_margin = 18,076 B` 与第 38 类 `4` 构块商 / `final_tx3_bribe_share_bps = 2516` / `lift_bps = +252`；
  - 全部 **9 组篡改**（`37th_raw_unresealed`、`37th_cell_sum_break`、`37th_shared_pool_break`、`37th_manifest_sha`、`38th_bribe_1wei_drift`、`38th_tx_count_ne_3`、`38th_auth_unlock`、`38th_manifest_sha`、`36th_manifest_sha`）均触发 **6/6 路由 fail-closed 返回 HTTP `503`**。

---

## 3. 本地全量与安全验收结果（`f6a3456`）

| 验收项目 | 结果 |
| --- | --- |
| `make check`（Rust + Solidity + Ruff + Mypy + Pytest + 前端） | **通过**（Python **`12,800`** 通过 / 21 项沙箱 Unix 套接字跳过 / **138** 子测试、Foundry **286** 合约测试、Rust **150** 测试、前端 **12** 本地模块 0 `innerHTML`，仅保留 10 条既有 `os.fork()` 弃用提示） |
| `make security-check`（`pip-audit` + `bandit --ignore-nosec` + `check_secrets`） | **0 漏洞 / 0 问题**（**390,876 LOC**，`0` `#nosec`）/ 密钥门禁通过 |
| `make contract-security-check`（Slither `--fail-pedantic`） | **0 告警**（115 合约 / 94 检测器） |
| `make live-deployment-check profit-deployment-check` | **通过**（`execution_eligible: false`） |
| GitHub Actions CI ([`53247359624`](https://github.com/vimday/oasis-agent/actions/runs/53247359624)) | **6/6 首次推送全绿**（`13m56s` 墙钟耗时，提速 **`2.15×`**；连续 **39 个 Wave 27–65** 全绿！） |

---

## 4. 下一步安全推进建议（Wave 66）

1. **在本地隔离 Anvil Osaka 分叉上实测 Curve CryptoSwap `0x2570f1bd…`（`wstETH -> rETH`）真实 Gas 与 0-wei 输出对拍（继续零主网部署、零修改 `OasisAtomicRethBurnExecutor`！）**：针对 Wave 65 3 块样本外全票指向 `prioritize_monolithic_curve_only_first` 的结论，先用只读 Anvil 分叉实测 `Ekubo ETH/wstETH` → `Curve 0x2570f1bd… exchange(0, 1, dx, min_dy)` → `RocketTokenRETH.burn` 的真实 EVM Gas（核验当前保守假设 `470,000 gas` 是否有大幅压缩空间）及离线 Curve 分段下界误差（bps），彻底夯实合约立项前的最后一公里实链数据。
2. **将第 39 类多块滚动 4 协议架构监控器（`oasis.reth-tri-deep-fluid-disjoint-monitor.v1`）接入 Opportunity Radar（扩至 `48` 键）**，在控制台直接展示多块同采 `prioritize_monolithic_curve_only_first` 分布与 Ekubo/Fluid/Curve 中位深度曲线。
3. **PR `#33` 双分片 CI 全绿后快速合入 `origin/main`（预计 ~14m 完成）**，并持续零成本推进 Saturn-1 退出解锁倒计时巡检（`0x3fe49eae…` 已进入 `10d 19h` 窗口）。
