# rETH Burn / Saturn-1 退出窗口上线就绪核查手册（Go/No-Go Runbook）

- 状态：**工程研发已封板（只读 / 影子 / 本地分叉验证完结）**，当前权限永久保持 `execution_eligible: false`、`release_permitted: false`、`promotion_evaluated: false`、`counts_toward_direct_5bps_gate: false`。
- 封板基线：Wave 67（2027-01-02，详见 [Wave 67 收官验证记录](../verification/WAVE67_FINALE_MONOLITHIC_CURVE_EXECUTOR_RADAR_50KEY_AND_GONOGO_20270102.md)）。
- 关联制度：[项目章程](../PROJECT_CHARTER.md)、[发布边界](LIVE_RELEASE.md)、[托管与密钥模型](../security/CUSTODY_AND_AGENT_KEY_MODEL.md)、[生产控制框架](../governance/PRODUCTION_CONTROL_FRAMEWORK.md)、[事故响应手册](../runbooks/INCIDENT_RESPONSE.md)。

---

## 1. 工程封板基线与合约身份

| 组件 | 封板状态与已验证指标 | 源文件 / 工件 |
| --- | --- | --- |
| 原子执行合约 `OasisAtomicRethBurnExecutor` | 运行字节码 **`22,290 B`**（EIP-170 剩余裕量 **`2,286 B`**，超出 `1,024 B` 安全底线 `+1,262 B`）；创建字节码 **`23,220 B`**（EIP-3860 剩余 `25,932 B`）；`runtime_bytecode_keccak256 = 0x7eb7e0d8d808af88170d4ab2b5c8107968901917a2cbd31e6a6e3eb17bf72d16`；支持 Ekubo 直连、UniV4、双/三池拆分、`wstETH` UniV4 两跳及 **`146 B` `0xbb890557` 单片 `ekubo_wsteth_curve_2hop`**；Slither `--fail-pedantic` **0 告警**（116 合约 / 94 检测器）；Foundry **292** 测通过 | [OasisAtomicRethBurnExecutor.sol](../../contracts/src/OasisAtomicRethBurnExecutor.sol)、[OasisAtomicRethBurnExecutor.t.sol](../../contracts/test/OasisAtomicRethBurnExecutor.t.sol) |
| 单片 `0xbb890557` 实链 Gas 与 0-wei 对拍 | 本地回环 Docker Osaka Anvil 钉死块 `26,762,135` 实测单笔原子耗 **`354,736..387,130 gas`**（中位 `362,239`，标定基准 **`395,000 gas`**），较 Wave 66 独立双交易（`495,000`）立省 **`+100,000..+140,264 gas`**、较原 `470,000` 假设降 **`-75,000 gas`**；Curve / Burn / 净利 / 贿赂全部 **0-wei 对拍**；`wstETH` 授权归 `0` 且合约无残留；`40 ETH` 深度耗尽 fail-closed 零亏损拒绝 | [reth_curve_monolithic_anvil_drill.py](../../src/oasis_agent/fastpath/reth_curve_monolithic_anvil_drill.py)、[run_reth_curve_monolithic_anvil_drill.py](../../scripts/run_reth_curve_monolithic_anvil_drill.py) |
| 多块同块四协议深度与架构监控 | 3 块同采（`26,761,807..26,762,135`，跨 `328` 块，零漂移）：`3/3`（`100%`）命中 `monolithic_curve_only_without_fluid` → **`prioritize_monolithic_curve_only_first`**；标定 `395,000 gas` 回填 Wave 64/65 30 单元排位 **`0/30` 翻转** | [reth_tri_deep_fluid_monitor.py](../../src/oasis_agent/fastpath/reth_tri_deep_fluid_monitor.py)、[run_reth_tri_deep_fluid_monitor.py](../../scripts/run_reth_tri_deep_fluid_monitor.py) |
| 只读机会雷达与控制台 | **`41` 类产物 / `50` 键清单终极闭环**；FastAPI 6 路由与纯 DOM 前端（12 模块 `0 innerHTML`）；任意未重封、不变量漂移或非授权标志解锁均 fail-closed 返回 HTTP `503` 并清空 DOM（Aleph 实测 `12/12` 篡改组 `72/72` HTTP `503`） | [run_opportunity_radar.py](../../scripts/run_opportunity_radar.py)、[routers_radar.py](../../src/oasis_agent/server/routers_radar.py)、[radar.js](../../src/oasis_agent/server/static/radar.js) |
| 全仓库测试与安全门禁 | Python **`13,321`** 测（+138 子测试）、Foundry **292** 测、Rust **150** 测、`pip-audit` **0**、Bandit **402,892 LOC / 0 问题**、`check_secrets` 通过、Slither **0 告警**、双分片 GitHub Actions CI **6/6 全绿（`14m03s`，连续 41 个 Wave 27–67 全绿）** | [.github/workflows/ci.yaml](../../.github/workflows/ci.yaml) |

