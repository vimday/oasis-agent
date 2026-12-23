# 以太坊 L1 MEV 基础设施演进蓝图与下一阶段工程路线图（2026-12-23）

> [!IMPORTANT]
> **提案与研究状态声明**：本文档将业界一线实践（`@mev15_eth`《Ethereum L1 MEV Infrastructure Guide》，2026-10-02）与 `oasis-agent` Waves 1–8 在 Base Denim 与以太坊主网 rETH Burn 上的真实只读/分叉实证综合为工程与基础设施路线图。本文档及全部后续阶段（Phase 2–4）**均为研究与工程提案**，当前系统严格保持 **`execution_eligible: false`**、**`release_permitted: false`**，**不构成任何资金部署、服务器采购、主网签名授权或收益承诺**。

**关联实证与工具索引**：
- Wave 8 贿赂曲线、Ekubo/QuoterV2 成交解码、主网分叉 Gas 对决与 7 天前向采集：[RETH_BURN_BRIBE_EKUBO_FORK_GAS_AND_SHADOW_20261223.md](../verification/RETH_BURN_BRIBE_EKUBO_FORK_GAS_AND_SHADOW_20261223.md)
- Wave 7 280 块利润复算、经验胜率 EV 模型与无缝合并：[RETH_BURN_PROFIT_WIN_MODEL_AND_CAMPAIGN_20261223.md](../verification/RETH_BURN_PROFIT_WIN_MODEL_AND_CAMPAIGN_20261223.md)
- Wave 6 两日主网竞争面板实证：[RETH_BURN_COMPETITION_PANEL_20261223.md](../verification/RETH_BURN_COMPETITION_PANEL_20261223.md)
- Wave 5 轻库存 vs 纯原子 MEV 合约与实测：[RETH_BURN_LIGHT_INVENTORY_MEV_20261223.md](../verification/RETH_BURN_LIGHT_INVENTORY_MEV_20261223.md)
- Wave 4 Aleph 实机执行升级、Base 200 ms 异步双路径与 9 门禁审计：[ALEPH_LIVE_EXECUTION_UPGRADE_20261223.md](../verification/ALEPH_LIVE_EXECUTION_UPGRADE_20261223.md)
- Wave 1–3 P0–P6 架构与 Aleph 硬件基线：[MEV_P0_P6_UPGRADE_20261223.md](../verification/MEV_P0_P6_UPGRADE_20261223.md) · [ALEPH_MEV_REAL_VALIDATION_20261223.md](../verification/ALEPH_MEV_REAL_VALIDATION_20261223.md)
- 可执行纯整数 L1 基础设施就绪审计器：[check_l1_mev_infra_readiness.py](../../scripts/check_l1_mev_infra_readiness.py)

---

## 1. 对 `@mev15_eth` L1 MEV 基础设施指南的批判性综合与主网实证校准

`@mev15_eth`（2026-10-02）提出的以太坊 L1 MEV 基础设施工程准则可以浓缩为五条主线：（1）`Reth minimal (2.5+) + Lighthouse` 轻量化全节点；（2）EU/US-East 裸金属服务器（如 Hetzner AX41 / OVH RISE-S，约 `€60/月`，`>= 1 TB NVMe`、`>= 32 GB RAM`、`>= 4 核`）替代高昂出口流量费的 AWS/GCP；（3）链上使用 `Solidity + Foundry`，而非过度追求 Huff/Vyper；（4）离链热路径使用 `Rust`，避开 Python/JS 解释器开销；（5）在 PBS（Proposer-Builder Separation）按**绝对向构块者支付利润**排序的世界里，策略发现、精准报价与出价/贿赂定价优先于盲目死磕微末 gas 优化。

用我们 Waves 1–8 的主网真实观测与分叉实验逐条检验，可明确划分出**完全被实证印证的共识**与**必须按单笔规模和 `baseFee` 分区修正的边界**。

### 1.1 五项被主网实证 100% 印证的论断

