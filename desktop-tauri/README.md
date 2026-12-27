# Freehand 桌面端（Apple Silicon）

Rust 和 Tauri 2 管理窗口，WKWebView 加载内置 CLI 通过 `web --background` 提供的工作台。
账户、会话、模型和工具执行仍归 Python 后端管理。权限入口在输入框下方。
在「设置 → 通用 → 命令审批」查看 Guardian 审批来源、管理备用 API Key 和撤销项目授权，详见 [命令权限](../PERMISSIONS.md)。

## 本地构建

准备 Apple Silicon Mac、Xcode 命令行工具、Rust 1.99.1、uv 和 Node.js 22.12+。
Node 只用于检查 JavaScript。应用运行时使用内置的 Python 和 Rust 组件。
在仓库根目录执行以下命令，终端需要能启动本机窗口和 Seatbelt。
构建目录请放在 /tmp 和 TMPDIR 之外，便于验证项目外写入限制。

```sh
export FH_WORK="$(mktemp -d "$HOME/.freehand-build-XXXXXXXX")"
export RUSTUP_TOOLCHAIN=1.99.1
export CARGO_TARGET_DIR="$FH_WORK/target"
export UV_PROJECT_ENVIRONMENT="$FH_WORK/venv"
uv sync --locked --extra dev --python 3.12
uv pip install --python "$UV_PROJECT_ENVIRONMENT/bin/python" pyinstaller==6.22.3
export PATH="$UV_PROJECT_ENVIRONMENT/bin:$PATH"
bash desktop-tauri/scripts/check.sh
bash desktop-tauri/scripts/cli.sh
python desktop-tauri/scripts/bundle.py --smoke
python desktop-tauri/scripts/bundle.py --output "$FH_WORK/packages"
(cd "$FH_WORK/packages" && shasum -a 256 -c *.sha256)
```

- `check.sh` 验证 Rust、JS 桥接契约和受影响的 Python 路径。部分上游测试直接创建 Hub，
  `tests/tauri_guard.py` 为它们提供与桌面相同的沙箱，关闭真实审批和账户访问。
- `cli.sh` 用 PyInstaller 将 Python 解释器、CLI、Web UI 和 Codex 沙箱组件 打包到独立资源目录。
  Python、Web UI 或沙箱变更后需要重跑。
- `--smoke` 使用独立应用标识、临时用户目录和样例项目，打开真实的 WKWebView 并自动退出。
  覆盖工作台、菜单、权限切换、终端、预览、附件、通知、后台重启和离线恢复。不会请求模型。
- `--output` 重新编译不含自测入口的程序，组装应用并做本地临时签名，验证解压副本的签名、符号链接、
  CLI 版本和沙箱。只输出 ZIP 和 SHA-256。两个构建步骤都在临时 `.noindex` 目录中组装并清理应用。
  同一 `CARGO_TARGET_DIR` 下请顺序执行。此构建没有 Developer ID 或 Apple 公证，系统可能阻止启动。

## 维护边界

| 位置 | 职责 |
|---|---|
| `src/main.rs`、`service.rs` | 单实例、窗口恢复、启动与重连、校验后台身份 |
| `src/bridge.rs`、`ui/bridge.js` | 给经过验证的工作台注入 `window.freehandDesktop` 并处理调用 |
| `src/decision_key.rs`、`scripts/entry.py` | 原生密码框和内置 CLI 的私有管道，复用已有钥匙串条目与读写校验 |
| `src/files.rs`、`menu.rs`、`windows.rs` | 原生文件选择、拖放、保存、菜单、启动页、通知卡和 Dock |
| `src/storage.rs` | 保存窗口状态、最近项目和未确认的草稿，向工作台重新提交丢失的写入 |
| `build.rs` | 从上游 `desktop/` 复制图标、通知卡和提示音，适配本地资源路径 |
| `../src/freehand/daemon.py`、`server.py` | 本机认证、后台归属、忙碌时拒绝重启、同步权限变更 |
| `../src/freehand/runtime/` | 共享 CLI 与桌面的会话上下文、审批传输和调查进程管理 |

新工作台只在本机回环地址连接。Rust 和页面分别校验服务的随机质询响应。
桌面窗口只把令牌交给已验证的顶层工作台，页面初始化后清除临时交接数据。预览页没有桌面权限。
开发服务通过系统浏览器打开。独立授权的 HTML 文件和持有临时票据的 PDF 可以内嵌预览。
文件读取只接受来自选择器或拖放事件的临时标识。桌面直接调用应用内 CLI，不会回退到 PATH 上的其他版本。

窗口状态和待恢复草稿位于 `~/.freehand/desktop-tauri/`，未确认的草稿可能包含附件，请按私有数据保护。
审批密钥设置仅在 Tauri 的通用页面出现。打开页面只查询条目元数据，密钥不经过网页或 HTTP 服务。
WebKit 集成测试用模拟存储代替登录钥匙串。正式包优先使用 Freehand 的 ChatGPT 登录，未登录订阅时才读取备用密钥。
退出时保留仍在执行的后台任务。重新打开只接入同一构建中符合隔离要求的后台。
重启被拒绝时先保存工作并结束已有任务和终端。启动失败可检查应用内的 Rust 组件是否完整，并查看 `~/.freehand/web.guard.log`，
分享日志前请去掉个人信息。更换安装目录或版本前先结束后台任务。

## Codex 组件

sandbox/build.py 校验 Codex 源码归档的 SHA-256，按 sandbox/Cargo.lock 在 FH_WORK 下构建。
应用只携带编译好的 freehand-codex-sandbox。组件使用 macOS Seatbelt，网络策略由同一权限配置决定。
上游 Guardian 的提示、策略、上下文、返回解析和工具描述在构建时链接或从固定源文件直接引入。
当前对话的审批通过匿名管道调用同一个组件的 `--reviewer`，由上游 ReviewerPool 管理复用与分支。
登录凭据和网络连接留在 Freehand 主进程。Web UI 复用原有任务状态行，状态内容由 Codex TUI 的
`PendingGuardianReviewStatus` 生成。升级时同时检查 `sandbox/build.rs` 引用的状态结构和前缀规则。
更新 Codex 时，先改源码提交及校验值，核对 build.rs 和 src/tools.rs 引用的上游路径及接口。
在 FH_WORK/adapter 内重新解析锁文件并复制回 sandbox/Cargo.lock，最后运行以上整套验证。

## 手动更新

1. 在临时分支合入选定的上游版本。比较 `desktop/preload.js` 和 `desktop/main.js` 的语义及参数，
   同时检查 Web UI 的认证、附件、草稿和快捷键调用。`tests/bridge.test.js` 会核对入口名称和类型。
2. 核对 CLI 版本、守护进程的启动和停止协议、应用标识及依赖锁。同步更新 `tauri.conf.json` 和
   `Cargo.toml` 版本及 `Cargo.lock`。在 Apple Silicon 上运行上述验证。
3. 需要云端构建时，将已验证的候选提交推送到个人 Fork 的 `release/tauri-*` 分支。
   `.github/workflows/tauri-release.yml` 会在 Apple Silicon 上运行验证并上传 ZIP 和校验文件。
   若默认分支已有该工作流，可在 `tauri-permissions` 分支上手动运行，并选择创建预发布草稿。
4. 发布前核对运行对应的提交及校验文件。使用 `tauri-v*` 标签并在 Release 中注明上游提交。
   公开发布由维护者手动执行。工作流不合并上游，应用不自动更新。