---

## 2. 架构选型与实测边界决策表

| 市场状态 / 规模区间 | 推荐路由架构 | 依据与边界 |
| --- | --- | --- |
| 日常小额（`< 16 ETH`）且主网直连池有深度 | `executeAtomicBurnEkuboPacked`（`100 B`）或 `executeAtomicBurnEkuboUniV4Split` | 零中间代币跳转，单笔 Gas 最低 |
| 中大额（`1..28 ETH`，`Ekubo ETH/wstETH` 深流动性 `>= 100 wstETH`） | **单片 `0xbb890557` (`146 B`) `ekubo_wsteth_curve_2hop`** | 实链单笔 `354,736..387,130 gas`（标定 `395,000`），0 库存、0 残留授权，Curve `0x2570f1bd…` 当前 `~46 rETH` 储备在 `<= 28 ETH` 区间滑点极低；超过 Curve 深度（如 `40 ETH`）由合约 `InsufficientBurnProceeds` 原子回滚保护 |
| 巨额退出窗口（`56..112 ETH`）且 `Ekubo ETH/wstETH` 保持深流动性 | `3-tx` PBS 防拆包组合（`tx1` Ekubo 直连 + `tx2` UniV4 两跳 + `tx3` 单片 Curve 末笔逆瀑布集中贿赂） | Wave 64 实测 `56 ETH` / `112 ETH` 末笔 `tx3` 贿赂集中度提升 `+213..+252 bps`，4 构块商 `canRevert=[false,false,false]` 零拆包 |
| 极端工况：`Ekubo ETH/wstETH` 频繁触发 tick-cap 悬崖（多块监控器切换至 `prioritize_companion_tx3_fluid_curve_executor`） | 另行立项独立 Companion-Tx3（Fluid Pool #1 `0x0b1a513e…` + Curve）合约 | 保持主执行器 EIP-170 裕量 `2,286 B`，不在主合约硬塞 Fluid 逻辑 |

---

## 3. Saturn-1 退出解锁零成本巡检操作（窗口前 `USD 0` 例行流程）

- 首批大额退出 Megapool `0x3fe49eae720d868e878bc227e3b5edcdedbf46f4` 预计解锁时刻：**`2027-01-12T23:44:23Z`**（截至 Tick #11 块 `26,763,056` / Slot `16,004,234` 剩余 **`10d 16h 17m 12s`**）。
- 建议每 `6` 小时在隔离只读节点上执行一次 7 请求免费巡检（`4` Beacon + `3` EL，`USD 0`），**必须保留 `--resolve-rocket-storage`**：
  ```bash
  uv run python -m scripts.run_reth_saturn_joint_watch \
    --live-joint \
    --resolve-rocket-storage \
    --baseline-exit-unlocks-json <BASELINE_EXITS_JSON> \
    --baseline-calendar-json <BASELINE_CALENDAR_JSON> \
    --prior-joint-watch-json <PRIOR_TICK_JSON> \
    --beacon-ledger-path <BEACON_LEDGER_SQLITE> \
    --el-ledger-path <EL_LEDGER_SQLITE> \
    --evidence-dir <NEW_EVIDENCE_DIR> \
    --output-json <NEW_TICK_JSON> \
    --output-md <NEW_TICK_MD>
  ```