1. **PBS 绝对利润排序与策略/报价/贿赂主导权**：
   - 在 Wave 8 留存的 40 块归档 `N-1` `UniV3 QuoterV2` 含冲击对照（`report_sha256 = 215461bf…`）中，48 笔 rETH burn 的理论现货上界毛利总和为 `3.967 ETH`，经真实多 tick 冲击折减后骤降至 **`1.160 ETH`（−70.8%）**，单笔冲击中位数达 **`159 bps`**（p75 `182 bps`、max `239 bps`）。
   - 在 9 笔精确重叠的 Ekubo 真实成交中，Ekubo 不仅在 **`6/9`（66.7%）** 上价格优于 `UniV3 QuoterV2`（中位省 `+3 bps`、p75 `+8 bps`、max `+21 bps`），还额外节省 **`43k–59k` gas**。换言之，选错路由或错估滑点一次就会损失上百个基点，远大于常规合约写法差异；而 40 笔真实主网 `debug_traceTransaction`（`trace_sha256 = 8a971799…`）进一步表明，轻库存头号对手 `0x3f64` **`20/20`（100%）** 走 `priority_fee = 0` + `block.coinbase` 直接贿赂，胜负本质上是 PBS 构块者净收益拍卖。
2. **`Reth minimal (2.5+) + Lighthouse` 替代第三方免费/限额 RPC**：
   - Wave 6–7 在 Aleph 采集以太坊主网数据时完整撞上了公共 RPC 的天花板：PublicNode 7 天历史日志直接返回 **`HTTP 403`**（需个人 token）；dRPC 免费层单次 `eth_getLogs` 严格限制 **`100` 块**（7 天需约 `504` 次请求）；LlamaRPC 从 Aleph 直接连接超时。自托管 `Reth minimal (2.5+) + Lighthouse` 仅占用约 `250–300 GB` 磁盘即可提供本地零配额、零速率限制的 IPC 状态访问、`eth_callBundle`/`eth_simulateV1` 与实时 mempool 流。
3. **EU/US-East 裸金属（Hetzner AX41 / OVH RISE-S `~€60/月`）碾压 AWS 云主机与本地 WSL2**：
   - 在 Aleph（WSL2，i7-13700 12C/24T，约 `23 GiB` RAM，约 `731 GiB` 空闲）上实测，到 `mainnet.base.org` 的公网 HTTP RTT 高达 **`810.6 ms`**（`sepolia.base.org` `909.7 ms`，Wave 3 公共端点 `780–940 ms`），约为 Base Denim 原生 `200 ms` 出块周期的 **4×**，导致原子 DEX backrun 落入 `H+3+`（留存 `w3000` 显示 `95.5%` 机会在下一块末已失效）。
   - 相比之下，以太坊 L1 出块周期为 `12 s` 且出块节点与主流 PBS 构块者（Titan、Beaverbuild、Flashbots）高度聚集于欧洲（法兰克福等）与美东机房；每月约 `€60` 的裸金属不限流量节点既避免 AWS/GCP 在持续 P2P 同步与 mempool 转发下产生高额 egress 流量账单，也能将构块者 TCP RTT 压入 **`< 50 ms`** 区间。
4. **Solidity + Foundry 胜过 Huff / Vyper**：
   - Wave 5 与 Wave 8 已验证：仅靠原生 Solidity（位打包单槽 `_hotConfig`、EIP-1153 瞬态重入锁、EIP-2930 11 项/35 槽 Access List、零持久 `SSTORE` 极速入口 `executeInventoryBurnExact`）加 Foundry 主网分叉验证与 Slither 静态审计，我们把 `OasisInventoryBurnExecutor` 在真实主网分叉区块 `26,676,034` 的 1d 实测 gas 从 `253,516` 压至 **`201,968` gas**（省 `51,548` / **−20.3%**），同时保持 **Slither 109 合约全级别 0 告警（含 INFO）** 与完整的两区托管不变量，无须承担手写 Huff 的审计与维护灾难。
5. **Rust 离链热路径胜过 Python / JS**：
   - Wave 1–3 在 Aleph x86_64 实测的 50 轮 Rust/Python 零误差基准证明：驻留零拷贝 Rust FFI 端到端 `p50 = 716–755 µs`（内核 `591–599 µs`），较 Python 参考实现（`p50 = 4,910–6,219 µs`、`p99 = 6,874–11,255 µs`）提速 **`6.5×–8.7×`（p50）** 与 **`12.8×`（p99）**，且保持 `0 wei` 逐比特一致。

### 1.2 实证对原指南的关键修正：何时 25k–35k Gas 优势直接决定胜负？

`@mev15_eth` 强调“不要把时间花在微末 gas golf 上”，这在**大单套利或低 `baseFee` 窗口**完全成立，但我们合并 `15,442` 连续区块（`678` 笔 burn、`111` 张回执，Run 0003 后已推进至 `15,776` 块 / `686` 笔 burn / `119` 张回执）、`40` 笔调用树 trace 与 `27` 笔精确单场 Ekubo 成交的数据揭示了一个**清晰的结构性例外**：

