# Aleph 实机执行升级、EIP-1153 生产接线与异步双路径验证记录（2026-12-23）

本记录归档 Wave 4 全栈升级与 Aleph（`Oasis`，Linux 6.18.58 WSL2 x86_64，Intel i7-13700 24 核，RTX 4070 Ti）实机验证结果。全程零私钥读取、零主网广播、零新增依赖、零收费 RPC 消耗（USD 0），所有产物保持 `execution_eligible: false`、`release_permitted: false`。

## 1. 提交与变更范围

| 提交 | 内容 |
| --- | --- |
| `f2e5bd3` | 将 EIP-1153 `OasisBatchCycleExecutor` 接入生产 `atomic_authority.py`、`atomic_authority_socket.py`、`profit_strategy_daemon.py`（`batch_executor_address=None` 时保持摘要逐字节向后兼容）；新增双区 `CREATE2` 部署脚本 `contracts/script/DeployOasisBatchCycleExecutor.s.sol`、测试 `DeployOasisBatchCycleExecutor.t.sol`（11/11）及单测 `tests/unit/test_batch_cycle_authority.py`。 |
| `70261ec` | 将 `scripts/run_aleph_mev_validation.py` 中的 `fee`/`audit` HTTP RPC 移出 200 ms WebSocket 热路径至异步有界 `_AsyncHttpLaneWorker`（共享 SQLite `RpcBudget` 锁、过期 `fee` 合并、429/对账失败 one-shot 停机），并接入真实双路径 `DualPathArbitrageEngine`（绑核快路径 2 跳 + 后台慢路径 3 跳/`optimize_combo`）；新增零秘密实链演练脚本 `scripts/run_aleph_live_execution_drill.py` 及单测。 |
| `df9a1ef` | 修复 Base `--chain-id 8453` 下 Anvil `--hardfork cancun` 冲突（补 `--network ethereum` 与 Docker `--entrypoint anvil`），补充容器内绑定 `# nosec B104`（宿主机端口严格绑定 `127.0.0.1`），并将 `Makefile` 中 `test/Deploy*.t.sol` 改为 `--threads 1` 以消除跨套件并行 `vm.setEnv` 竞争。 |

## 2. 本机全量门禁结果（macOS arm64，CPython 3.15.2）

- `make rust-check`：**41/41 通过**（`fmt`、`clippy -D warnings`、workspace tests）。
- `make python-check` & `make frontend-check`：`compileall`、`ruff check`、`ruff format --check`（1,047 文件）、`mypy src`（414 文件）、全量 `pytest`、控制台语法检查全部退出 0。
- `make security-check`：`pip_audit` 无漏洞、`bandit -ll` 0 Medium/High、`check_secrets` 通过，退出 0。
- `make contract-check`：`forge fmt --check`、`forge build`、`FOUNDRY_PROFILE=ci forge test`（22 套件 155/155 通过，含 `Deploy*.t.sol` 22/22 耗时 8.24 ms）、`forge lint` 全退出 0。
- `make contract-security-check`：Slither 扫描 103 个合约，`OasisBatchCycleExecutor.sol` 与 `DeployOasisBatchCycleExecutor.s.sol` **全级别零告警（含 INFO）**；仅保留 `OasisIntentVault` 与 `EthV2OrderedBatchProbe` 既有 8 条 INFO。
- 本机原生 Anvil 冒烟演练（`/tmp/local-batch-drill/report.json`）：`tx1_megapack_success` `231,304` gas、`native_residual_wei = "0"`、`erc20_profit_delta_raw = "2098315262818028932"`；`tx2_early_abort_guard` `58,718` gas、`native_residual_wei = "0"`、`erc20_profit_delta_raw = "0"`；SIGKILL 重启持久化与防重放通过。

## 3. Aleph 实机验证结果（`df9a1ef`，Linux x86_64）

