# rETH Burn 逐笔利润复算、经验胜率 EV 模型与前向采集验证（2026-12-23）

本记录核验 Wave 7 的三项交付：（1）基于两日竞争面板的层次经验胜率模型与期望净收益（EV）决策引擎；（2）基于归档 `eth_call` 的 280 区块真实逐笔现货上界利润复算；（3）7 天有界前向采集器、无缝面板合并器及其在 Aleph 上的以太坊主网只读实测。全程零私钥、零签名、零主网广播、USD 0，全部产物标记 `execution_eligible: false`、`release_permitted: false`。

## 1. 提交与交付物

| 提交 | 内容 |
| --- | --- |
| `431e6bb` | `src/oasis_agent/fastpath/burn_win_model.py`、`scripts/apply_reth_burn_win_model.py`、`tests/unit/test_burn_win_model.py`：纯整数层次收缩胜率模型（`cell -> base_fee_band -> size_bucket -> global`，外扩 95% Wilson 置信区间）与 `decide_with_win_model`（`EV = P_win * net_profit - (1 - P_win) * revert_cost - opportunity_cost`，轻库存默认采用 95% Wilson 下界）。 |
| `82d3f57` | `scripts/reconstruct_reth_burn_profit.py`、`tests/unit/test_reconstruct_reth_burn_profit.py`：账本限额只读归档 `eth_call` 重建器。每个分层抽样块 `N` 在 `N - 1` 通过 Multicall3 `aggregate3` 读取 `rETH.getExchangeRate()` 与两个 UniV3 rETH/WETH 池（`0x553e…f823` 100 pips、`0xa4e0…9613` 500 pips）的 `token0`/`token1`/`fee`/`slot0`/`liquidity`，保留原始 RPC 字节及哈希。 |
| `9ff100c` | `scripts/collect_reth_burn_panel.py`（新增 `--from-block`/`--to-block`）、`scripts/run_reth_burn_forward_campaign.py`（7 天有界前向采集，原账本 `campaign.sqlite3` 预留、单次故障续跑、二次故障停机、`STOP` 文件与信号安全退出）、`scripts/merge_reth_burn_panels.py`（严格 JSON、证据字节逐一重算 SHA-256、禁重叠与默认禁缺口合并）及 3 份单测。 |

## 2. 280 区块真实利润复算（Aleph，免费 dRPC）

- 产物：`reports/research/reth-burn-profit-2d-drpc-20261223/profit.json`（已回传本机同路径），`profit_sha256 = 385ea10feb51f1b898dc2188512ca0e0cdd155c77843567cd75c47d46862a3cb`。
- 预算与状态：原 SQLite `RpcBudget` 账本使用 **`281 / 300`** 次免费请求，USD 0，`fault: null`，覆盖 **`280 / 280`** 个分层抽样区块、**`292`** 笔 burn（`117` 笔 `inventory_like`、`175` 笔 `atomic_like`，其中 `100` 笔有实采回执 gas：`21` 轻库存 + `79` 原子）。

### 2.1 关键流动性分层审计（现货上界边界）

| UniV3 rETH/WETH 池 | 费率 | 流动性状态（280 块） | 现货折价上界（min / p50 / max） | 说明 |
| --- | ---: | --- | ---: | --- |
| `0x553e9c49…f823` | 100 pips | 深流动性（`L = 3.242e22`，`27` 块：`26,684,964–26,690,308`） | `83 / 83 / 83 bps` | 真实深 tick 现货参考 |
| `0x553e9c49…f823` | 100 pips | 薄流动性（`L <= 1.86e19`，min `2.34e14`，`253` 块） | `138 / 293 / 294 bps` | 陈旧薄 tick，大单穿 tick 冲击大 |
| `0xa4e0faa5…9613` | 500 pips | 恒定 `L = 3.755e19`（`280` 块） | `94 / 137 / 176 bps` | 次优常规参考 |