| 维度 | 实测主网证据（Waves 6–8） | 对策略与基础设施的定量含义 |
| --- | --- | --- |
| 纯原子微利内卷度 | `27` 笔精确匹配单场原子成交（`e7c1dd94…`）：真实成交价差 p50 **`136 bps`**，但 **gas 占真实毛利中位数高达 `98.87%`（p75 `99.97%`）**；`< 0.01 rETH`（n=12）中位毛利 `0.000101 ETH`，扣 gas 后净剩仅 **`0.00000128 ETH`** | 纯原子在微利小单上已逼近零边际利润，**根本无法承受高 `baseFee` 下额外 `25k–35k` gas 的固定底噪** |
| 轻库存 vs 原子 Gas 差 | 主网 `1d` 实测：`0x3f64` 中位 **`193,686` gas**；我方带全套两区托管的 `executeInventoryBurnExact` 主网分叉实测 **`201,968` gas**；最快 Ekubo 原子 **`227,000` gas**（原子中位数 `342,091`） | 我方轻库存路径相对最快纯原子仍有 **`25,032` gas** 净优势（`0x3f64` 为 `33,314` gas），`baseFee` 越高该优势折算成的出价领先额线性放大 |
| 次高出价塌陷效应（贿赂压缩） | 40 笔 `debug_traceTransaction`（`8a971799…`）：`0x3f64` 支付给构块者的费率随 `baseFee` 升高**单调腰斩**——`0–0.05 Gwei` **`119 bps`** → `0.05–0.1 Gwei` `109 bps` → `0.1–0.2 Gwei` `93 bps` → `0.2–0.4 Gwei` **`55 bps`**（`0.000043 ETH`）；反观 `atomic_like` 全档 p50 高达 **`131 bps`** | **核心发现**：当单笔 `< 0.1 rETH` 且 `baseFee >= 0.2 Gwei` 时，`25k–35k` gas 优势先击穿纯原子对手的盈亏平衡线，使其次高出价塌陷；轻库存不仅提高胜率，还把构块者分成从 `119 bps` 压至 `55 bps` |
| 控制规模后的胜率跃升 | 两日面板（`9eb2ead2…`，652 笔 burn）：`< 0.01 rETH` 档 `0x3f64` 胜率随 `baseFee` 从 `31.2%`（`0.05–0.1`）→ `47.5%`（`0.1–0.2`）→ **`72.0%`（`0.2–0.4`）** → **`100%`（`>= 0.4 Gwei`）**；`0.01–0.1 rETH` 档升至 `38.6%` / `60.0%`；而 **`>= 1 rETH` 档轻库存胜率为 `0%`（18/18 全归纯原子）** | 策略必须分域：**`< 0.1 rETH` + `baseFee >= 0.2 Gwei` 走轻库存**；**`>= 0.1 rETH` 或低 `baseFee` 走纯原子 Ekubo/UniV4**（大单胜负完全由多 venue 深度报价决定） |

**综合结论**：在 L1 上，我们既要遵循 `@mev15_eth` 的基础设施纪律（自托管 `Reth minimal 2.5+ + Lighthouse`、EU/US-East 裸金属、Solidity+Foundry、Rust 热路径、PBS 绝对利润排序），又要保留我们通过真实数据发现的**双模护城河**——用低 gas 轻库存路径吃透高 `baseFee` 微利段的贿赂压缩红利（`119 bps -> 55 bps`），用低滑点 Ekubo/UniV4 纯原子路径承接低 `baseFee` 与大单机会。

---

## 2. `oasis-agent` 现状 vs 目标 L1 MEV 生产栈差距矩阵

