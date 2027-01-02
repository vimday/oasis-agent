# Wave 66 验证记录：PR #33 主干合入、Curve CryptoSwap + `rETH.burn` Osaka 分叉 0-wei 对拍与 Gas 标定（`470k -> 495k`）、预合约 EIP-170 字节码与 146 B 紧缩编码审计及 39 产物 / `48` 键机会雷达（连续 40 个 Wave 全绿 & Python 突破 13,000 测）

- 日期：2027-01-02
- 前序主干合入：[PR #33](https://github.com/vimday/oasis-agent/pull/33)（Wave 65）已正式合入 `origin/main`（`4f1c412`，PR 检查 **12/12** 全绿，含双分片文档 CI [`53249846787`](https://github.com/vimday/oasis-agent/actions/runs/53249846787) 6/6 全绿，`13m32s`）
- 工作分支：`wave66/curve-osaka-gas-drill-eip170-codec-and-radar-48key`
- 代码提交栈：`c66707c`（Track 3 预合约 Curve EIP-170/EIP-3860 字节码审计、146 B 紧缩编码与监控门控立项就绪规范）→ `076ad18`（Track 1 本地回环 Osaka Anvil Curve CryptoSwap + `rETH.burn` Gas 标定与 0-wei 对拍演练）→ `31d819d`（Track 2 第 39 类多块 Fluid+Curve 滚动监控接入 Opportunity Radar `48` 键清单、后端纵深校验与纯 DOM 面板）
- GitHub Actions CI（代码 `31d819d`）：Run [`53252835355`](https://github.com/vimday/oasis-agent/actions/runs/53252835355) **6/6 首次推送全绿**（墙钟 `16m54s`，**里程碑：连续 40 个 Wave 27–66 首次推送全绿！**）
  - `Rust fastpath kernel`（`1m5s`）、`Python static, frontend & security`（`1m55s`）、`Solidity hook`（`1m59s`）、`Profit-engine deployment confinement`（`2m26s`）、`Python safety and accounting (shard 1/2)`（`14m23s`）、`Python safety and accounting (shard 2/2)`（`16m54s`）
- 跨 OS 双分片一致：`559` 个测试文件拆分 `279`（`6,579,129 B`）vs `280`（`6,579,213 B`），偏差仅 **`84 B`（`0.00064%`）**，macOS 与 Aleph Linux 产出完全一致的 `partition_sha256 = 1e6911c4d1d167cfbb9c84faebf0d2d1c7cc655ba98767fa761a5f62539e63e7`
- 权限与资金边界：全程 **只读 / 影子 / 离线 / 本地回环分叉**，零合约字节码改动（`contract_modified: false`），零私钥，零主网签名与广播，零付费 RPC（全部 `USD 0` PublicNode），所有工件与 API 永久锁定 `execution_eligible: false`、`release_permitted: false`、`promotion_evaluated: false`、`counts_toward_direct_5bps_gate: false`，直连三池静态 **5 bps** 验收门禁严格未变。

---

## 1. 工程交付摘要（三线零冲突并行合入，+279 项新测 → 13,079 测）

1. **Curve CryptoSwap (`wstETH -> rETH`) + `rETH.burn` 本地回环 Osaka Anvil 实链 Gas 与 0-wei 对拍演练（`076ad18`）**
   - 新增 [reth_curve_osaka_drill.py](../../src/oasis_agent/fastpath/reth_curve_osaka_drill.py)、[run_reth_curve_osaka_drill.py](../../scripts/run_reth_curve_osaka_drill.py) 与 [test_reth_curve_osaka_drill.py](../../tests/unit/test_reth_curve_osaka_drill.py)（81 测含 40 例篡改矩阵与真实回环 HTTP E2E，schema `oasis.reth-curve-osaka-gas-drill.v1`）：
     - 在隔离 `127.0.0.1` 本地/Docker Osaka Anvil 分叉上固定区块与块哈希，按 `(1, 5, 10, 24, 28, 56)` ETH 逐档以 `evm_snapshot`/`evm_revert` 隔离执行真实 Curve `0x2570f1bd5d2735314fc102eb12fc1afe9e6e7193.exchange(0, 1, dx, 0)` 与 `RocketTokenRETH.burn(uint256)`；
     - 严格校验 EVM 实收 `rETH` 与链上 `get_dy` 及同块 `oasis.reth-curve-venues-probe.v1` 的 `0-wei` / `1 bps` 一致性、`rETH.burn` 到账 `0-wei` 守恒、离线 `CurveLadderOracle` 分段线性下界保守性，以及纯整数 Gas 标定裁决。
2. **预合约 EIP-170/EIP-3860 编译字节码审计、146 B 紧缩 Calldata 编解码与监控门控就绪规范（`c66707c`）**
   - 新增 [reth_curve_adapter_spec.py](../../src/oasis_agent/fastpath/reth_curve_adapter_spec.py)、[audit_reth_curve_adapter_eip170.py](../../scripts/audit_reth_curve_adapter_eip170.py) 与 [test_reth_curve_adapter_eip170.py](../../tests/unit/test_reth_curve_adapter_eip170.py)（116 测含 36+ 例篡改、12 项安全不变量与 54 现有选择器防碰撞审计，schema `oasis.reth-curve-adapter-eip170-audit.v1`）：
     - 0-RPC 只读解析 Foundry 编译产物 `OasisAtomicRethBurnExecutor.json`，核对 EIP-170 (`24,576 B`) 与 EIP-3860 (`49,152 B`) 剩余裕量与 `keccak256`/`sha256`；
     - 制定零 ABI 冗余的 `146 B` 紧缩格式 `ekubo_wsteth_curve_2hop`（唯一无碰撞选择器 `0xbb890557`，较 356 B 标准 ABI 省 `210 B`，含 EIP-2028 与 EIP-7623 Gas 下限），并用 7 组件纯整数预算（`<= 1,200 B`）联同 Wave 65 多块监控器客观输出 `contract_prototype_readiness`（`contract_modified: false`）。
3. **第 39 类多块 Fluid+Curve 深度与 EIP-170 架构监控接入 Opportunity Radar（`47 -> 48` 键清单，`31d819d`）**
   - 升级 [run_opportunity_radar.py](../../scripts/run_opportunity_radar.py)、[routers_radar.py](../../src/oasis_agent/server/routers_radar.py)、[radar.js](../../src/oasis_agent/server/static/radar.js) 及三套雷达测试（[test_opportunity_radar.py](../../tests/unit/test_opportunity_radar.py)、[test_server_radar_api.py](../../tests/unit/test_server_radar_api.py)、[test_console_radar.py](../../tests/unit/test_console_radar.py)，2,125 测含 82 项 Wave 66 新测，12 模块 0 `innerHTML`）：
     - 新增 `--reth-tri-deep-fluid-monitor-json`（第 **39** 类 → 38 键 `reth_tri_deep_fluid_monitor` + `reth_tri_deep_fluid_monitor_sha256`），完整向后兼容 40/41/43/45/47 键清单；后端纵深校验样本守恒、整除 `bps` 比率、下中位数符号定理与非授权锁死，任意违例 fail-closed 返回 HTTP `503` 并清空 DOM。

---

## 2. Aleph 四项 2027-01-02 真实以太坊主网零成本实证（全部 `USD 0`）

### A. Proof 1：本地回环 Docker Osaka Anvil Curve CryptoSwap + `rETH.burn` 实链 Gas 与 0-wei 对拍（块 `26,762,135`，`617b03a5…` + 0-RPC 回放 `a24d9ba8…`）

- 在 Aleph 上以 `ghcr.io/foundry-rs/foundry:latest` 启动本地 `127.0.0.1` Osaka Anvil 分叉，严格钉死 Wave 65 留存块 **`26,762,135`**（`0x55ab209ed049e3ff95b982f0f302563b5a69615160ca145bb734abb00fe1384f`，关联 `curve_venues.json` `ef59414c…`，`block_drift = 0`；`report_sha256 = 617b03a55ce7fc818a486a375ed6bc65b3bcd947412b4e01d2aff9c02384a113`，0-RPC 离线回放 `a24d9ba8…` 全部 `summary` / `gas_model` / `size_drills` 逐比特一致）：
  - **6/6 档位实链执行全部达成 `0 wei / 0 bps` 精确对拍**：EVM 实收 `rETH`、链上 `get_dy`、Wave 65 同块探针 `get_dy` 及 `RocketTokenRETH.burn` 到账 ETH 全部 **0 wei 误差**；离线 `CurveLadderOracle` 分段线性下界 **6/6 严格保守**。
  - **实测重大发现（立项前提前暴露 Gas 低估！）**：受 Curve CryptoSwap `tweak_price`/EMA 价格更新冷路径影响，`1 ETH` 档 `Curve.exchange` 实测达 `224,641 gas`（其余 5 档 `192,227..203,438`，中位 `199,730`），`rETH.burn` 为 `132,333..132,345`，叠加 `135,000` Ekubo 首跳估算后保守组合总 Gas 中位 **`467,075`**、峰值 **`491,974`**（且 `56 ETH` 为 `470,783`），触发客观裁决 **`raise_gas_assumption_above_470k` → 建议标定基准 `495,000 gas`**（`+25,000 gas`，在 `0.25 Gwei` 仅多 `0.000006 ETH`、在 `1.0 Gwei` 仅多 `0.000025 ETH`，相对 Curve `+0.116..+0.119 ETH` 净增几乎可忽略；且两笔独立回环交易共含至多 `42,000` 固有交易 Gas，单片原子合约有进一步压缩空间）：

| 规模 (ETH) | `dx` (`wstETH`) | EVM 实收 (`rETH`) | 对拍误差 | `approve` Gas | `exchange` Gas | `burn` Gas | 保守组合总 Gas | vs `470k` | 离线分段下界 |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: |
| 1 | `0.797732` | `0.868061` | `0 wei / 0 bps` | `46,240` | `224,641` | `132,333` | **`491,974`** | `+21,974` | 保守 |
| 5 | `3.988660` | `4.333877` | `0 wei / 0 bps` | `46,240` | `192,227` | `132,333` | `459,560` | `-10,440` | 保守 |
| 10 | `7.977321` | `8.661488` | `0 wei / 0 bps` | `46,240` | `194,696` | `132,333` | `462,029` | `-7,971` | 保守 |
| 24 | `19.145570` | `20.741808` | `0 wei / 0 bps` | `46,252` | `199,730` | `132,345` | `467,075` | `-2,925` | 保守 |
| 28 | `22.336499` | `24.133489` | `0 wei / 0 bps` | `46,252` | `200,584` | `132,345` | `467,929` | `-2,071` | 保守 |
| 56 | `44.672998` | `39.672088` | `0 wei / 0 bps` | `46,252` | `203,438` | `132,345` | **`470,783`** | `+783` | 保守 |

### B. Proof 2：0-RPC 跨 OS 编译字节码 EIP-170 审计与 146 B 紧缩编码验证（`dddbd229…`）

- 审计 Foundry 编译产物 `OasisAtomicRethBurnExecutor.json`（macOS 本地与 Aleph Linux 产出完全一致的 `runtime_bytecode_keccak256 = 0xc7876441184e2734b7432e4fb2b51951cf82febc5c97ae4dd70e6267f08945c3`、`runtime_bytecode_sha256 = 342386d8…`，`report_sha256 = dddbd22947c2bcae661ed9e5e6cc70a6cd092ce9e3a3b5d0dd3e098a2e96a87c`，`contract_modified = false`，0 RPC）：
  - **字节码裕量**：现有运行字节码 **`22,147 B`**（EIP-170 剩余 **`2,429 B`**），创建字节码 **`23,084 B`**（EIP-3860 剩余 **`26,068 B`**）；7 组件纯整数预算 `220+140+360+120+80+90+190 = 1,200 B` → 预计运行字节码 **`23,347 B`**，剩余裕量 **`1,229 B >= 1,024 B`**（超出安全底线 `+205 B`）。
  - **紧缩编码**：`146 B`（省 `210 B` vs 356 B 标准 ABI，比 164 B `wsteth_two_hop` 还省 `18 B`），选择器 **`0xbb890557`** 经全量 `54` 既有选择器无碰撞验证，EIP-2028 calldata `1,496 gas` / EIP-7623 地板 `3,740 gas`（tx 地板 `24,740 gas`），**12/12** 安全不变量全过。
  - **监控门控立项裁决**：结合 Wave 65 3 块监控器 `6efe8092…`（`3/3` = `100.00%` `monolithic_curve_only_without_fluid`），客观输出 **`ready_for_isolated_anvil_prototype`**（`eip170_safe_headroom_and_multiblock_monolithic_curve_consensus`）。

### C. Proof 3：实时 7 请求 `USD 0` Tick #10 CL+EL 联合巡检（块 `26,762,412` / Slot `16,003,582`，`205047de…`）

- 链式续采 Tick #9（`99175670…`），累计推进 **`+10,711` EL 块 / `+11,770` CL slots**（`sequence_index = 10`，`4` Beacon + `3` EL = `7` 次免费 RPC，`report_sha256 = 205047de0451cb0a88cb43831cf3d1db3b5572d7d0f711c620a969480f6d2631`）：
  - **再捕获 `+0.003278 ETH` 实时 Megapool skimming 流入**（4 座 Megapool 总额由 `16.792822 -> 16.796100 ETH`，较 Tick #1 累计 `+0.013323 ETH`，较基线 `+0.028748 ETH`）；
  - `0x3fe49eae…` 解锁倒计时推进至 **`10d 18h 27m 36s`**（`930,456 s`，`2027-01-12T23:44:23Z`）；`immediately_burnable_eth_wei` 由 Tick #9 的 `993,942,930,449 wei` 被外部套利者扫降至 **`6,858,880,683 wei`**（0 wei 守恒通过），`deposit_pool = 24.336320 ETH`（100% 队列锁定），旧地址幻影告警持续锁定。

### D. Proof 4：Wave 66 **39 产物 / `48` 键**机会雷达与 FastAPI `6/6` 十重篡改 fail-closed 核验（`e530b648…`）

- 建成 **39 产物 / `48` 键**雷达 `opportunity-radar-wave66-39artifacts-fluid-monitor-20270102`（`radar_report_sha256 = e530b64826ac95de4ea47bacde9b96abc742614d1762b25190c25a2b270d83bc`，摄入 Tick #10 `205047de…` 与第 39 类多块 Fluid+Curve 监控器 `6efe8092…`）：
  - FastAPI **6/6** 路由全部返回 HTTP `200`，准确呈现第 39 类 `prioritize_monolithic_curve_only_first`（`3/3` 同块、`block_span = 328`）与 Tick #10 `sequence_index = 10`；
  - 全部 **10 组篡改**（`39th_raw_unresealed`、`39th_same_block_gt_sample`、`39th_rate_bps_drift`、`39th_lower_median_sign_break`、`39th_auth_unlock`、`39th_manifest_sha`、`39th_null_on_available`、`38th_bribe_1wei_drift`、`37th_pool_disjoint_break`、`36th_manifest_sha`）均触发 **6/6 路由 fail-closed 返回 HTTP `503`（`60/60`）**。

---

## 3. 本地全量与安全验收结果（`31d819d`）

| 验收项目 | 结果 |
| --- | --- |
| `make check`（Rust + Solidity + Ruff + Mypy + Pytest + 前端） | **通过**（Python **`13,079`** 通过 / 21 项沙箱 Unix 套接字跳过 / **138** 子测试、Foundry **286** 合约测试、Rust **150** 测试、前端 **12** 本地模块 0 `innerHTML`，仅保留 10 条既有 `os.fork()` 弃用提示） |
| `make security-check`（`pip-audit` + `bandit --ignore-nosec` + `check_secrets`） | **0 漏洞 / 0 问题**（**397,215 LOC**，`0` `#nosec`）/ 密钥门禁通过 |
| `make contract-security-check`（Slither `--fail-pedantic`） | **0 告警**（115 合约 / 94 检测器） |
| `make live-deployment-check profit-deployment-check` | **通过**（`execution_eligible: false`，`network_calls: 0`） |
| GitHub Actions CI ([`53252835355`](https://github.com/vimday/oasis-agent/actions/runs/53252835355)) | **6/6 首次推送全绿**（`16m54s`；**里程碑：连续 40 个 Wave 27–66 全绿！**） |

---

## 4. 下一步安全推进建议（Wave 67）

1. **隔离原型验证单片 `ekubo_wsteth_curve_2hop`（严格本地 Anvil Osaka 分叉 + EIP-170 实编验证，绝不部署主网、绝不签发广播！）**：基于 Wave 65 `3/3` 多块一致性裁决与 Wave 66 `ready_for_isolated_anvil_prototype`（`1,229 B >= 1,024 B` 安全裕量 + `0xbb890557` 146 B 紧缩格式），在隔离合约原型分支或测试夹具中实测单笔原子交易（消除 `42,000` 固有双交易 Gas + 核验实编运行时字节码 `<= 23,552 B`、Slither `--fail-pedantic` 0 告警、Foundry fuzz + Osaka 分叉端到端 0-wei 对拍），并将标定后的 `495,000` 保守基准或实测单片原子 Gas 回填离线评估器。
2. **将第 40 类 Curve Osaka Gas 实测演练（`oasis.reth-curve-osaka-gas-drill.v1`）与第 41 类预合约 EIP-170 审计（`oasis.reth-curve-adapter-eip170-audit.v1`）接入 Opportunity Radar（`48 -> 50` 键里程碑清单）**，实现“市场深度 → 架构监控 → 实链 Gas → EIP-170 字节码安全门”全链条只读观测闭环。
3. **PR `#34` 双分片 CI 全绿后合入 `origin/main`**，并持续零成本追踪 Saturn-1 解锁倒计时（`0x3fe49eae…` 已进入 `10d 18h` 窗口）。