### 3.1 编译与单元测试
- `make rust-check`：**41/41 通过（9.73 s）**。
- Wave 4 `pytest`（`test_batch_cycle_authority.py` + `test_aleph_mev_validation.py` + `test_aleph_live_execution_drill.py`，含真实 Docker Anvil 端到端演练）：**23/23 通过（3.20 s）**。
- `scripts/verify_profit_authority_rehearsal.py`（`reports/research/aleph-authority-rehearsal-20261223/report.json`）：**`passed: true`**（`charter_default_500_200`、`scaled_config_5000_750`、`halt_persisted_across_reload: true`、`restarted_daemon_refused_sign: true`、`gate7_dual_rpc_verified: true`、`gate8_status_proof_verified: true`、`report_sha256: 141b5fe7778ecff12d45865daf4c3cbe7a973cd22a643a2d5cf6f87c2c18f79e`）。

### 3.2 Base Denim 200 ms 主网实时异步双路径 Shadow 对比（USD 0）

| 指标 | Wave 3 v2（同步 HTTP，201 池） | Wave 4 v3（异步双路径，58 池） | Wave 4 v3（异步双路径，201 池） |
| --- | --- | --- | --- |
| 区块区间（297 确认块） | `73,846,942–73,847,241` | `74,010,569–74,010,868` | `74,011,098–74,011,397` |
| `first_scan_before_child` | `42 / 298`（`14.1%`） | **`244 / 298`（`81.9%`）** | **`233 / 298`（`78.2%`，5.5×）** |
| `mainnet.base.org` 独立对账 | `10 / 10`（0 差异） | `9 / 9`（0 差异） | `9 / 9`（0 差异） |
| 快路径 `p50` / `p99` / `max` | `683 µs` / `20.47 ms` / `21.88 ms` | `299 µs` / `4.30 ms` / `5.05 ms` | `765 µs` / `31.63 ms` / `33.06 ms` |
| 慢路径（3 跳 + `optimize_combo`） | 未接入（noop 桩） | `236` 完成 / `42` 过期取消（`p50 = 10.72 ms`） | `0` 完成 / `214` 过期取消（`p50 = 195.38 ms`） |
| 异步 HTTP 线程 | N/A | `35` 次刷新（`2` 合并），`9` 审计 | `30` 次刷新（`7` 合并），`9` 审计 |
| 流水线真实命中 | 0 | 0 | **`2` 个 P0 计价、`2` 个 P2 分量、`1` 条仲裁通过、`1` 条 `executeBatch` 编码** |
| `frames_sha256` | 见 Wave 3 记录 | `04a7ff48...e322ee` | `2cc71141...c35617a` |
| 故障 / 费用 | `null` / `USD 0` | `null` / `USD 0`（51 次免费请求） | `null` / `USD 0`（48 次免费请求） |

同池数（201 池）对照证实：仅将 `fee`/`audit` HTTP 移出 WS 线程即把子头前完成率从 **`14.1%` 提升至 `78.2%`（5.5×）**；同时 201 池下 3 跳完整扫描+组合优化 `p50 = 195.38 ms` 已接近 Base 200 ms 原生出块周期，因此快慢隔离自动取消了 `214` 个过期慢任务，确保核心 0 快路径维持亚毫秒级 `p50 = 765 µs`。

### 3.3 Dockerized Cancun Anvil + `AF_UNIX` EIP-1153 `OasisBatchCycleExecutor` 实链全结算演练
报告路径：`reports/research/aleph-live-batch-drill-20261223/report.json`（`report_sha256: 73dd9c61f072ddc914a197696e08f656e6a4d140c62e23059fdf300e18de6af2`）。
使用 Aleph Docker 拉取并缓存的官方镜像 `ghcr.io/foundry-rs/foundry:latest`（`sha256:73cea6c040a2389ba81024b192450226be495638e390d3aa1a943c69b4d94610`）启动回环 Cancun Anvil（`chain_id = 8453`），真实部署 `OasisBatchCycleExecutor`（`0xda07256700c7905d1ab5f63841615f68c47113b1`，`extcodehash` 匹配校验通过）并运行独立子进程 `ProfitSigningAuthorityServer`（`AF_UNIX`，双区临时密钥严格分离）：