| 架构层级 | `oasis-agent` 当前现状（截至 Wave 8） | 目标 L1 MEV 生产栈（`@mev15_eth` + 实证双模） | 核心差距与优先级 |
| --- | --- | --- | --- |
| **1. EL / CL 节点层** | 依赖免费第三方 HTTP/WS RPC（dRPC 100 块日志上限、PublicNode 403、LlamaRPC 超时），通过 SQLite `RpcBudget` 账本严控请求数 | 自托管裸金属 **`Reth minimal (2.5+) + Lighthouse`**（约 `250–300 GB`），本地 Unix IPC / 内存态状态读取、实时 mempool 流与零限额归档/近头追踪 | **P0 关键瓶颈**：消除第三方限流、`200–810 ms` RTT 与采样缺口 |
| **2. 硬件与网络位置** | Aleph（`Oasis`）：i7-13700 12C/24T、**`23 GiB` WSL2 RAM**（低于 `32 GiB` 门槛）、`731 GiB` 空闲、虚拟化 WSL2 内核、公网 RTT `810.6 ms` | EU（法兰克福等）或 US-East 裸金属（**Hetzner AX41 / OVH RISE-S `~€60/月`**）：`>= 6C/12T`、`>= 64 GB RAM`、`>= 1 TB NVMe`、原生 Linux、不限流量，至构块者 TCP RTT `< 50 ms` | **P0 关键瓶颈**：Aleph 定位为研究/影子/Anvil 分叉机；生产节点必须迁移裸金属 |
| **3. 链上执行合约** | Solidity + Foundry 已达高水准：`OasisInventoryBurnExecutor.sol`（`executeInventoryBurnExact` 主网分叉 **`201,968` gas**，位打包 `_hotConfig` + EIP-2930 AL + 两区托管 + `1 wei` 哨兵 + 0 Slither 告警）；`OasisBatchCycleExecutor.sol`（EIP-1153 `231,304` gas、`EarlyAborted` `58,718` gas） | 保留两区托管与 0 Slither 告警前提下，补齐 Ekubo 与 UniV4 直接 `ETH/rETH`（`0xc1acf514…`、`0xe8cd99d0…`）原子执行适配及 PBS `coinbase` 动态出价接口 | **P1 已领先**：轻库存仅比无守卫 `0x3f64` 高 `8,282` gas（安全托管成本可接受），需补齐纯原子直连路由 |
| **4. 离链热路径（Rust vs Python）** | `crates/oasis-core` 已落地 `graph_arb.rs`、`pool_math.rs`、`ffi.rs`（`6.5×–12.8×` 加速、0 wei 差异）；但 rETH burn 监控、报价解码与贿赂 EV 计算仍以 Python 3.15 为主 | 将 rETH burn 机会评估、Ekubo/UniV4 精确报价、经验贿赂-胜率 EV 决策下沉至编译态 Rust `reth_burn.rs` FFI，并在自托管节点直接对接本地 `revm` / Reth IPC | **P1 正在补齐**：Phase 1 完成 Rust FFI 校验，Phase 2–3 接入 Reth IPC |
| **5. 模拟与 PBS Bundle 管道** | 已跑通 Docker Cancun Anvil 主网分叉对决与离线回执重建；尚无自托管 Reth `eth_callBundle` / `eth_callMany` / `eth_simulateV1` 实时多构块者提交与对账闭环 | 本地零 RTT `eth_callBundle` + `revm` 状态预演，支持向 Titan（`rpc.titanbuilder.xyz`）、Beaverbuild（`rpc.beaverbuild.org`）、Flashbots（`relay.flashbots.net`）并行模拟与私有流封装 | **P1 正在补齐**：Phase 1 先完成分叉 Bundle 演练，Phase 2–3 接真 Reth |
| **6. 策略与实证模型** | 已建成 `burn_competition.py`、`burn_win_model.py`（95% Wilson LCB）、`burn_bribe_model.py`（40 笔实测 trace）、`inventory_regime.py` 与 `reth_shadow_monitor.py`；实时影子尚未接通 UniV4 直接 `ETH/rETH` 池与 Ekubo 链上实时报价，高 `baseFee` 样本仍待 7 天采集扩容 | 融合 7 天+ 连续面板与 14 天自托管影子标定的**双模联合 EV 引擎**：真实含冲击多 venue 报价 × 经验贿赂曲线 × 95% Wilson 下界胜率 × 补库/资金占用 carry | **P1 持续校准**：用真实 OOS 数据替代现货上界近似 |
| **7. 托管、风控与隔离架构** | 已有 `ProfitSigningAuthorityServer`（`AF_UNIX` 独立隔离、SIGKILL 持久防重放）、双区 `REVENUE_SINK`/`TREASURY` 不可变合约、9 门禁审计（裸 Aleph `0/9`，Docker Hub 访问超时且缺 `docker compose` v2）；无主网私钥或实盘授权 | 裸金属容器隔离 + 独立冷热双区 EOA + Owner Gate 9 显式范围签署 + 双 `STOP` 开关 + 独立双源模拟 + 逐笔回执与余额 `0 wei` 自动对账 | **P0 不可妥协红线**：未完成 9/9 门禁与 Owner 授权前严禁接入任何私钥 |

