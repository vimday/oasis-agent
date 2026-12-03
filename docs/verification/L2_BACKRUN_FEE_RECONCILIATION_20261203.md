# Base 和 Arbitrum 免费报价复核

北京时间 2026-12-03。基础提交 `202c6de`。本轮使用保留数据和免费公共 RPC 做只读诊断，费用为 USD 0。诊断样本用于归因和核对，尚无独立的净收益评估窗口。

## Base 历史偏差来自费率输入

- **Aerodrome V2。** 工厂的 `getFee(pool, false)` 返回基点。原扫描器把 `30` 作为 ppm 输入，将 0.30% 算成 0.003%。同块读取、换算为 `3,000 ppm` 后，两个旧样本合计 28 个 V2 跳都与保留的模拟输出一致。12 月 2 日最大的候选从模型毛利 `+0.170744 USDC` 修正为 `−0.503427 USDC`。固定其他输入重扫后，零 gas 正值从 383 次降至 51 次，去重后从 15 条降至 2 条。最高毛利为 `0.000649 USDC`，计入当时的 L2 gas 模型后为正的路线为零。[Aerodrome Pool 合约](https://github.com/aerodrome-finance/contracts/blob/main/contracts/Pool.sol)
- **Aerodrome Slipstream。** 原扫描器把 tick spacing 档位的默认费率用于每个池。在 Base 块 `65189068` 的历史首选路线，池费实测为 `2,500 ppm`，模型曾使用 `500 ppm`。独立 Quoter 的两跳输出与历史 CycleSim 一致。整环毛利为 `−0.001678672098746576 WETH`。旧记录表格中的 `−5.04 WETH` 混用了单位，约 5.04 指当时估计的 USD 值。其余 Slipstream 历史误差可以用成交输出反推的费率解释，反推值只用于诊断。[Slipstream 合约部署与源码](https://github.com/aerodrome-finance/slipstream)
- **Uniswap V3。** 两份历史样本已有 39 个可对账跳逐单位一致。更早发现的最小单位误差已由 bitmap 分步修正覆盖。[Bitmap 分步证据](BASE_SLIPSTREAM_BITMAP_STEPS_20261129.md)

本记录修正两份旧报告的报价归因。旧模型输出和模拟结果保留，修正后的判断以本记录为准。[12 月 2 日报告](BACKRUN_TRADABILITY_BASE_ARB_20261202.md) · [12 月 3 日报告](BACKRUN_TRADABILITY_BASE_CL_20261203.md)

## 新样本与交叉验证

扫描器把 Aerodrome V2 的工厂费率和 Slipstream 的 `fee()` 放进同一块哈希的状态读取。候选保留每跳费率和整数输出。复核按工厂和池验证 Quoter，用每跳的实际输出作为下一跳输入，记录合约代码摘要和原始请求。Aerodrome V2 复核调用池的 `getAmountOut`。其原生扫描仍采用通用恒积公式，小额时可能有手续费取整差异。

| 免费诊断 | Base | Arbitrum One |
| --- | ---: | ---: |
| PublicNode 已取样头数 | 7 | 6 |
| 完成状态扫描的活跃块 | 1 | 1 |
| 零 gas 正值次数 | 19 | 17 |
| 估算 L2 gas 后仍为正 | 0 | 0 |
| 终止原因 | 状态读超时 | 历史状态请求收到 HTTP 403 |

Base 块 `65604101` 的前四条候选经 dRPC 独立重报，12 跳都与本地模型逐单位一致。最高毛利路线另做了状态覆盖整环模拟。它的输入为 `1.757620 USDC`，输出为 `1.758567 USDC`，毛利为 `0.000947 USDC`。三跳执行段测得 `388,272 gas`。块实际基础费约 `0.0120 gwei`，该路线按扫描器气量的盈亏平衡价约 `0.0012 gwei`。Base 另收 L1 安全费。Arbitrum 的 dRPC 历史状态请求返回 `Unknown state`，这份样本的独立报价缺失。[Base 费用规范](https://docs.base.org/specifications/transactions/network-fees)

## 免费研究方法

参考 Uniswap AlphaRouter，先用本地模型筛选，再对少量候选做规范块哈希固定的逐跳报价。Quoter 的结果用于核对池定价。整环模拟用余额差核对实际收到的数量，覆盖代币行为。Base Denim 的 200ms 块与 Arbitrum 的出块节奏不同，跨链比较按实际时间和 Swap 数归一。区块末状态的报价不能确定目标交易后的即时状态，验证同块 backrun 需要按交易序号重放。[AlphaRouter](https://github.com/Uniswap/smart-order-router/blob/main/src/routers/alpha-router/alpha-router.ts) · [EIP-1898](https://eips.ethereum.org/EIPS/eip-1898) · [Base Denim](https://docs.base.org/upgrades/denim/overview)

补充实验从工厂确认的锚币池直接读 Swap 日志，避免依赖路由器名单和逐块下载交易。Arbitrum 官方免费 RPC 在块 `529811327` 至 `529811518` 的 49 秒窗口内，返回 38 个活跃块、73 笔交易和 74 条 Swap 日志。23 次请求完成覆盖和 3 个按间距选取的活跃块末状态扫描。这 3 个块共发现 3 次零 gas 正值，两条去重候选都未覆盖估算 L2 gas。使用同一个官方端点在 `529811328` 调用 Uniswap V2 Router02 和 V3 QuoterV2，两条路线的 5 跳都与修正后的模型逐单位一致。Base 官方端点在第一次日志查询返回 HTTP 429，本窗口覆盖未知。两条链的状态扫描只覆盖锚币池，Arbitrum 的 Camelot V2 池计入日志覆盖，其方向费率和稳定曲线未纳入报价模型。[Arbitrum 官方端点](https://docs.arbitrum.io/arbitrum-essentials/reference/node-providers) · [Base 官方端点](https://docs.base.org/get-started/connect-to-base) · [Uniswap V2 部署](https://developers.uniswap.org/docs/protocols/v2/deployments)

后续免费样本应覆盖普通与高活动窗口。每个窗口保留命中与未覆盖块数、候选毛利、完整费用和后续块的变化。Arbitrum 按该链的 L1 数据费规则评估，使用总 `eth_estimateGas` 时避免重复计入 L1 费用。[Arbitrum gas 估算](https://docs.arbitrum.io/arbitrum-essentials/how-to-estimate-gas)

## 本地证据

原始记录在 `reports/research/l2-backrun-fees-20261203-*`。`replay` 目录保留脚本、日志及从原采集与模拟目录分别恢复的 12 月 3 日原始文件。各在线阶段保留该阶段原始账本，共记 154 次免费 HTTP 请求，含失败请求。历史重核 `65189068` 的完整哈希为 `0xee462b58f175779561e74e4bc3f55303d191d5572182b276231d1c257379810c`，新复核 `65604101` 的完整哈希为 `0xf884212d3c822976bf369333f4d6d3b33a06c36eaa3b1403c740755299bfea07`。

| 本地证据 | SHA-256 前 16 位 |
| --- | --- |
| Base 和 Arbitrum 新扫描汇总 | `6fb6e9a3166d54ab` / `c256da6c74dd5ee2` |
| 历史与新 Base Quoter 汇总 | `8c9ee016302f14f6` / `98c897b8da6495a6` |
| Arbitrum Quoter 部分汇总 | `d6f8809e1dcdfcd2` |
| Base 整环模拟 | `2ca662d41cc8af4e` |
| Base 和 Arbitrum 官方日志汇总 | `b8c5c0ca8418d3d4` / `13dde76465537833` |
| Arbitrum 官方合约报价汇总 | `280d004842d5f05e` |
| 原始 12 月 3 日扫描 wire | `ecdcb74bbcdc7c7d` |

## 检查结果

- 费率回归和 Base 报价单测通过。回归覆盖同块费率取值、费率随状态变化和无效 ABI 返回。
- `make check` 退出 0，Python 6,900 项、138 个子测试及合约 132 项通过。`make security-check` 和 `make contract-security-check` 均退出 0。
- 五个 Python 探针的 Ruff、编译检查、文档本地链接检查和 `git diff --check` 通过。完整检查日志在 `reports/research/l2-backrun-fees-20261203-replay/checks`。
