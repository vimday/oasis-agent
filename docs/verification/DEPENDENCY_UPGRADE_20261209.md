# 依赖升级到最新稳定版本

北京时间 2026-12-09。本轮只改依赖、锁文件与一处门禁命令，不改策略、会计、风险或执行逻辑。全程离线：
未发 RPC、未触碰账本、USD 0，`execution_eligible` 仍为 `false`。

## 为什么升级

`make security-check` 在 `pip_audit` 处失败：锁定的开发依赖 `filelock 4.2.12` 有 30 个已知漏洞，
修复版本为 4.3.0。owner 批准把依赖与语言版本升到最新稳定版本。

## 改动

`uv lock --upgrade --python 3.15` 后经 `make lock` 重新导出哈希锁文件，`uv lock --check` 一致。

| 包 | 旧 | 新 |
| --- | --- | --- |
| filelock | 4.2.12 | **4.4.1**（漏洞修复版本 4.3.0） |
| httpx | 0.28.1 | 0.29.0 |
| fastapi | 0.165.0 | 0.166.0 |
| uvicorn | 0.54.0 | 0.56.0 |
| opentelemetry-api | 1.45.2 | 1.46.1 |
| idna | 3.20 | 3.21 |
| coverage | 7.17.4 | 7.18.0 |
| bitarray / charset-normalizer / cyclonedx-python-lib / packaging / platformdirs / regex / wcwidth | — | 各自最新补丁 |

- **安全下限同步提高。** `pyproject.toml` 的 `filelock>=4.2.1` 改为 `>=4.3.0`，让绕过哈希锁文件的安装
  也受保护，与文件里既有的"security floors"注释一致。
- **门禁改为按锁文件解析所用的索引审计。** `make security-check` 的 `pip_audit` 增加
  `--index-url https://pypi.org/simple`。原因：本机 `~/.config/pip/pip.conf` 指向的镜像当天尚未同步
  `filelock 4.4.1`，`pip_audit` 在临时环境里装不上该版本而误报失败；`uv.lock` 记录的来源就是
  `https://pypi.org/simple`，按同一索引审计才能得到确定结果。

## 自查中的一处误判与更正

我先把 `pyproject.toml` 的两条 `filterwarnings` 都当作死配置删除，理由是上一轮警告摘要里没有它们。
重跑后警告数从 10 变为 11：`fastapi.testclient` 在**导入期**就触发
`Using httpx with starlette.testclient is deprecated`。已恢复该条忽略并写明触发位置；
`anyio.abc.BlockingPortal` 那条确认不再触发，保持删除。

## 语言与工具链

| 项 | 状态 |
| --- | --- |
| Python | 3.15 为最新稳定系列；本机 3.15.2，CI 用 `python-version: "3.15"` 取最新补丁 |
| Rust | 本机 stable 1.100.0；CI 用 `rustup toolchain install stable`，`crates/` 无 `rust-toolchain` 固定 |
| Foundry | CI 的 `foundry-rs/foundry-toolchain` 固定在 v1.9.2，上游最新发布即 v1.9.2；本机 forge 1.10.1 |
| Node | CI 固定 `26.13.1`，`contracts` 只要求 `>=22`；本环境无法核实更新的 26.x 补丁，故未改 |

## 检查结果

| 检查 | 退出码 | 结果 |
| --- | --- | --- |
| `make check` | 0 | lint/format（1,005 文件）/mypy（401 文件）/pytest **7,087 passed + 138 subtests**/合约 **132 passed** |
| `make security-check` | 0 | `pip_audit` **No known vulnerabilities found**；bandit 0 Medium / 0 High；secret gate 通过 |
| `make rust-check` | 0 | fmt、clippy `-D warnings`、32 passed |
| `make contract-security-check` | 0 | slither `--fail-low` 通过 |
| `uv lock --check` | 0 | 锁文件与 `pyproject.toml` 一致 |
| `git diff --check` | 0 | 无空白或冲突标记 |

## 后续修正后的最终门禁

本记录之后又完成两轮修正（研究台层收紧、预算并发缺陷修复与保留件报价审计），最终一次全量门禁为
`make check` 退出 0（**7,094 passed + 138 subtests**、合约 132 passed）、`make security-check` 0、
`make rust-check` 0、`make contract-security-check` 0、`git diff --check` 0。

## 未决与下一安全动作

- `filelock 4.4.1` 是升级当日发布的版本（漏洞修复版本为 4.3.0）。若要更保守，可在
  `pyproject.toml` 钉到 `>=4.3.0,<4.4` 后重新 `make lock`；本轮按 owner 要求取最新稳定版本。
- Node 的 26.x 最新补丁未能在本环境核实；如需更新 CI 固定值，应先核对 nodejs.org 的发布索引。
- 升级未改变任何研究结论：报价误差界仍未注册，筛选仍返回 `not_estimable`。