### 基础设施量化自检工具（`scripts/check_l1_mev_infra_readiness.py`）

为将“机器是否适合运行 `Reth minimal 2.5+ + Lighthouse`”从主观经验固化为可审计证据，本仓库新增纯整数审计器 [check_l1_mev_infra_readiness.py](../../scripts/check_l1_mev_infra_readiness.py)（输出 `schema: "oasis.l1-mev-infra-readiness.v1"`、全整数指标、`report_sha256`、`execution_eligible: false`、`release_permitted: false`）：

- **6 项硬门禁**：`cpu_cores`（`>= 4` 核）、`memory_mib`（`>= 32,768 MiB` 即 `32 GiB`，Aleph 的 `23 GiB` 精确触发 `UPGRADE_REQUIRED`）、`storage_free_gib`（`>= 300 GiB` 为 `PASS_MINIMAL`，`>= 1,024 GiB` 为 `PASS_RECOMMENDED`，介于两者触发 `WARN_BELOW_1TB`）、`native_linux_kernel`（检测 `/proc/version` 或内核版本中的 `microsoft`/`wsl`，Aleph 精确触发 `WARN_WSL2_RESEARCH_ONLY`）、`toolchain`（固定参数检查 `rustc`、`cargo`、`forge`、`docker`、`reth >= 2.5`、`lighthouse`）、`builder_rtt`（仅当显式传入 `--probe-network` 时对 Titan/Beaverbuild/Flashbots 与 dRPC/PublicNode 执行单次只读 TCP+TLS 握手测时，按 `< 50,000 µs` / `< 150,000 µs` / `>= 150,000 µs` 分级）。
- **只读运行示例**：

```bash
# 100% 离线宿主机审计（零网络请求）
.venv/bin/python -m scripts.check_l1_mev_infra_readiness \
  --out reports/research/l1-infra-readiness-offline.json

# 含只读 TCP+TLS 构块者 RTT 探针（单主机 1 次握手，无 HTTP/签名/认证头，超时上限 5s）
.venv/bin/python -m scripts.check_l1_mev_infra_readiness \
  --probe-network \
  --out reports/research/l1-infra-readiness-net.json
```

---

## 3. 四阶段工程与基础设施演进路线图（含 Go / No-Go 量化门禁）

```mermaid
flowchart LR
    P1["Phase 1: Aleph 7天采集与核心收口 (USD 0, 离线/只读)"] --> G1{"Gate 1: 7天无缺口面板 + Rust FFI 0-wei + 分叉演练"}
    G1 -- "通过 + Owner 批准机房预算" --> P2["Phase 2: EU/US-East 裸金属 + Reth 2.5+ / Lighthouse (~EUR 60/月)"]
    G1 -- "未通过" --> R1["继续在 Aleph 补样或出具拒绝报告"]
    P2 --> G2{"Gate 2: 基础设施审计 6/6 + 72h 零漏块 + RTT < 50ms"}
    G2 -- "通过" --> P3["Phase 3: 自托管 Reth 14天双模 Shadow + eth_callBundle 校准"]
    G2 -- "未通过" --> R2["排查节点同步/网络拓扑, 暂停晋升"]
    P3 --> G3{"Gate 3: 14天 OOS 95% LCB 净超额 > 0 + 0-wei 残差"}
    G3 -- "通过 + Owner 资金与签名授权" --> P4["Phase 4: 有界主网 Canary (提案, 双区托管 + 9/9 门禁)"]
    G3 -- "未通过" --> R3["归档拒绝记录, 不放宽阈值"]
```

### Phase 1：立即可执行（USD 0，在 Aleph — 未来 7 天）

