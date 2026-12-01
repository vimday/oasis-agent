# BSC 免费 pending 交易流：能提前约 160ms 看到行情（只读）

北京时间 2026-11-30。为验证"提前看到行情是否必须付费"，只读测试免费公共端点能否订阅 BSC 的待打包交易流（`newPendingTransactions`），并量我们比交易进块早看到多久。不签名、不广播、不带 auth、不碰钱包，USD 0。

**结论——修正了之前的判断：**
- **免费层能给部分"早看见"，不是完全要付费。** PublicNode 的公共 WebSocket 免费接受 `newPendingTransactions` 订阅。在 20 个块的窗口里，进块交易中有 **52%** 是我们在它进块之前就先看到了，领先时间中位数 **162.6 ms**，p90 **486.9 ms**。
- **这把"看到行情"的时点从块后提前到了块前。** 之前测得"收到块头"要晚 640 ms（见 [免费源对比](BSC_FREE_SOURCE_PROBE_20261130.md)）。pending 流让我们在交易进块前约 162 ms 就看到它，对 backrun 策略是实打实可用的提前量。
- **这条免费早看见目前只有 PublicNode 给。** 48 Club（RPC 和 Puissant）与 BlockRazor 的免费 WebSocket 都拒绝 pending 订阅——它们把 WS 入口留给 bundle 提交，不开公共 mempool 订阅。
- **付费数据流的价值因此变为"提升"而非"从无到有"：** 覆盖率从 52% 提到接近 100%、延迟更低、含模拟后的状态变化。是否值这个钱是后续经济问题。

## 方法

[probe_bsc_pending_stream.py](fixtures/probe_bsc_pending_stream.py) 在东京实例内存盘里跑。对每个有 WebSocket 的免费源：同时订阅 `newPendingTransactions` 和 `newHeads`，记录每个待打包交易哈希的首见时间；每来一个新块，按哈希读一次整块（含全部交易），对其中"曾在 pending 阶段见过"的交易，算领先时间（收到块的时刻减去首见时刻）。只读 `eth_subscribe` 加每块一次 `eth_getBlockByHash`，不发交易、不带 auth。目标 20 个块。

## 结果

| 源 | pending 订阅 | 看到的待打包交易 | 进块交易"先看到"占比 | 领先 p50／p90 | 备注 |
| --- | --- | ---: | ---: | ---: | --- |
| **PublicNode** | 接受 | 2,470 | **52.0%** | **162.6／486.9 ms** | 免费可用 |
| 48 Club RPC | 拒绝 | — | — | — | WS 握手 HTTP 400 |
| 48 Club Puissant | 拒绝 | — | — | — | 方法不存在（`-32601`）；WS 为 bundle 提交而设 |
| BlockRazor | 拒绝 | — | — | — | WS 握手 HTTP 200，不开公共订阅 |

- 52% 的覆盖率意味着约一半进块交易我们没在 pending 阶段看到（可能走了私有通道、或节点没转发给我们、或在我们订阅前就已广播）。付费的内存池流正是卖这块覆盖率和更低延迟。
- 领先时间按"收到新块头的时刻"计。实际可用窗口还要扣掉我们算路由和发 bundle 的时间；从东京发到 builder 只要 4–7 ms（见 [私有通道评估](BSC_PRIVATE_RELAY_EVALUATION_20261130.md)），所以 162 ms 里绝大部分可用。

## 对此前判断的更正

[私有通道评估](BSC_PRIVATE_RELAY_EVALUATION_20261130.md) 说"免费层给'发'的能力，但'提前看块'要付费"。这次更正：免费层通过 PublicNode 的 pending 流，能提供**部分**提前可见（52% 覆盖、提前约 162 ms）。付费数据流是把覆盖率和延迟做得更好，不是提供一个免费完全没有的能力。

## 证据与预算

- 运行 `pending-1796055084`，`summary.json` SHA-256 `abff93e489238cc7`，原件在 `reports/research/bsc-pending-stream-20261130/`，不进 Git。
- 只读 `eth_subscribe` + 每块一次 `eth_getBlockByHash`，未发交易、未带 auth、未碰钱包。RPC 全部免费，USD 0。
- 东京内存盘，未写根盘；拉回本机核对哈希后已删除。

## 下一步（需 owner 决定）

1. **拿这条免费提前量，验证 backrun 的经济性。** 下一步可做的只读实验：用 PublicNode 的 pending 流，对每笔看到的 swap 立即在本地 Rust 核心算 backrun 价差，记录"如果此刻发 bundle 能赚多少（扣 gas、按 0.05 gwei 免费层要求）"。全程只读、不发，USD 0。这能直接回答"免费层够不够赚"。
   - 已完成（同日）：锚币池上扣 gas 后 0 个正环，见 [backrun 经济性](BSC_BACKRUN_ECONOMICS_20261130.md)。
2. **注册免费 token 仍需 owner 操作。** BlockRazor／bloXroute 的 bundle 接入要邮箱注册；但这次发现它们不提供免费 pending 流，所以注册的价值主要在"发 bundle"那一端，而发 bundle 是上线动作，要另行授权。
3. **是否买付费内存池流，留到第 1 步算出经济性之后再定。**
