# 2026-12-26 安全扫描与跨层回归

Codex 在本地工作树复核。基线提交为 `6fea107794f2f2d978c9e569cb705f4e87031a34`，
扫描输入包括当时尚未提交的更改。本文衔接[同日控制台验收](CONSOLE_ALIGNMENT_20261226.md)，
保留该记录和失败记录。没有提交、部署、实盘操作、付费 RPC 或新增资金授权。

[逐项清单](SECURITY_FINDINGS_20261226.csv)记录原始规则、路径、行号及处置。
行号指向修复前的工作树。按规则、文件、行号核对了全部 257 个 Bandit 命中，
另按检测器和源码范围核对了 11 个 Slither 命中。合计 268 项，无缺失或重复。
本地日志目录为 `/private/tmp/oasis-hardening-1226/`，未把原始扫描输出或运行数据加入仓库。

| 扫描 | 基线 | 当前门禁 |
| --- | --- | --- |
| Bandit 1.9.4 | 104 个文件共 257 条低级别报告，历史规则另跳过 45 项潜在命中 | `src`、`scripts` 所有级别，强制检查带豁免注释的行。结果 0，跳过 0 |
| Slither 0.10.3 | 114 个合约、94 个检测器、11 条报告 | 115 个合约、94 个检测器、0 条报告，包括信息和优化建议 |

基线 `before.json` 的 SHA-256 为
`01fe5b5a654a8731aea523000fd19464a3a2f27d235c30eea7eddb450cda5b86`。
`slither-before.log` 为
`8a7349d656601fb14d32e274dd953998c4722d52e716a46df07427f4fa72061d`。
沿用项目原有的 Slither 第三方依赖边界及 116 行既有 `slither-disable` 注解，
包括区间起止标记，没有新增排除项。
本轮未对第三方合约做独立审计。

## Python 和观察控制台

| 规则 | 数量 | 修改和回归重点 |
| --- | ---: | --- |
| B101 | 154 | 128 处包代码和 26 处脚本改为始终生效的检查或直接状态约束。另移除三处旧豁免，容器内检查也改用显式失败。优化模式覆盖关闭后仲裁器、缺失基线和无待决结算。 |
| B404、B603、B607 | 30、33、9 | [受限工具入口](../../src/oasis_agent/commands.py)按固定操作和参数执行，检查绝对路径、所有者和权限。捕获输出共用字节预算，启动计入总时限，回收超时进程组，错误不打印原始参数。 |
| B105、B106 | 16、9 | 逐个核实为公开资产、枚举、未验证状态或合成余额。复用 rETH 地址、产品目录和状态定义。原有协议值和缺失状态保持一致。 |
| B110 | 3 | 记录 STOP 回读与最终服务检查的失败阶段。无法复核时保留恢复锁。读取回执异常向上返回，只有明确的空回执可继续等待。 |
| B311 | 3 | 请求抖动采用系统随机源。两处研究采样改用版本化 SHA-256 排序。不同 Python 哈希种子可复演同一版本。 |

- [工具策略](../../src/oasis_agent/launch/cli_policy.py)把只读行情和受限钱包诊断分开。
  暂存的 Base 预检证据只写入私有 tmpfs。演练子进程固定工作目录和环境。
  原生 Anvil 只监听本机回环。Docker 在容器内监听桥接接口，向宿主机仅发布
  `127.0.0.1` 的指定端口，禁止主机网络参数和镜像选项注入。
  本次只对参数和合成夹具做验证，未启动 Docker 生产服务。
- [通用 RPC](../../src/oasis_agent/rpc/transport.py)和[实时客户端](../../src/oasis_agent/live/chain.py)
  内置的 HTTP 传输只直连指定端点，不再隐式发现系统代理或采用环境代理。
  保留证书、重定向、响应大小和次数限制。需要代理的环境须先按
  [运行手册](../operations/BASE_BOUNDED_RUN.md)复核网络路径。
- [控制台客户端](../../src/oasis_agent/server/static/core.js)统一同源请求和研究评分，
  禁止重定向。研究请求保留输入数字字面值，不发送操作令牌。响应按解压后字节计数，
  成功上限 16 MiB，错误上限 64 KiB。拒绝非法 UTF-8，保留大整数原文。
  不支持 JSON 原始数字上下文的浏览器遇到不安全整数会拒绝展示。
  [服务查询](../../src/oasis_agent/server/databases.py)和[审计更新](../../src/oasis_agent/server/audit.py)
  使用固定 SQL 与参数绑定。过滤、分页与同一快照内计数的语义保留。
- [检查入口](../../Makefile)把严格类型检查扩展到 `scripts/check_*.py`。
  Python CI 在回归前编译完整的 Solidity 测试夹具。前端链接器改为受控
  [本地文件](../../scripts/check_dashboard.mjs)，只链接模块，不运行浏览器逻辑。
- 新版 Spot 采集把工具执行器和策略文件纳入代码身份。缺少对应摘要的旧档需使用原版本回放。
  合成多跳实验更新为 v3，见证采样单独写入 v2 文件。相同种子的跨版本样本可能变化。
  旧记录未重写，不能将新样本视为同一评估窗口。

## 合约与签名前校验

| Slither 规则 | 数量 | 处置 |
| --- | ---: | --- |
| assembly | 1 | 使用锁定版本 OpenZeppelin 的错误冒泡工具，空回滚仍报告 ReactorCallFailed。 |
| cyclomatic-complexity | 3 | 分离金库计划预检、单步检查、输出聚合与授权，拆分 V2 路由校验、资金准备和逐路径观测。 |
| low-level-calls | 3 | 原生币只发往原有不可变收款方，检查调用结果。Reactor 使用类型化接口。V2 转账只接受空返回或规范的单字 true，保留实际余额核对。 |
| missing-inheritance | 3 | 使用共享的 [V3 回调接口](../../contracts/src/interfaces/IUniswapV3SwapCallback.sol)，编译期核对实现。 |
| naming-convention | 1 | 输出聚合结构改为 OutputAccumulator。 |

