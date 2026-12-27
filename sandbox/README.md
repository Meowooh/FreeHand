# Freehand 的 Codex 权限插件

内置的 `freehand-codex-sandbox` 同时提供沙箱和 Guardian。两个角色各自选择可执行文件。
默认共用应用内的同一份文件。只更新一个角色时，另一个角色仍使用原来的文件。

## 单独更新

在仓库根目录使用与[桌面构建](../desktop-tauri/README.md)相同的 Python、Rust 和 Xcode 环境。
只编译插件无需启动桌面应用，不涉及 Freehand 的 Python 依赖。

```sh
export FH_WORK="$(mktemp -d /private/tmp/freehand-plugin-XXXXXXXX)"
python3 sandbox/build.py
```

输出文件为 `$FH_WORK/rust-target/release/freehand-codex-sandbox`。需要启用本地构建时，按目标选择一条命令。

| 目标 | 命令 |
| --- | --- |
| 只更新沙箱 | `python3 sandbox/build.py --install sandbox` |
| 只更新 Guardian | `python3 sandbox/build.py --install guardian` |
| 两者一起更新 | `python3 sandbox/build.py --install both` |
| 恢复内置组件 | `python3 sandbox/build.py --bundled both` |

`--install` 包含构建步骤。`--bundled` 也可单独指定 `sandbox` 或 `guardian`，无需构建。
脚本检查本地代码签名，把文件按内容摘要保存到 `~/.freehand/plugins/`，
原子写入 `codex.json` 记录选用的组件。设置了 `FREEHAND_HOME` 时使用该目录。
没有后台下载或自动切换。磁盘上保留已选用过的二进制，确保运行中的后台能继续使用原文件。

等待任务和终端结束后重启 Freehand 后台。启用沙箱时，后台检查文件摘要、工具目录、普通命令、
审批会话和只读调查。可以用 `freehand --check-permissions` 离线执行同样的检查。
检查失败时可以恢复内置组件，再重启后台。使用独立组件后，更新 Freehand 会保留这一选择。

## 调用边界

Freehand 主流程通过 `runtime/permissions.py` 交给权限模块处理。Python 端保留聊天记录、人工授权、
登录凭据及模型通信。`runtime/codex_native.py` 解析插件位置，通过本地子进程调用。
插件不加载进 Freehand 地址空间，不监听网络端口。

| 角色 | 入口 | 职责 |
| --- | --- | --- |
| 沙箱 | 任务文件、`--inspect`、`--instructions` | 命令策略、项目权限、Seatbelt、网络代理 |
| Guardian | `--reviewer` | 每个对话的 ReviewerPool、增量上下文、并行分支、结论解析 |
| Guardian | `--investigate` | 每次调查的只读执行环境、独立终端、图片、环境信息 |
| Guardian | `--review-status`、`--review`、`--assessment` | 进度、一次性请求、结论校验 |
| 两者 | `--catalog` | 分别读取命令参数和审批工具、响应格式、超时 |

两个常驻入口使用标准输入输出，每行一个 JSON 对象。`--investigate` 只在本次审批首次调用工具时启动。
首行由宿主传入受信的工作区、精简环境和禁止读取的路径。后续只传工具名和参数。
终端 ID 只能在此次调查中使用。关闭管道即释放进程和终端。调查工具无法调用人工授权通道。

## 跟进 Codex

只改插件时，更新 `build.py` 的源码提交和归档校验值，再核对 `Cargo.toml` 与 `src/` 中引用的上游路径。
`build.rs` 按 Rust 符号名选取对外不可见的类型和方法，不修改上游源码。
上游私有接口变化会导致插件构建失败，适配集中在本目录。
依赖变化时，在 `$FH_WORK/adapter` 重新解析 Cargo 锁文件并复制回 `sandbox/Cargo.lock`。
在隔离的 `FREEHAND_HOME` 中验证新旧组件组合和恢复内置组件，再用于日常环境。

只改 Freehand 时，可以让 `desktop-tauri/scripts/cli.sh` 通过 `FH_CODEX_PLUGIN` 直接打包已验证的插件。
无需修改插件源码或更新 Codex。
