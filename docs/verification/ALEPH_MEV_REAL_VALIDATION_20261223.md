# Aleph Linux x86_64 真实硬件与 Base Denim 实时 Shadow 核验

日期：2026-12-23。在 Aleph（`Oasis`，`Linux-6.18.58.1-microsoft-standard-WSL2-x86_64-with-glibc2.39`，Intel i7-13700 12C/24T，RTX 4070 Ti）上拉取精确提交完成 CPython 3.15.2 锁定环境部署、Rust `liboasis_core.so` 编译、MEV 全量单测、真实 Linux CPU 绑核压力测试及两轮免费只读 Base 主网 200 ms Denim 实时 Shadow 窗口。**未传输 `.env` 或任何私钥，零签名、零广播、RPC 支出 USD 0，`execution_eligible = false`、`release_permitted = false`。**

关联文档：[MEV_P0_P6_UPGRADE_20261223.md](MEV_P0_P6_UPGRADE_20261223.md) · [MEV_FAST_SLOW_MEGAPACK_RESEARCH_20261223.md](../strategies/MEV_FAST_SLOW_MEGAPACK_RESEARCH_20261223.md)

## 1. 环境与基线门禁（Aleph，提交 `a652087` / `4f6e998`）

- Python：`CPython 3.15.2`（`uv sync --frozen --all-extras --python 3.15`，95 个锁定包 5.57 s 安装完成）
- Native Rust：`cargo build --manifest-path crates/Cargo.toml --release --locked` 生成 `crates/target/release/liboasis_core.so`（1.7 MB）
- `make rust-check`：**exit 0**（41 passed, 0 failed, 0 warnings，**9.67 s**；macOS 为 19.25 s）
- Linux MEV `pytest`（10 个测试文件）：**49 passed, 5 skipped**（1.40 s；5 个 skip 为未拷入 Aleph 的 `w3000` 大体积探针摘要离线测试）

## 2. Test A：真实 Linux CPU 绑核压力测试与 FFI 差分基准

运行 `scripts/run_aleph_mev_validation.py --hardware-stress --blocks 200 --iterations 50`（SHA-256：`9d5497543cec8ad25f3c61149dc26f17f5513256b9d127e36d77aed6df2e5dec`）：

- **真实 Linux 绑核生效**：`cpu_pinning_supported = true`，`affinity_after_pin_0 = [0]`，`cpu_count = 24`。
- **200 块快慢路径隔离压测**：

| 模式 | 快路径 `min / p50 / p95 / p99 / max` (µs) | 快超时丢弃 | 慢完成 | 慢取消（过期） | 慢丢弃（被覆盖） | 慢晋升覆盖快 | 拦截重复竞价 |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| 绑核 `core 0` | `59 / 67 / 93 / 143 / 157` | 0 | 1 | 141 | 58 | 1 | 199 |
| 未绑核 | `61 / 68 / 83 / 104 / 164` | 0 | 1 | 133 | 66 | 1 | 199 |

- **50 轮 Linux x86_64 Rust/Python 零误差基准**（`resident_batch_zero_wei_parity = true`、`combo_zero_wei_parity = true`）：

| 路径 | `min / p50 / p95 / p99 / max` (µs) |
| :--- | :--- |
| Rust 驻留零拷贝 FFI 端到端 | `720 / 755 / 835 / 880 / 880` |
| Rust 驻留零拷贝内核 | `585 / 599 / 632 / 665 / 665` |
| Rust 无状态 FFI 端到端 | `709 / 745 / 801 / 823 / 823` |
| Rust 无状态内核 | `562 / 577 / 604 / 660 / 660` |
| Python 参考实现 | `4,770 / 4,910 / 5,213 / 11,255 / 11,255` |

（5 池小夹具下驻留与无状态序列化开销相近，Rust 整体较 Python 提速 **6.5×（p50）/ 12.8×（p99）**。）

## 3. Test B：Base Denim 200 ms 主网免费实时 Shadow 窗口（201 池，USD 0）

### 首轮 v1（已保留原件，`a652087`，`exit 1`）
- 摘要 SHA-256：`1270eb77d0bdab19a58d2ee1dbe4b42ff30388ad4a845041c6cf82eff7f9afd8`
- `frames.jsonl` SHA-256：`d15a05230ed134f71fb451d1d7649665775dec2a5fa3570165e23fc0d91dbcf3`
- 区块范围：`73,846,385`–`73,846,627`（240 确认块），`229 cl_swap` / `69 cl_mint` / `183 cl_burn`
- `mainnet.base.org` 独立对账：**8/8 全部 0 差异**（201 池）
- 201 池快扫（绑核 0）：`min 140 µs` / **`p50 255 µs`** / `p95 18.54 ms` / **`p99 20.61 ms`** / `max 22.27 ms`
- **真实正候选触发**：`p0_candidates_valued = 1`、`p2_components_total = 1`、`pga_quotes_count = 1`、`arbiter_accepted = 1`，随后在编码阶段暴露出 `run_aleph_mev_validation.py` 参数名笔误（`validity_predicate` → `validity`），按 fail-closed 停止并保留原件。已于 `4f6e998` 修复并补齐回归单测。
- 账本预留（USD 0）：`ws: 3`、`seed: 6`、`fee: 30`、`audit: 8`（共 47 次免费请求）

### 正式 v2（干净完成，`4f6e998`，`exit 0`）
- 摘要 SHA-256：`93f30f295a5c1ed5ab56246ff303d3793137c3cc6e0422ae8d21079cf36ec30e`
- `frames.jsonl` SHA-256：`8db099d7e6ba0909d138421dbb9f48f31a0e758454486bc6b7da015ee9a2d85e`
- 区块范围：`73,846,942`–`73,847,241`（300 头，**297 确认块**，`fault: null`），`461 cl_swap` / `262 cl_burn` / `89 cl_mint` / `11 aero_sync256`
- `mainnet.base.org` 独立对账：**10/10 全部 0 差异**（201 池）
- 201 池快扫（绑核 0）：`min 147 µs` / **`p50 683 µs`** / `p95 18.42 ms` / **`p99 20.47 ms`** / `max 21.88 ms`（全部 298 次扫描均远低于 40 ms 预算）
- 首扫早于直接子头：`42 / 298`（原因：Aleph WSL 到公共 HTTP 端点 RTT 约 `0.78–0.94 s`，本脚本内的同步 `fee`/`audit` 读取会短暂阻塞单线程 WS 消费，且公网 RTT 高于 200 ms 出块间隔）
- 本窗口自然正候选：`0`
- 账本预留（USD 0）：`ws: 3`、`seed: 6`、`fee: 37`、`audit: 10`（共 56 次免费请求）

## 4. 结论与下一步安全约束

1. **Linux x86_64 原生栈已验证可用**：CPython 3.15.2、Rust `liboasis_core.so`、真实 `os.sched_setaffinity` 绑核、快慢隔离与 201 池主网增量日志状态机（18/18 跨两轮独立对账 0 差异）均在 Aleph 实机跑通。
2. **明确工程改进点**：Aleph shadow 驱动应将 `fee`/`audit` HTTP 读取移至独立后台线程（与 `run_base_log_state_shadow.py` 一致），避免阻塞 WS 接收循环。
3. **实盘前置边界不变**：Aleph WSL 公网 RTT 仍远高于 Base 200 ms 出块周期，无法抢占 `H+1`。**在美东等低延迟节点实测 `H+1` 可达、独立风控/双源模拟及人类范围授权前，继续保持零签名、零广播、`execution_eligible = false`。**