[金库](../../contracts/src/OasisIntentVault.sol)与[独立授权](../../src/oasis_agent/live/atomic_authority.py)
同时核对单笔、批量两种真实元组编码和计划回调。错误元组、截断、额外尾字节、
空批次或错误回调都不能进入正常执行。保留预检查早退路径。
Python 夹具经编译 ABI 独立解码、重编码，覆盖本机 Unix 套接字的拒绝和重启。

六个合约的公开 ABI 一致。四个 V3 回调实现运行时代码逐字节一致。
OasisIntentVault 从 14,604 变为 15,860 字节，EthV2OrderedBatchProbe 从 7,216 变为
7,153 字节。使用新构件前须按部署环境重新核验运行代码和策略绑定。未部署新构件。

[Metric 构件身份](../../src/oasis_agent/arbitrage/metric_pair.py)按单文件带 AST 的构建核对。
在 `contracts/` 下运行 `forge build --offline --ast src/research/MetricV3RevertingProbe.sol`，
三个独立构建均得到 SHA-256
`4366e89a5c90a29ce68552e61b2661a5dda68650f2414ceb98594f761ba36cb7`。
密钥扫描基线只新增此公开产物在该文件的单个指纹与复核依据。未豁免目录、规则或文件。
旧构件只可离线复演，原配对结果摘要未变。本机 Foundry 为 1.10.1，未在远端 CI 的
1.10.0 上复核新摘要。

## 本地验证

所有结果仅代表当前工作树、合成夹具和指定的历史回放。没有访问生产服务、真实钱包或链上数据源。

- `make rust-check` 退出 0。格式、Clippy 和 75 个测试通过。
- `make contract-security-check` 退出 0。采用 `--fail-pedantic`，检测结果见上表。
  见 `slither-final.log`。该命令重建产物时不生成测试合约，独立 Anvil 回归前已用
  `forge build` 恢复完整夹具。金库聚焦验证通过 21 项。Foundry 测试改用
  `lastFrameGas`，改动前后提前退出调用均为 46,187 gas，加基础成本为 67,187 gas，
  原有 70,000 gas 上界保持不变。见 `gas-old.log` 和 `gas-new.log`。
- `make live-deployment-check profit-deployment-check` 退出 0。两个 Compose 文件均以
  无端点和合成端点展开，未发起网络请求或创建容器。见 `compose-gates.log`。
- `uv lock --offline --check` 退出 0，97 个包。默认缓存路径受限，改用独立临时缓存。
  逐项清单核对、六份 ABI 和运行代码比对、隔离安装检查见 `parity-final.log`。
  单独运行安装检查时，Starlette 测试客户端提示后续应迁移到 httpx2。未修改依赖锁或警告过滤配置。
- 针对性检查覆盖 65 项控制台测试、60 项本地命令和演练测试、16 项质量门禁测试。
  这些用例与全量测试重叠。隔离安装的 wheel 核对 14 个静态文件、6 份模板和 55 个 API 路径。
  无头浏览器仅访问本机回环合成服务，检查 320、390、820 和 1360 像素下的 12 个页签，
  包括键盘导航、证据详情、损坏状态清空和恢复。没有发起探测或写请求。
- 为验证告警门槛，在临时目录构造一行带抑制注释的断言。使用与门禁相同的
  `--ignore-nosec` 参数仍检出 B101，按预期退出 1。源文件 AST 复核及优化编译通过。

## 失败记录与修正

- 初始 Bandit 全级别扫描退出 1。金库负例在修复前复现尾字节和回调不匹配。
  另复现 Python 授权只验证选择器时可接受错误元组。原始日志见
  `bandit-before.log`、`vault-regression-before.log` 和 `reactor-red.log`。
- 首次进程回归退出 1，旧构件准入和输出超限分类各失败一项。复测又发现 Homebrew
  可写入口目录需要固定可信链接的最终路径，第三轮本机演练 59 项通过。
  日志为 `process-focus.log`、`process-recheck.log`、`process-aleph.log`。
- 初次 `make check` 在新测试格式检查退出 2。下一次在收集多跳实验时因导入名变化退出 2。
  完成格式化并从环路入口资产派生原有 CAPITAL_TOKEN，三个直接用例通过。
  日志为 `check.log`、`check-final.log`。套接字测试在受限环境遇到权限错误，
  随后在允许临时 Unix 套接字和回环端口的本机环境中执行。
- `check-all.log` 退出 2，8,051 项通过、23 项失败。现货成交证明夹具只实现了文本方法，
  缺少流式正文。改用原生 `Response` 并保留后端 JSON 原文，相关 60 项通过，
  见 `spot-proof.log`。两次已载入旧夹具或旧合约的回归在修正后主动中断，退出 2，
  见 `verified-tree.log` 和 `check-clean.log`，不计入验收。
- 空批次原先到回调才被拒绝，针对性测试退出 1。金库现与 Python 同步在外调前拒绝，
  同时验证外调次数为 0。见 `empty-batch-before.log` 和 `empty-batch-after.log`。
- macOS 系统代理探测会创建原生线程。构造 RPC 客户端后再进入恢复流程可复现原有
  `fork()` 弃用警告。两个客户端的代理探测负例先失败，修正后用
  `-W error::DeprecationWarning` 验证 RPC、预算和恢复采集共 128 项通过。
  见 `ambient-before.log` 和 `ambient-after.log`。监督器仍使用 POSIX 独立工作进程，
  应从单线程命令行启动。