- **状态**：当前活跃研究阶段（零私钥、零签名、零新增费用，`execution_eligible: false`）。
- **具体工程交付**：
  1. **跑完 Aleph 正在执行的 7 天有界只读 rETH burn 前向采集**：维持 `PID 1833893`（`reports/research/reth-burn-campaign-7d-drpc-20261223/`，每 `7,200 s` 一轮、`--max-runs 84`、`--campaign-max-requests 3500` 硬上限、USD 0；Run 0003 后累计 `51 / 3,500` 请求，无缝覆盖 `15,776` 块 / `686` 笔 burn / `119` 张回执），结束后使用 `merge_reth_burn_panels.py` 全量校验原始字节哈希并无缝合并。
  2. **加密高 `baseFee`（`>= 0.2 Gwei`）尖峰期的调用树贿赂与 Ekubo/UniV4 成交取证**：重点对 7 天窗口内出现的 `baseFee >= 0.2 Gwei`（尤其是 `>= 0.4 Gwei`）burn 补采 `debug_traceTransaction`，验证 `119 bps -> 55 bps` 贿赂压缩曲线在更长周期与更多竞争者下的稳健性；将 UniV4 直接 `ETH/rETH` 池（`0xc1acf514…`、`0xe8cd99d0…`）与 Ekubo 真实定价接入 `reth_shadow_monitor.py`。
  3. **校验编译态 Rust `reth_burn.rs` FFI + 经验贿赂-胜率联合 EV 模型 + PBS 分叉 Bundle 演练**：完成 Rust/Python 逐 `wei` 零差异核验，将实测分档贿赂曲线与 95% Wilson 下界胜率接入统一 EV 决策器，并在本地 Docker Cancun Anvil 分叉上跑通含 `coinbase` 支付校验的 PBS Bundle 模拟演练。
  4. **留存宿主机基线审计证据**：在 Aleph 运行 `scripts/check_l1_mev_infra_readiness.py`（离线 + 可选 `--probe-network`），记录 `UPGRADE_REQUIRED` / `WARN_WSL2_RESEARCH_ONLY` 及基线 RTT，作为 Phase 2 采购选型的客观依据。
- **Phase 1 → Phase 2 Go / No-Go 量化门禁**：
  - [ ] 7 天合并面板 `gaps == []`，原始字节 SHA-256 100% 通过校验，有效观测 `>= 1,500` 笔 burn，且 `baseFee >= 0.2 Gwei` 区间累计实测 `debug_traceTransaction` `>= 30` 笔（含 `>= 10` 笔轻库存对照）；
  - [ ] Ekubo + UniV4 直接 `ETH/rETH`（`0xc1acf514…`/`0xe8cd99d0…`）实时报价偏差相对回执真实成交中位绝对误差 `<= 5 bps`；
  - [ ] Rust `reth_burn.rs` FFI 与 Python 参考实现差分 `0 wei`，本地分叉 PBS Bundle 演练余额与 `coinbase` 对账残差 `0 wei`；
  - [ ] 合并后的离线反事实回放显示：在扣除真实冲击报价、实测贿赂与补库 carry 后，双模策略在样本外子窗口仍具正期望净收益（否则直接终止晋升、出具拒绝报告，不花一分钱买服务器）。

### Phase 2：专用 L1 基础设施建设（`~€60/月`，提案 — 须 Owner 显式基础设施预算批准）

- **状态**：提案阶段（涉及月度租机费用，须 Owner 明确审批；仍无资金/签名权限，`execution_eligible: false`、`release_permitted: false`）。
- **具体工程交付**：
  1. **采购 EU（优先法兰克福/赫尔辛基）或 US-East 裸金属节点**：目标配置为 **Hetzner AX41 或 OVH RISE-S** 级别（`>= 6C/12T`、`>= 64 GB RAM`、`>= 1 TB NVMe`、原生 Linux 6.x、不限公网流量，月费约 `€60`），坚决避开 AWS/GCP 的按 GB 出口流量费陷阱与虚拟化磁盘抖动。
  2. **同步 `Reth minimal (2.5+) + Lighthouse`**：采用 Reth 2.5+ 最小化历史裁剪模式搭配 Lighthouse 共识客户端，初始落盘约 `250–300 GB`（预留 `>= 700 GB` 空间应对状态增长、影子日志与研究产物），并通过第二独立外部 RPC 定期交叉校验权威块头哈希与链 ID。
  3. **启用本地零 RTT 模拟与 mempool 数据面**：仅在回环/Unix Domain Socket（`IPC`）开放 `eth_callBundle`、`eth_callMany`、`eth_simulateV1` 与 pending/mempool 订阅流，对接本地 `revm` 状态读取；彻底消除第三方 RPC 的 `100` 块日志上限、`HTTP 403`、免费配额耗尽以及 `200–760+ ms` TTFB。
  4. **固化容器与网络隔离底座**：在裸金属宿主机安装标准 `docker compose` v2（解决 Aleph 上 `make profit-deployment-check` 缺插件与 Docker Hub 超时问题），严格限制端口仅绑定 `127.0.0.1` / `AF_UNIX`。
