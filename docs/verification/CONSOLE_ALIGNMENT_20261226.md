# 控制台读模型、接口与安装验收

2026-12-26，Codex 在本地工作树验证，基线为 `6fea107794f2f2d978c9e569cb705f4e87031a34`。
本轮没有提交。工作区同时存在其他贡献者的 rETH、Rust、Makefile 和路线图修改，
全库检查反映共享工作树的状态。结论限于合成数据、本机 HTTP、隔离安装和离线回归。
没有使用生产日志、真实钱包或外部链 RPC，没有启动生产任务、部署或授予任何执行权限。

## 验收范围

- [接口与读模型](../architecture/CONSOLE_READ_MODEL.md)覆盖 55 条 HTTP 路径和 12 个页面。
  修正元数据中 16 个和真实返回值不同的响应标识，补充 7 个缺失标识。
  用途分为本地读取、外部 RPC 探测、本地分析和授权操作。服务端仍独立执行鉴权。
- 状态和决策详情使用同一影子库快照。关联观测、区块、时间或证据不一致会拒绝读取。
  策略 HALT 和健康 HALT 都会锁存。采集故障可以缺少新证据，正常 HOLD 必须有完整引用。
  `shadow_integrity` 区分已验证、未配置和损坏。未确认时返回空值，旧客户端需接受可空计数和 HALT。
- 证据页和详情重算身份键、内容及信封哈希。原始请求、响应及解释信封不额外返回给浏览器。
  同一次分页查询在一个只读事务中计数和读取，并用证据键稳定排序。
  `payload_encoding=hex` 保留无法安全展示的字节，包括重名 JSON 字段、浮点数和过深嵌套。
  这只验证请求范围内的记录，无法证明跨库一致性、链上最终性或外部来源真实性。
- 研究页接入五个雷达接口。合成和公开影子快照分开展示，拒绝混用摘要、权限冲突和过期数据。
  费率图读取实际报价和区间提案字段。现货金额保留非零微美元尾数。恢复证明按字段展示，
  不从日志状态推断当前敞口。所有这些页面均无交易权限。
- 表格、评审包、令牌控件与任务编辑器覆盖慢响应、失败、改稿和操作后的刷新。
  导出需在支持 Web Crypto 的安全上下文核对摘要。配置校验不会应用文件。
  控制台选择 `/api/v1/stream?notify_only=true`，原有事件客户端继续收到记录。
- 移除旧版重复布局、未使用的导出和校验分支，以及与实际授权规则冲突的手写路由表。
  统一使用 [接口契约](../architecture/SERVICE_INTEGRATION_INTERFACES.md) 与服务自描述信息。
  保留独立的历史验证记录、审计资料和本地报告。
- 原 `configs/research.base-eth-usdc.example.json` 原样移到
  [包内模板](../../src/oasis_agent/server/templates/research.base-eth-usdc.example.json)。
  引用旧路径的仓库外脚本需调整。轮包已验证页面与配置接口，未验收依赖源码脚本的任务子进程，
  未构建 Docker 镜像。

## 修改路径

- `src/oasis_agent/server/` 下的 `console_contract.py`、`databases.py`、`routers_configuration.py`、
  `routers_observe.py`、`routers_radar.py`、`schemas.py` 与上述模板。
- `src/oasis_agent/server/static/` 下的 `index.html`、`console.css`、`console.js`、`core.js`、
  `decisions.js`、`operations.js`、`radar.js`、`research-desk.js`、`spot.js`、`tables.js`。
- `src/oasis_agent/evidence/store.py`、`src/oasis_agent/rpc/protocol.py`、
  `scripts/check_dashboard.py`、`pyproject.toml`。
- `tests/unit/` 下的 `server_helpers.py`、`test_check_dashboard.py`、`test_console_contract.py`、
  `test_console_operations.py`、`test_console_radar.py`、`test_console_read_model.py`、
  `test_console_tables.py`、`test_dashboard_refresh.py`、`test_launch_ui_truth.py`、
  `test_lp_research.py`、`test_server_databases.py`、`test_server_radar_api.py`、
  `test_server_research_desk.py`、`test_spot_unobserved_book.py`。
- `CONTRIBUTING.md`、`docs/CURRENT_IMPLEMENTATION.md`、以上两份架构文档与本记录。

## 可复核检查

本机使用锁定环境中的 Python 3.15.2 和 Node.js 26.14.0。原始命令输出保留在本机临时目录
`/private/tmp/oasis-console-1226/`，未将本地日志或截图加入 Git。以下聚焦命令使用 zsh。

```sh
.venv/bin/python -m pytest --tb=short tests/unit/test_console*.py tests/unit/test_dashboard*.py \
  tests/unit/test_check_dashboard.py tests/unit/test_server*.py \
  tests/unit/test_{rpc_protocol_boundary,evidence,lp_research,launch,launch_ui_truth,batch_console,spot_report_api,spot_fill_proof,spot_unobserved_book}.py
.venv/bin/python -m scripts.benchmark_server_reads --rows 20000 --samples 200
make check
make security-check
make contract-security-check
git diff --check
```

