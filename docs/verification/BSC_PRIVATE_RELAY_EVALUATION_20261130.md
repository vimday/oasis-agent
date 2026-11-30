# BSC 免费私有打包通道评估（只读调研）

北京时间 2026-11-30。按 owner 要求，只读评估 BSC 上三家私有打包通道的免费接入方式和延迟，**不发 bundle、不发任何交易**。发 bundle 属于上线动作，需另行授权，不在本次范围。本次只做两件事：读三家公开文档确认接入细节，从东京实例对各端点发只读 `eth_chainId` 量延迟。RPC 全部免费，USD 0。

**结论：**
- **三家在 BSC 上都有真正免费、无需付费的 bundle 接入。** 48 Club Puissant 的免费层连注册都不需要；BlockRazor 和 bloXroute 需要注册拿一个 Authorization token，但 bundle 提交本身不收费。
- **但"0 gas 价进块"是付费特权。** bloXroute 文档明确写：低于 0.05 gwei（含 0 gwei）的 bundle 只有 Enterprise 及以上付费套餐能提交。这**解答了此前的悬案**——BSC 实测里那个用 0 gas 价一次吃掉整条价差的 `0xb585639f`，走的就是这类付费/高级通道，不是公开拍卖能比的。免费层必须满足平均 0.05 gwei。
- **延迟不是问题。** 从东京实例访问这些 builder 端点，往返只有 3.8–6.9 ms，比普通公共节点（PublicNode 17.8 ms）还快，因为它们在亚洲有边缘接入点。瓶颈仍然是"提前看到行情"，而不是"发得慢"。
- **提前看块仍要花钱。** 三家的区块流/内存池流/低延迟数据（能让我们比公共节点早看到块和待打包交易）都是付费的。免费层只给"发"的能力，不给"早看到"的能力。

## 延迟实测

[probe_bsc_relay_latency.py](fixtures/probe_bsc_relay_latency.py) 在东京实例内存盘里跑，对每个端点发 8 次只读 `eth_chainId`，只量网络往返，绝不发 bundle 或交易，不带任何 auth 头或钱包。

| 端点 | 用途 | 可达 | 返回 chainId | 往返 p50／最小 |
| --- | --- | --- | --- | ---: |
| `puissant-builder.48.club` | 48 Club Puissant builder（`eth_sendBundle`） | 公开可读 | 0x38 | 3.8／3.1 ms |
| `bsc.blockrazor.xyz` | BlockRazor BSC 通用 RPC（`eth_sendMevBundle`） | 公开可读 | 0x38 | 4.6／3.9 ms |
| `bsc.rpc.blxrbdn.com` | bloXroute BSC protect RPC | 公开可读 | 0x38 | 6.9／5.8 ms |
| `api.blxrbdn.com` | bloXroute Cloud API（`blxr_submit_bundle`） | 可达，需鉴权（符合预期） | — | 4.8／4.0 ms |
| `rpc.48.club` | 48 Club 公共 RPC | 公开可读 | 0x38 | 16.5／11.0 ms |

- bloXroute Cloud API 不带 Authorization 头时返回鉴权错误，这是预期的；往返 4.8 ms 说明网络路径通，只差一个注册 token。
- 对比上一份 [免费源对比](BSC_FREE_SOURCE_PROBE_20261130.md)：PublicNode 往返 17.8 ms。builder 端点都更快。

## 三家接入对比（均据各自公开文档，2026-11-30）

### 48 Club Puissant
- **提交端点：** `https://puissant-builder.48.club/`（也有 `wss://`）。
- **方法：** `eth_sendBundle`（v2），另有 `eth_sendPrivateTransaction` 等私有交易方法。
- **免费层：** Unsigned Guest 免注册、免签名即可用，限额 50 条在途/失败交易每 9 秒、每 bundle 5 笔。持有 48SoulPoint 可提额（Entry ≥48 SP 到 Platinum ≥710 SP），但接入本身不需要。
- **排序：** `(非公开池交易的 gas 费 × 0.9) + 直接转给 Builder Control EOA 的 BNB`。直接转账权重更高。
- **省 simulate 的能力：** Auction Transaction Feed（`newPendingAuctions`，WebSocket 订阅）直接推送目标交易触发的日志和状态变化，搜索者据此判断 backrun 机会，无需自己 simulate。提交 bundle 时带 `backrunTarget`，服务器自动把目标交易拼到 bundle 前面。但这个 feed 要 48 SP 才能订阅（带状态的要 710 SP）。

