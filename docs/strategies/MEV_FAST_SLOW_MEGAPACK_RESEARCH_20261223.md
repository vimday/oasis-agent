# MEV 快慢路径分离、机会生命周期、组合打包与防自竞价架构研究

日期：2026-12-23。研究与工程设计文档；**不构成实盘授权或收益承诺**。所有模块保持
`execution_eligible = false`、`release_permitted = false`。

## 1. 背景与核心问题

基于留存 Base 3,000 块数据（[竞价经济学](../verification/BASE_BID_ECONOMICS_20261129.md)、[进块时延](../verification/BASE_INCLUSION_LATENCY_20261129.md)）与业界 2024–2026 一手研究，单线程、无状态、按原始代币单位排序的套利扫描器存在四个结构性问题：

1. **跨币种单位误排**：旧探针直接比较 WETH（18 位）与 USDC（6 位）原始最小单位整数，在 3,000 块窗口的 8 个多锚高度上触发 3 次赢家倒挂、252 次两两倒挂。
2. **热路径被慢搜索拖慢**：Base Denim（2026-11-05 激活）将出块周期切为原生 **200 ms** 规范块；配合 Early Broadcast（约 `T+120 ms` 抵达），节点在 `T+200 ms` 快照截断前仅有约 **80 ms** 窗口进入 `H+1`。
3. **共享池冲突与条件增量盲区**：36 个正收益高度中有 35 个退化为单一连通分量并共用至少 1 个池（如 `63622325` 的 75 条候选全部共用 `0x4e39…16dd`）；单独回滚的路线在组合中可能因状态推动或 EIP-2929 预热槽摊销产生正边际净收益（见 [ETH 批增量净额](../verification/ETH_BATCH_INCREMENTAL_NET_20261127.md)）。
4. **多通道自我竞价与回滚损耗**：arXiv:2506.01462 显示未协调重复提交者回滚率达 **46.8%**；arXiv:2610.03922 显示 200 ms 竞价下输家回滚耗费竞争总手续费的 **11.4%**，且 Base 要求同 nonce 替换加价 ≥ **10%**（`PriceBump`）。

## 2. 业界主实现与本仓库落地映射

| 业界模式 | 一手依据 | Oasis-Agent P0–P6 实现 |
| :--- | :--- | :--- |
| 统一整数计价锚（Numeraire） | Tycho / CoW 边际池价归一化 | P0: [numeraire.py](../../src/oasis_agent/fastpath/numeraire.py)（全整数交叉相乘比较，利润向下取整、成本向上取整） |
| 存活曲线与期望值调度 | Pandit KM 存活估计、Flashbots #6120、arXiv:2506.14768 / 2610.03922 | P1: [lifecycle_model.py](../../src/oasis_agent/fastpath/lifecycle_model.py)（整数 `ppm` 存活曲线、`EV` 分解与最弱池保守分级） |
| 冲突图连通分量 + MWIS | Flashbots `rbuilder` 读写冲突分组 | P2: [conflict_graph.py](../../src/oasis_agent/fastpath/conflict_graph.py)（并查集 + 分支定界精确 MWIS / >24 贪心兜底） |
| 快慢路径隔离与纪元取消 | Artemis / Reth ExEx / `CancellationToken` | P3: [dual_path_engine.py](../../src/oasis_agent/fastpath/dual_path_engine.py)（无阻塞热路径、1 槽丢旧慢邮箱、协作取消、p50/p95/p99） |
| 有状态组合模拟与 Mega-Packing | Angeris CFMM 路由、EIP-2929 预热槽摊销 | P4/P6: [graph_arb.rs](../../crates/oasis-core/src/graph_arb.rs)、[ffi.rs](../../crates/oasis-core/src/ffi.rs)、[combo_optimizer.py](../../src/oasis_agent/fastpath/combo_optimizer.py) |
| 双向防自竞价与持久预留 | Base 10% 替换规则与顺序 nonce 队列 | P5: [candidate_arbiter.py](../../src/oasis_agent/execution/candidate_arbiter.py)（SQLite `FULL` + SHA-256 + 持久 `HALT` + 对称 EV 抢占） |
| EIP-1153 瞬态存储多闭环执行 | Cancun `TSTORE`/`TLOAD`、直调回调 | [OasisBatchCycleExecutor.sol](../../contracts/src/OasisBatchCycleExecutor.sol) + [batch_bundle.py](../../src/oasis_agent/execution/batch_bundle.py)（含 `BaseValidityPredicate`） |

## 3. 目标数据流

```text
Block / Log State Snapshot (immutable, epoch_id)
        │
        ├──[Fast Lane: non-blocking, pinned core optional, <=40 ms]──► 2-hop / high-churn pools
        │                                                                      │
        └──[Slow Lane: 1-slot drop-oldest mailbox, cancellable]──────► P2 conflict components
                                                                               │
                                                                    P4/P6 Rust stateful combo
                                                                    & EIP-2929 mega-pack (<1 ms)
                                                                               │
                                                                               ▼
                                                           P0 numeraire + P1 lifecycle EV (int ppm)
                                                                               │
                                                                               ▼
                                                       P5 UnifiedCandidateArbiter (symmetric, SQLite)
                                                       - disjoint EOA lanes & nonce lock
                                                       - in-flight SUBMITTED/UNKNOWN anti-self-bid
                                                       - lane + global USD_MICROS + inventory caps
                                                       - RESERVED EV-gated atomic superseding
                                                                               │
                                                                               ▼
                                                       batch_bundle.py → OasisBatchCycleExecutor
                                                       (EIP-1153, EarlyAborted <=65k gas, offline/Anvil)
```

## 4. 关键边界与待解决项

1. **网络位置仍是最大瓶颈**：本机到 Base 端点 RTT 250–300 ms（H+3 vs 对手 H+1），单靠优化计算无法追平两个区块的差距。必须先在美东等低延迟节点重复进块时延实测并确认 `H+1` 可达，再评估任何实盘授权。
2. **数据诚实性**：目前全部证据为历史留存离线回放（USD 0）、Rust/Python 差分验证、Foundry fuzz/invariant 与本地 Cancun Anvil 临时私钥演练。**未读取或使用 `.env` 主网私钥，未发起任何主网 RPC 或广播交易**。
3. **下一步安全验证顺序**：在保持离线/Shadow 状态下，扩大免费公开窗口积累按池分类的真实 `H / H+1` 存活率与竞争到达分布，校验 `EV` 校准误差；只有经独立风控、双源同块模拟与人类范围授权后，才讨论最小额度 canary。