> **诚实边界**：`reconstruct_reth_burn_profit.py` 明确按 `spot_upper_bound`（忽略价格冲击）计算购入成本下界，因此 `gross_spread_upper_wei` 是理论毛利上界。由于 `0x553e` 在 `253/280` 个区块处于薄 tick，不可将 `293 bps` 误认为大单（`>= 1 rETH`）的可执行深度；深 tick 的 **`83 bps`** 更适合作为保守实测价差基准。

### 2.2 按类别与回执的复算摘要

| 类别 | 笔数 | 价差上界 p50（p10–p90） | 毛上界 p50 | 回执 gas p50（n） | 税前净上界 p50 | 净上界 <= 0 比例 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `inventory_like`（`0x3f64`） | 117 | `149 bps`（`146–294`） | `0.000208 ETH` | `0.000033 ETH`（21） | `0.000173 ETH` | **`0 / 21`（0.0%）** |
| `atomic_like` | 175 | `293 bps`（`139–293`） | `0.000894 ETH` | `0.000117 ETH`（79） | `0.000624 ETH` | **`6 / 79`（7.6%）** |

- `atomic_like` 的 6 笔负净上界样本（区块 `26676449`、`26685245`、`26689864`、`26690190`、`26690191`、`26690192`）均因高优先费 gas（`0.00010–0.00145 ETH`）超过小单现货毛上界（要么通过非 UniV3 聚合路径获得更好成交价，要么 PGA 竞价过头亏损）。`inventory_like` 全程 `priority_fee == 0`，无一笔仅因 gas 亏损。
- 已追踪样本 `0x5909c368…eb0b`（区块 `26,676,035`，`0x3f64`，`0.006026 rETH -> 0.007100 ETH`，`baseFee = 0.0601 Gwei`）：`gross_upper = 0.000208178 ETH`、`gas_cost = 0.000011644 ETH`、`coinbase_transfer = 0.000091675 ETH`（占赎回 ETH `129 bps`）、扣贿赂与 gas 后上界余量 `0.000104859 ETH`。

## 3. 经验胜率 EV 模型决策网格

使用面板回执标定的 `1d` gas（`inventory = 193,686`，`atomic = 342,091`）与轻库存 95% Wilson 下界，在两日面板（`9eb2ead2…`）及 Aleph 合并面板（`200c291e…`）上均执行了两组价差情景：

1. **紧锚定微利压测（`40 bps`）**：
   - 两日面板：`reports/research/reth-burn-panel-2d-drpc-20261223/win_model_40bps.json`（`report_sha256 = ad9a3d56…`）；合并面板：`win_model_40bps.json`（`report_sha256 = 3b64ab47…`）。
   - `0.0066 rETH`：`0.05 Gwei` 选 `pure_atomic`；**`0.10 Gwei` 切换为 `light_inventory`**（`inv_ev = +4.18e11 wei` vs `atomic_ev = -1.63e12 wei`）；`>= 0.20 Gwei` 转为 `reject`（低于最低净利/基差压力阈值）。
   - `0.05 rETH`：`0.05–0.30 Gwei` 选 `pure_atomic`；**`0.45–0.60 Gwei` 切换为 `light_inventory`**（`0.60 Gwei` 下 `inv_ev = +4.59e12` vs `atomic_ev = +2.07e12 wei`，EV 为纯原子的 `2.2x`）。
   - `0.25 rETH` 与 `20.37 rETH`：全 `baseFee` 区间维持 `pure_atomic`（样本中轻库存对大单胜率为 0% 且超库容）。
2. **深流动性实测价差（`83 bps`）**：
   - 两日面板：`reports/research/reth-burn-panel-2d-drpc-20261223/win_model_83bps.json`（`report_sha256 = 2be46fd3…`）；合并面板：`win_model_83bps.json`（`report_sha256 = bf2b51a6…`）。
   - 在保守 95% Wilson 下界约束下，`0.0066 rETH`（`0.05–0.10 Gwei`）与 `0.05 rETH`（`0.05–0.60 Gwei`）维持 `pure_atomic`（其中 `0.0066 rETH / 0.10 Gwei` 已接近打平：`inv_ev = 2.36e12` vs `atomic_ev = 2.39e12 wei`），表明较高价差与保守下界收缩可避免过早锁定本金。