### BlockRazor
- **提交端点：** `https://bsc.blockrazor.xyz`。
- **方法：** `eth_sendMevBundle`（也支持 `eth_sendRawTransaction`、`eth_sendBundle`）。
- **免费层：** 注册拿 Auth Token 后，RPC 模式的 `eth_sendRawTransaction` 和 `eth_sendBundle` 在 BSC 上免费、文档未标限额。bundle 最多 50 笔。
- **gas 要求：** bundle 内非公开池交易的平均 gas 价 ≥ 0.05 gwei。
- **付费部分：** Block Stream（提前看块）、低延迟 Transaction Sending 模式、BEF 边缘网络属付费（BSC+ETH 套餐约 $1250/月）。

### bloXroute
- **提交端点：** `https://api.blxrbdn.com`（HTTPS，也有 `wss://api.blxrbdn.com/ws`）。
- **方法：** `blxr_submit_bundle`，参数 `blockchain_network: "BSC-Mainnet"`。
- **免费层：** 所有账号都含"跨全链的交易提交接入"，用账户门户里的 Authorization 头。免费层默认每 bundle ≤ 2 笔，更多要买 Bundle Size Add-on。
- **一点对多：** `mev_builders` 字段可一次把 bundle 分发给多个 builder（`all`、`48club`、`blockrazor`、`jetbldr`、`nodereal`），即一个接入点覆盖多家。
- **0 gwei 是付费特权：** 文档明确——低于 0.05 gwei（含 0 gwei）的 bundle 仅 Enterprise 及以上可提交。动态费用走合约 `0x6374Ca2da5646C73Eb444aB99780495d61035f9b`，排序公式 `(非公开交易 gas 费 × 0.9) + 动态费用`。

## 这次回答了什么、还差什么

- **回答了 BSC 那个 0 gas 对手怎么进块的悬案**：那是付费/高级账户的特权，免费层做不到。见 [四条链影子记录](MULTICHAIN_BLOCK_SHADOW_TOKYO_20261129.md) 下一步第 1 条。
- **延迟不是瓶颈**：发送路径只有几毫秒。真正缺的还是"提前看到行情"，而那在三家都要付费。
- **仍未测**：实际发 bundle 的进块率、免费层在 0.05 gwei 下能不能抢赢付费 0 gwei 的对手。这要真发 bundle，属于上线动作，需 owner 授权，本次没做。

## 证据与预算

- 延迟运行 `relay-1796054574`，`summary.json` SHA-256 `505691af4f16af19`，原件在 `reports/research/bsc-relay-latency-20261130/`，不进 Git。
- 全程只读 `eth_chainId`，未发任何 bundle 或交易，未用任何 auth 头或钱包。RPC 全部免费，USD 0。
- 运行在东京内存盘，未写根盘；拉回本机核对哈希后已删除。
- 文档内容读自各家 2026-11-30 的公开文档（48 Club docs.48.club、BlockRazor docs.blockrazor.io、bloXroute docs.bloxroute.com）。

## 下一步（需 owner 决定）

1. **要不要注册免费 token。** BlockRazor 和 bloXroute 的免费 bundle 接入需要注册一个账号拿 Authorization token。注册本身不花钱，但要 owner 同意用邮箱注册第三方服务。48 Club Unsigned Guest 连注册都不用。
2. **先只读看 Auction Feed 值不值。** 48 Club 的 Auction Feed 能省掉 simulate 这一步，但要 48 SoulPoint 才能订阅——需评估拿 SP 的成本。
3. **真发 bundle 前仍需单独授权。** 上面都属于研究/接入准备；一旦真的签名并提交 bundle，就是上线动作，要按释放检查单单独授权，并给钱包补 BNB。