- **Tx 1（2 闭环 EIP-1153 Mega-Pack `BatchExecuted`）：** 区块 `25`，`tx_hash = 0x2bc4429c7b717c026fa2c3e9c7c86f399252b2cd8cbccdf075bff0058131d475`，**`gas_used = 231,304`**，`outcome = "success"`，`reconciled = true`，**`native_residual_wei = "0"`**，`erc20_profit_delta_raw = "2098315262818028932"`。
- **Tx 2（`slot0` 漂移 `EarlyAborted` 保护）：** 区块 `27`，`tx_hash = 0xc7c0f403762a2c42813354dd69a53a765689cc4bb6a9480973db13a0e76e9ab9`，**`gas_used = 58,718`**（`<= 65,000`），`outcome = "early_abort_probe"`，`reconciled = true`，**`native_residual_wei = "0"`**，`erc20_profit_delta_raw = "0"`。
- **SIGKILL 重启与防重放校验：** 重启后 `last_nonce = 1`、`signatures_used = 2`、两笔已结算交易哈希完全一致（`state_persisted = true`），旧 nonce 重放请求被拒绝（`replay_refused = true`）。
- **累计原生余额残差：** `"0"` wei。

### 3.4 9 门禁就绪审计与阻塞记录（诚实披露）
- `scripts/check_profit_engine_readiness.py`（`reports/research/aleph-readiness-audit-20261223/report.json`，`report_sha256: bbe8d18e826d2e33fe75f57033a057e127d3ffd451c32d7a01e647f72f5ae23c`）：裸 Aleph 当前 **`0/9` 门禁通过**，`release_permitted: false`、`execution_eligible: false`。
- **`docker build` 阻塞（保留原 Dockerfile 固定版本未改）：** Aleph 经临时空 `DOCKER_CONFIG` 可正常拉取 `ghcr.io/foundry-rs/foundry:latest`，但访问 Docker Hub `https://registry-1.docker.io/v2/` 超时（`curl` 退出码 28，`8.00 s`），导致 `deploy/profit-engine/Dockerfile` 首层 `rust:1.100-slim-bookworm` 拉取超时。
- **`make profit-deployment-check` 退出 3：** Aleph 当前仅安装独立 `/usr/local/bin/docker-compose`，未安装 `docker compose` v2 插件子命令。

## 4. 主网实盘边界与 Operator 下一步

1. **网络时延与策略匹配：** 本次在 Aleph 实测 `https://mainnet.base.org` 公网 HTTP RTT 为 **`0.8106 s`**（`sepolia.base.org` **`0.9097 s`**），约为 Base Denim 原生 200 ms 出块周期的 **4×**。在该网络条件下，原子 DEX `H+1` backrun 无法抢赢同机房竞争者（大概率落入 `H+3+`，历史 `w3000` 配对探测显示 95.5% 机会在下一块末已失效）；Aleph 更适合运行 **异步双路径研究、Docker/Anvil 全结算演练，以及低频/容忍时延的混合 CEX-DEX `profit-engine`**。
2. **托管隔离现状：** Aleph 当前不存在 `oasis-agent` `.env` 或 `oasis-canary-keys` 卷，本机 macOS 现有密钥卷从未被读取或迁移。
3. **如 owner 后续授权在 Aleph 执行有界 Base 主网 Canary，仅需由 owner 本机独立完成：**
   - 使用独立 Foundry 加密 keystore 或专用只读 Docker 卷（如 `oasis-canary-keys`）注入全新 Hot Operator EOA，严格与 Cold Admin EOA 分离（不得复用旧 LP 钱包 `0xE653...e97d`）。
   - 用 `contracts/script/DeployOasisBatchCycleExecutor.s.sol`（或 `DeployOasisProfitEngine.s.sol`）通过 `cast wallet` / `--account` 完成双区 `CREATE2` 部署并锁定 `codehash`。
   - 用 `scripts/create_software_scope_signoff.py --approve-software-scope` 签署 Gate 9 授权清单，补齐独立双源 RPC 与 `verify_profit_docker_confinement.py`（在可访问 Docker Hub 或配置受控镜像加速后执行）及 `check_profit_engine_readiness.py` 9/9 门禁。
