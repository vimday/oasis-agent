# BSC 免费数据源对比：瓶颈是"看到块晚"，不是"读得慢"

北京时间 2026-11-30。按 owner 要求，用免费数据源测 BSC，只读、不花钱，仍在研究阶段。这次把"读一次状态要 670–800 ms"这件事拆开量，纠正了 [四条链影子记录](MULTICHAIN_BLOCK_SHADOW_TOKYO_20261129.md) 下一步第 3 条的前提。

**结论：**
- **慢的不是读取，是收到块头的延迟。** 从东京到 PublicNode 的网络往返只有 17.8 ms，按哈希单读一个块只要 22 ms。但从块盖好时间戳，到公共节点把块头推给我们，中位数要 **640 ms**。之前记的 670–800 ms 实际上几乎全是这段推送延迟，不是 RPC 读取慢。
- **换免费源解决不了。** 测了 6 个免费端点，能订阅 `newHeads` 的只有 PublicNode（640 ms）和 dRPC（806 ms，且 WebSocket 会断）。其余要么只有 HTTP 不能订阅，要么要注册或 API key，要么被路由到远区。PublicNode 已是免费里最好的。
- **要早看到块只有两条非免费的路。** 自己做 P2P peer（自建节点，直接从网络收块），或专门的低延迟/MEV 服务（BlockRazor、bloXroute 等，需注册，部分有免费档）。两者都超出"研究阶段不花钱"的范围，留给 owner 决定。

## 方法

[probe_bsc_free_sources.py](fixtures/probe_bsc_free_sources.py) 在东京实例的内存盘里跑（最小环境，只装 httpx 和 websockets，不用 Rust 核心）。对每个有 WebSocket 的源：订阅 `newHeads`，对每个块头记录两件事——块头比块时间戳晚到多少（`head_delay_ms`），以及在同一个源的 HTTP 端点上按这个哈希读整块要多久（`hash_read_ms`）。另对每个源发 10 次 `eth_chainId` 量原始往返。每个源目标 80 个块头。全部免费公共端点，USD 0。

## 结果

| 源 | 原始往返 p50 | 收到块头延迟 p50／p90 | 按哈希读块 p50 | 已服务 | 状态 |
| --- | ---: | ---: | ---: | --- | --- |
| **PublicNode** | 17.8 ms | **640／985 ms** | 22.3 ms | 50/80 | 免费里最好 |
| dRPC | 16.2 ms | 806／1,333 ms | 20.5 ms | 30/61 | WebSocket 中途被对端关闭 |
| BNB Chain 官方 dataseed | 11.5 ms | — | — | — | 只有 HTTP，不支持 `newHeads` 订阅 |
| BlockRazor | 7.3 ms | — | — | — | WebSocket 返回 HTTP 200 拒绝，需注册 |
| NodeReal MegaNode | 11.4 ms | — | — | — | WebSocket 返回 HTTP 401，需 API key |
| 1RPC | 524 ms | — | — | — | 被路由到远区，往返太高 |

- BSC 现在约 0.75 秒一个块。640 ms 的收块延迟意味着收到块头时，这个槽已经过去约 85%，只剩约 110 ms 去算和发。
- `served_by_hash` 不满，是因为块头推送后、按哈希能读到之前有个窗口；这段也计入了"看到块晚"的代价，不影响读取本身的 22 ms。

## 对此前记录的更正

[四条链影子记录](MULTICHAIN_BLOCK_SHADOW_TOKYO_20261129.md) 把 BSC 读状态的 669–806 ms 归因为"公共节点的读取往返"，下一步第 3 条据此说"自建或付费节点能把读状态从 670–800 ms 降到几十毫秒"。这次测量表明：读取往返本身只有 17–22 ms，那 670–800 ms 几乎全是收到块头的延迟。自建节点仍然有用，但用处是**更早收到块**（当 P2P peer），不是"把读取变快"。

## 证据与预算

- 运行 `bsc-src-1796052537`，`summary.json` SHA-256 `80aca06d908864a3`，原件在 `reports/research/bsc-free-source-probe-20261130/`，不进 Git。
- 全部发往免费公共端点，USD 0，未动用任何付费预算或账本配额。
- 运行在东京内存盘 `/dev/shm/oasisp`，峰值约 157 MB，未写根盘；拉回本机并核对哈希后已删除。

## 下一步（都需 owner 决定，研究阶段不花钱先不做）

1. **BSC 要赢，关键在"早看到块 + 私有进块"，不在换免费源。** 对应图里 Cua 的打法：离出块近、提前看到行情、把算好的金额直接发。
2. **免费的私有打包通道值得单独评估。** 48 Club Puissant、BlockRazor、bloXroute 在 BSC 上有免费档，是 Ethereum Flashbots 的免费平替；但都要注册，且"发 bundle"属于上线动作，需另行授权。
3. **自建 BSC 节点需要单独机器。** 东京磁盘装不下。