## 4. Aleph 前向采集 `--once` 与无缝合并实测

在 Aleph（Linux x86_64，`~/funspace/oasis-agent`）同步至 `9ff100c` 后执行只读主网验证：

1. **前向首跑（`--once`）**：目录 `reports/research/reth-burn-campaign-7d-drpc-20261223/`，自 `26,690,312` 无缝衔接两日面板尾块 `26,690,311`。
   - 产出 `runs/0001-26690312-26690545/panel.json`：`from_block = 26,690,312`、`to_block = 26,690,545`（`head_block = 26,690,557`，12 确认），捕获 `6` 笔 burn（`0x3f64` 赢 `2/6`）、`6` 张回执，消耗 **`11`** 次免费请求（`campaign.sqlite3` 预留 `40 / 3,500`，USD 0），`fault: null`，`panel_sha256 = 6f2fc45758201f94f14bfbdb0cd51d23e287081bd9298bb0913e40b838b9f36c`。
2. **无缝合并与重算**：`scripts/merge_reth_burn_panels.py` 合并两日面板（`251` 请求）与首跑（`11` 请求），通过全部原始 RPC 请求/响应字节 SHA-256 核验：
   - 产物：`reports/research/reth-burn-campaign-7d-drpc-20261223/merged-smoke/panel.json` + `merge_manifest.json`
   - 范围：`26,675,912–26,690,545`（`14,634` 连续区块，**`gaps: []`**，`658` 笔 burn，`96` 张回执，`262` 次免费请求，`fault: null`，`merged_panel_sha256 = 200c291e30b56791ed0d4306f86e345108304263fa2846f849df82aca139edb6`）。
   - `analyze_reth_burn_panel.py` 输出 `competition.json`（`report_sha256 = c4ab49dd19154673b487fafbde226e8096586919871d48c47506db32a4659cb4`，`0x3f64` 208/658 = `31.61%`，`1d` 轻库存回执扩至 15 张）及上述合并面板两份 `win_model` 报告。

### 继续 7 天只读前向采集（需操作员按需启动）

```bash
cd ~/funspace/oasis-agent && PYTHONPATH=$PWD/src:$PWD .venv/bin/python -m scripts.run_reth_burn_forward_campaign \
  --campaign-dir reports/research/reth-burn-campaign-7d-drpc-20261223 \
  --rpc-url https://eth.drpc.org \
  --interval-s 7200 --max-runs 84 --logs-chunk-blocks 100 \
  --max-receipts-per-run 15 --max-requests-per-run 40 \
  --campaign-max-requests 3500 --confirmations 12 --min-interval-ms 150
# 随时干净停止：
touch ~/funspace/oasis-agent/reports/research/reth-burn-campaign-7d-drpc-20261223/STOP
```

## 5. 工程门禁与剩余边界

- **本机全量门禁**：`make check`（`compileall`、`ruff check`、`ruff format --check` 1,065 文件、`mypy src` 417 文件、`pytest` **`7,365 passed, 138 subtests passed`**、Foundry 21 套件 `142 passed` + 2 套件 `22 passed`）、`make security-check`（`bandit` 扫描 `171,499` 行 0 Medium / 0 High、`scripts.check_secrets` 通过）、`git diff --check` 全部退出 0。
- **Aleph 回归**：Wave 7 专项 5 个测试文件 **`101 passed`**，退出 0。
- **尚未覆盖**：现货重建未计跨 tick 滑点与非 UniV3（Balancer/Curve/UniV4）深度；`coinbase` 贿赂仅有 1 笔 trace 实测；多日外推仍待完成 7 天前向采集与完整多 venue 报价复核。当前无实盘或主网签名授权。