- **Phase 2 → Phase 3 Go / No-Go 量化门禁**：
  - [ ] 在目标裸金属宿主机运行 `scripts/check_l1_mev_infra_readiness.py --probe-network` 输出 **`PRODUCTION_INFRA_READY`**（6/6 门禁全过：`cpu_cores >= 4`、`memory_mib >= 32,768`、`storage_free_gib >= 1,024`、`native_linux_kernel == PASS`、`toolchain == PASS` 含 `reth >= 2.5` + `lighthouse`、`builder_rtt == PASS_COLOCATED` 即至 Titan/Beaverbuild/Flashbots TCP RTT 中位数 **`< 50,000 µs`** 且 `3/3` 可达）；
  - [ ] `Reth + Lighthouse` 连续稳定同步 **`>= 72` 小时**，漏块率 `0%`，独立第二数据源块头交叉核验 `0` 分歧；
  - [ ] 本地 IPC `eth_callBundle` 单次模拟延迟 `p99 <= 50 ms`（`50,000 µs`），宿主机无任何私钥文件与 `.env` 秘密注入。

### Phase 3：自托管 Reth 上的 Shadow → Simulation 校准（14 天连续只读纸面交易，提案）

- **状态**：提案阶段（零签名、零主网广播、`execution_eligible: false`、`release_permitted: false`）。
- **具体工程交付**：
  1. **14 天连续 `Reth` mempool + `eth_callBundle` + 多构块者影子纸面交易**：实时订阅新区块、pending minipool `distributeBalance` / Rocket Pool 队列与 DEX 流动性事件，对每个触发机会并行执行本地 `eth_callBundle` 精确状态模拟与多构块者（Titan / Beaverbuild / Flashbots）同块赢家反事实对照。
  2. **正式验证双模联合策略（Dual-Mode Strategy）**：
     - **模式 (a) 纯原子 Ekubo / UniV4 直接路径**：用于 **`>= 0.1 rETH`** 大单或低 `baseFee`（`< 0.2 Gwei`）窗口，零长期库存敞口，由实时多 venue 含冲击路由在 Ekubo / UniV4（`0xc1acf514…`、`0xe8cd99d0…`）/ UniV3 间择优；
     - **模式 (b) 轻库存 `OasisInventoryBurnExecutor.executeInventoryBurnExact`**：实测 **`201,968` gas**，内置两区托管与 `1 wei` 哨兵，专攻 **`< 0.1 rETH`** 微利小单且 **`baseFee >= 0.2 Gwei`** 窗口，叠加低 `baseFee`（`<= 0.10 Gwei`）异步批次补库账本，完整计入资金占用成本与库存滞留风险。
  3. **未触碰样本外（Untouched OOS）全成本归因**：在严格隔离校准期与评估期的前提下，将每一笔纸面决策归因为：真实可执行价差 − gas 成本 − 实测构块者贿赂（反事实对比同块真实赢家支付） − 模拟失败/回滚/未上链惩罚 − 补库滑点与库存 carry，并同窗口对照（i）被动持有 ETH/rETH、（ii）仅纯原子单模、（iii）仅轻库存单模三条基准线。
- **Phase 3 → Phase 4 Go / No-Go 量化门禁**：
  - [ ] 连续 **`14` 天**自托管运行完整留存原始证据字节与哈希，账本与余额虚拟对账残差严格为 **`0 wei`**，无未解释数据缺口；
  - [ ] 未触碰 OOS 窗口内，有效模拟成交样本数 `>= 100` 笔，扣除全部显性/隐性成本后的 **95% 下界（LCB）净超额收益 `> 0`**，且同时跑赢被动持有与单一模式基准；
  - [ ] 模拟利润与同块实际链上状态落地误差 `p95 <= 5 bps`，无因非 `ETH/rETH` 池误读、单位错位或陈旧状态引发的错误报价；
  - [ ] 压力情景（rETH 折价突然收窄至 `< 20 bps`、连续 `48h` `baseFee > 5 Gwei` 导致无法低价补库、2 块重组 reorg、单构块者断连）下的最大回撤与尾部损失均严格低于预设风险预算；
  - [ ] 若任一门槛未达标，严格按项目宪章出具**拒绝报告**，禁止事后放宽阈值或挑拣最佳子窗口。

