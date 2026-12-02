# BSC backrun 经济性：免费层在锚币池上找不到可赚的反向环（只读）

北京时间 2026-11-30。回答"免费 pending 流加本地 Rust 核心，能不能稳定 backrun 赚钱"。用目标 swap 进块后的**真实链上状态**算，不做实时模拟，零模拟误差。不签名、不广播、不发 bundle、不注册，USD 0。

**结论：**
- **在当前可路由的 79 个锚币池上，免费层 backrun 没有机会。** 130 个块里 404 笔 PancakeSwap router swap，在每笔进块后的真实状态上扫了约 162 万个 2–3 跳环，**扣 gas 后为正的环 0 个**，按 0.05 gwei 免费层地板价也是 0 个。
- **绝大多数 swap 根本不经过我们能路由的池。** 404 笔里只有 19 笔（4.7%）碰到了 79 个锚币池（WBNB/USDT/USDC/BTCB/ETH 之间的 Pancake V2/V3、Uniswap V3 池）；其余 385 笔走的是长尾代币池。锚币主池深、被专业 backrunner 同块套平，进块后已无残余价差。
- **所以"免费层够不够赚"的答案是：锚币池不够，机会若存在，在长尾池。** 这和此前块级 shadow 的结论一致，并把原因落到了具体的 swap 流向上。
- **按此结果，现在不值得为 BSC 付费买数据流或接 bundle 通道。** 付费流提升的是覆盖率和延迟，但在这 79 个池上，进块后状态里本来就没有可赚的价差可抢。

## 方法

[probe_bsc_backrun_economics.py](fixtures/probe_bsc_backrun_economics.py) 复用 [块级 shadow 框架](fixtures/run_multichain_block_shadow.py) 的池发现、按块哈希读状态和本地环扫描：

1. 订阅 PublicNode 免费 WebSocket 的 `newPendingTransactions` 和 `newHeads`，只记 pending 哈希首见时间（不逐笔读交易）。
2. 每个新块按哈希读一次整块，取所有发往 5 个 PancakeSwap router 的交易，标记是否先在 pending 流见过。
3. 读该块 receipts，看每笔 swap 的日志碰了哪些已发现的池；在该块哈希上读全部池的进块后状态。
4. 本地 Rust 核心扫 2–3 跳环（锚：WBNB、USDT），gas 按块 base fee + 0.05 gwei tip 计入 net。经过该 swap 所碰池的正环，记为这笔 swap 的 backrun 机会。
5. 对正环再按 max(块 gas 价, 0.05 gwei) 复核，看免费层地板价下是否仍为正。

窗口：300 个块头或 400 笔 swap 先到者；实际在 400 笔处停，覆盖 130 个块（136652707–136652836），其中 115 个块含 router swap。

**"进块后状态"的含义：** 按块哈希读到的是整块执行完的状态，包括同块内别人的 backrun。所以这是"下一块再 backrun 还能剩多少"，是同块机会的保守下界；同块已被套走的价差不计入。

## 结果

| 指标 | 值 |
| --- | ---: |
| router swap 样本 | 404 |
| 碰到可路由池的 swap | 19（4.7%） |
| 扫描的环 | 1,616,440 |
| 扣 gas 后为正的 backrun | **0** |
| 0.05 gwei 地板价下为正 | **0** |
| 先在 pending 流见到的 swap | 96（23.8%） |
| 领先时间 p50／p90 | 117.4／554.9 ms |

- router 分布：Pancake V2 router 282、Smart Router v3 75、V3 Smart Router 35、Universal Router 12。
- 碰到可路由池的 19 笔都只碰 1 个池（单池 swap），进块后都没有留下能闭环的价差。
- 块 gas 价全程为 0.05 gwei（base fee 为 0，加 tip），已等于免费层地板价，所以地板价复核与原结果相同。

## 限制

- **这次在本机运行，不是东京。** 东京实例没有 C 链接器，编不出 Rust 核心的 Linux 库；装 gcc 要写根盘，而根盘只剩 7.9 GB，低于 capture 驱逐底线。经济性只取决于按块哈希读到的确定状态，与运行地点无关，所以结论不受影响。领先时间和 pending 覆盖率（23.8%、117 ms）是本机数据，比东京低；东京的权威值见 [pending 流探针](BSC_PENDING_STREAM_PROBE_20261130.md)（52%、162 ms）。东京临时文件已清空。
- **池子只覆盖 5 个锚币两两组合。** 长尾代币池没有纳入，那里可能有机会，本次没测。
- **gas 模型未在 BSC 上校准**（沿用 Base 执行器估值：基础 80k、CL 每跳 140k、V2 每跳 80k）。真实 gas 若更低，可能有边缘机会被现在的估值滤掉。本次扫描只报扣 gas 后为正的环，没有记录毛利分布，所以无法排除这一点；下次可以用 gas 为 0 再扫一遍，量出毛利上限。
- 130 个块只覆盖约 1.6 分钟，没有覆盖大行情时段。

## 证据与预算

- `summary.json` SHA-256 `36d2c39b0f9b74d8`，原件与 wire 记录在 `reports/research/bsc-backrun-economics-20261130/`，不进 Git。
- 账本 `main` 共 593 次读请求，全部免费公共端点，无 auth、无钱包、未发任何交易或 bundle。USD 0。

## 下一步（需 owner 决定）

1. **把长尾代币池纳入测一次。** 385 笔 swap 走的是长尾池；可以从这些 swap 的 receipts 里动态发现被碰的池（每笔 swap 现场加入），再算 backrun。仍然只读、USD 0。长尾池风险更高（税币、蜜罐、低流动性），即使测出机会也要单独过风控。
   - 已完成（2026-12-02）：零 gas 下长尾池确实出现正环，但未经链上验证可成交，不算已确认机会。见 [长尾池](BSC_BACKRUN_LONGTAIL_20261202.md)。
2. **如果长尾也没有机会，BSC 暂停投入**，付费数据流和 bundle 注册都不做。
3. 需要更长窗口（含行情波动时段）时，再在东京跑；前提是能在不碰根盘的情况下装上链接器。