- **关键防误判核验**：
  1. 必须检查 `burnable_collateral_audit.conservation_verified == true` 与 `immediately_burnable_eth_wei`（真实可烧余额），**严禁**将 `deposit_pool_balance_wei`（队列锁定余额，Tick #11 为 `24.336320 ETH`）或旧地址 `0xdd3f50f8…` 幻影余额误判为可烧流动性；
  2. 临近 `T - 24h`（`2027-01-11T23:44:23Z`）时，用 `scripts/run_reth_tri_deep_fluid_monitor.py` 补采最新 3 块同块四协议深度，复核 `Ekubo ETH/wstETH` 与 `Curve 0x2570f1bd…` 最新储备是否仍满足 `prioritize_monolithic_curve_only_first`。

---

## 4. 硬性 Go / No-Go 上线门禁清单（8 项全过方可由人类签核放行）

**以下任一项未通过，一律维持 `NO-GO`（保持影子/只读，严禁部署或广播）：**

| # | 门禁项 | 验收标准 | 当前状态 |
| --- | --- | --- | --- |
| G1 | 独立人类范围授权与资本签核 | 书面明确链、部署账号、运营账号、单笔/日/累计亏损上限、最大 `maxBribeWei` 与有效期（代码合入与测试通过不构成授权） | **待人类签核（阻塞）** |
| G2 | 直连三池静态 **5 bps** 自然成交门禁 | 目标池自然成交样本覆盖满足 `<= 5 bps` 独立验收（此前因目标池自然成交样本不足未通过，本门禁严格未放宽） | **待样本补齐（阻塞）** |
| G3 | 双平面密钥托管与部署隔离 | 部署密钥、Owner/Guardian 多签、Treasury、Revenue Sink、独立签名容器严格隔离，策略进程与 `.env` 零私钥暴露 | **待生产部署核验** |
| G4 | 低延迟节点与 Builder 提交通道实测 | 在目标执行机房完成主网 RPC 与 Flashbots / Titan / Beaverbuild / rsync 真实往返延迟（目标 `< H+1` 进块窗口）与模拟成功率压测 | **待实盘机房压测** |
| G5 | 合约部署与链上身份回读 | 主网部署后独立双源核对 `EXTCODEHASH` == `0x7eb7e0d8…`、构造不可变地址（`RETH_TOKEN`、`EKUBO_CORE`、`UNIV4_POOL_MANAGER`、`TREASURY`、`REVENUE_SINK`）与白名单事件（`setApprovedEkuboTwoHopPool`、`setApprovedCurvePool` 校验 `coins(0)=wstETH`/`coins(1)=rETH`） | **待部署后回读** |
| G6 | 独立准入风控与未明交易冻结 | 独立风控服务强制检验 nonce 预留、待决回执、日/累计回撤与 `STOP`/`HALT` 跨重启锁存；任何提交结果不明立即冻结新单 | **架构已定，待实盘接线** |
| G7 | Gas 与轻库存经济性复核 | 对比当前主网 `baseFee` 下纯原子单片 `395,000 gas` 与轻库存底仓（[OasisInventoryBurnExecutor.sol](../../contracts/src/OasisInventoryBurnExecutor.sol)）净边际；若启用轻库存，须另行批准底仓资本与库存风险限额 | **已完成模型，待窗口决策** |
| G8 | 应急暂停、撤资与事故回滚演练 | 演练 `guardian`/`owner` 调用 `setPaused(true)` 即时熔断、`sweepEthToRevenueSink` 仅进 `REVENUE_SINK`、`emergencyRescueEth`/`emergencyRescueToken` 仅回 `TREASURY`，并落实 [INCIDENT_RESPONSE.md](../runbooks/INCIDENT_RESPONSE.md) | **本地合约测通过，待实盘演练** |

---

## 5. 紧急停机与资金安全操作摘要

1. **即时熔断**：由 `guardian` 或 `owner` 调用 `OasisAtomicRethBurnExecutor.setPaused(true)`（热路径单槽 `_hotConfig` 立即拒绝全部新执行与 `sweep*`）。
2. **禁止自动重发**：若任何主网交易或 Builder bundle 状态不明，**严禁自动重发或手动覆写 nonce**，先双源对账链上回执、余额与日志。
3. **资金安全回撤**：仅在确认无在途交易后，由 `owner` 调用 `emergencyRescueEth` / `emergencyRescueToken`（合约硬编码仅允许转入不可变 `TREASURY`，无任意收款地址入口）。