### Phase 4：有界主网 Canary（提案 — 须 Owner 显式资金与签名授权）

- **状态**：远期提案（**当前严禁执行**；必须先完成 Phase 1–3 全部书面核验、9/9 发布就绪门禁与 Owner 显式授权）。
- **核心安全与托管设计**：
  1. **严格隔离的签名授权服务**：部署独立进程/容器运行的 `ProfitSigningAuthorityServer`（仅通过 `AF_UNIX` 通信），将策略提案、独立风控准入、交易构造与签名广播彻底隔离；保留 SIGKILL 重启后的 `STOP`/`HALT`、nonce 预留与未决回执持久化，对任何状态不明的提交永不自动重发。
  2. **独立全新 EOA 与不可变两区合约托管**：由 Owner 本机独立生成专用 Hot Operator EOA 与 Cold Admin/Treasury（绝不复用旧 Base LP 钱包或个人主地址），以 `CREATE2` 部署并锁定 `extcodehash` 的两区 `OasisInventoryBurnExecutor`（`REVENUE_SINK` 与 `TREASURY` 均设为 `immutable`，合约层强制贿赂不得侵蚀本金、`1 wei` 哨兵常驻、默认严格 minipool 白名单）。
  3. **硬资金与损失上限**：默认严格遵循项目宪章批准基线（**USD 500 总额度**、**USD 200 日亏上限**、**USD 500 累计亏上限**、**1,800 s 喂价过期上限**）；考虑到以太坊 L1 轻库存若需持有约 `0.2–1.0 rETH` 级最小工作周转金，任何突破默认 USD 500 基线的额度调整均须另行提交独立风险评估与 Owner 书面范围签署（Gate 9）。
  4. **双 `STOP` 停机与逐笔 0-wei 对账**：部署宿主机与签名器双 `STOP` 文件开关；每笔广播前执行独立双源精确交易模拟与字节级 envelope 比对，落地后自动完成链上回执与余额 `0 wei` 残差核验；出现任意未决残差、字节码变化、reorg 或超限立即自动 `HALT` 并安全平仓。
- **Phase 4 启动前置 Go / No-Go 门禁**：
  - [ ] Phase 3 14 天 OOS 正式通过报告已归档且经独立内部代码/合约复核；
  - [ ] `scripts/check_profit_engine_readiness.py`（及对应 L1 扩展门禁）**`9/9` 全绿**，`verify_profit_docker_confinement.py` 与双源独立模拟校验通过；
  - [ ] Owner 显式签署 Gate 9 范围授权清单（限定链 ID `1`、合约地址与 `codehash`、资金与亏损硬上限、有效期与撤销流程）；
  - [ ] 完成至少一次主网分叉上的全链路 **HALT → SIGKILL 重启拒签 → 安全回收库存至 `TREASURY`** 演练且残差为 `0 wei`。

---

## 4. 关键风险披露与治理不变量

1. **市场结构与竞争衰减风险**：当前观察到的 `83–136 bps` rETH 折价与 `0x3f64` 在 `0.2–0.4 Gwei` 下 `55 bps` 的构块者分成高度依赖市场阶段；一旦 Rocket Pool 赎回机制变更、折价结构性收窄或更多轻库存对手进场，边际净收益可能迅速归零甚至转负。**本项目从不承诺任何正收益。**
2. **轻库存逆向选择与资金滞留风险**：高 `baseFee` 下虽可低价赢得小单，但若随后持续高 `baseFee` 或 rETH/ETH 汇率剧烈波动，低价异步补库假设可能失效，库存 mark-to-market 损失可能吞噬前期微利。必须通过严格库存上限、时间止损与 Phase 3 压力测试定量约束。
3. **节点与构块者操作风险**：自托管 `Reth + Lighthouse` 存在客户端升级分叉、磁盘 I/O 退化、本地状态落后与私有 bundle 遭构块者丢弃/审查风险；因此任何决定性风控与头块核验均须引入第二独立数据源交叉验证，并在数据陈旧或分叉时 fail-closed 停机。
4. **不可逾越的安全红线**：任何阶段均严禁将私钥、助记词、含密钥 `.env`、认证头或原始已签交易带入 Git、日志或研究脚本；代码合并、测试通过或基础设施审计返回 `PRODUCTION_INFRA_READY` **绝不等于**资金或签名授权。