- Chrome 在临时服务上以本机 GET 和 WebSocket 验证。320、390、820、1360 像素各看 12 页面，
  48 个组合无整页横向溢出，浏览器未报错。验证键盘切换、数据分页、详情、评审包、
  令牌状态和首次获取元数据返回 503 后的恢复。操作写入、RPC 错误和乱序响应使用测试替身。
  注入损坏状态后，决策列表与费率图清空，重新验证成功后恢复。浏览器未实际调用全部 55 条路径。
  详见 `browser-wide.log` 和 `browser-final.log`，退出 0。
- 直接构建及通过 sdist 构建的 wheel 在临时目录离线安装，14 个静态文件逐字节匹配。
  6 种模板均通过测试令牌校验并返回 `applied=false`，任务列表为空。见 `wheel.log`，退出 0。
- 合成观测和决策各 20,000 行，首次读取 1,958.70 毫秒，200 次缓存读取中位数 9.875 微秒，
  p95 为 11.666 微秒。见 `benchmark.log`，退出 0。此单机样本不代表交易延迟。
- `make check` 退出 0，7,876 项 Python 测试、138 项子测试通过，Foundry 两组分别通过
  173 和 22 项测试，零跳过。见 `check-final.log`。已有 `capture_live_recovery.py`
  多线程进程 `os.fork()` 弃用警告 10 条，另有 Forge 测试辅助接口弃用提示。
- 全量测试收集后又补充了数据投影、恢复事实、操作控件、WebSocket 通知和分页等回归。
  上述最终聚焦命令单独运行退出 0，463 项测试与 3 项子测试通过，见 `console-final.log`。
  与全量用例有重叠，两次计数不可相加。
- `uv lock --offline --check` 与 `make lint format typecheck frontend-check` 退出 0。
  Ruff 核对 1,110 个文件，mypy 检查 426 个源文件，Node 链接 12 个模块。见 `static-final.log`。
- `make security-check` 退出 0。依赖审计未命中已知漏洞，Bandit 报告 257 项低等级提示、
  零中高等级发现，密钥检查通过。见 `secure-release.log`。
- `make contract-security-check` 退出 0，Slither 用 94 个检测器分析 114 个合约。
  11 条报告涉及汇编、复杂度、底层调用、继承和命名，均未达到 `--fail-low` 阻断等级。
  见 `contract-security.log`，本轮未修改合约。扫描清理构建目录后重新运行
  `cd contracts && forge build` 恢复测试产物，退出 0。沙箱不允许写入用户级 Foundry
  签名缓存，编译成功，见 `restore-build.log`。
- 用临时脚本核对 5 份相关文档的 250 个本地链接和 12 个接口引用，
  OpenAPI 与元数据的 55 条路径一致。另查新文件的结尾与空白。
  `git diff --check` 与 `git diff --cached --check` 退出 0。见 `docs-final.log`。

## 失败与复测

- 最初读模型用例 16 项失败，另有来源哈希篡改、无效日志和大数投影等失败。
  见 `initial-*.log`，各轮退出 1。恢复证明的真实临时日志回归见 `halt-before.log`，
  退出 1，修复后 `halt.log` 退出 0。
- 原 wheel 找不到外部模板，配置接口返回 500。见 `wheel-before.log` 和
  `wheel-regression-before.log`，均退出 1。浏览器首次脚本选中隐藏控件，调整后发现窄屏两处
  溢出。见 `browser-first.log` 和 `browser-screen.log`，均退出 1，修复后复测通过。
- 首次 `make check` 退出 2，见 `check.log`。42 项失败，包含沙箱禁止本机套接字和研究台
  测试仍使用无法解析相对导入的内联模块。切换到允许本机回环与 Unix 套接字的环境，
  研究台测试直接导入真实模块。复跑时新增检查用例触发 Ruff E501，见 `check-permitted.log`，
  退出 2，已缩短测试名称。
- 首次安全检查在临时环境升级 pip 时失败，允许访问 PyPI 后 Bandit 对 SQL 片段拼接报告 B608。
  两次均退出 2，见 `security.log` 和 `security-review.log`。改用固定列清单并保留参数绑定，
  复扫 `security-final.log` 退出 0。
- 后续隔离 wheel 复查脚本未能导入测试夹具，见 `wheel-final.log`，退出 1。
  仅调整临时脚本的夹具导入路径，再次检查包内状态、六种模板、静态字节、能力发现与空任务列表。
  见 `installed-final.log`，退出 0。

## 后续使用

使用历史数据前，先对照只读响应检查 `shadow_integrity`、可空字段、`payload_encoding`
和模板位置。遇到不完整的旧日志，应保留原始记录，核查产生它的版本与证据。
任何交易、收费 RPC 或部署仍需对应范围的独立授权和发布检查。
