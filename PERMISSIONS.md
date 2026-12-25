# Freehand 权限版 · Apple Silicon Mac

这个个人分支基于 Microsoft FreeHand v0.1.6。它修改了 CLI、桌面主进程和本地服务，仍使用原有的账号、会话和模型配置。
打开 Freehand 直接进入工作区。点击输入框下方、模型旁边显示当前权限的按钮，即可展开选择菜单。
终端直接运行 freehand，使用 /permissions 切换。任务执行中不能切换。

| 命令权限 | 行为 | CLI 显式指定 |
|---|---|---|
| 询问我 | 项目沙箱，可申请的额外权限交给本机 macOS 弹窗 | `freehand --ask` |
| 替我决定 | 同一沙箱，Decisions API 拿不准时转交你确认 | `freehand --auto-review` |
| 完全访问 | 关闭命令沙箱和审批，模型能以当前用户权限联网、读取和删除项目外文件 | `freehand --full-access` |

桌面、CLI 和非交互任务默认使用「替我决定」，启动时不要求选择。切换仅影响当前会话。
桌面和交互 CLI 中，自动审批不确定或置信度不足时会弹出本机授权框，只放行本次申请。
明确拒绝、无效响应、鉴权或额度错误不放行。无人值守的自动审批遇到不确定时也拒绝。
会话中切到「完全访问」需要再次确认。重启后不自动恢复「完全访问」。
切换不会撤销已经完成的操作，也不会重新隔离已经启动的进程。

## 安装和验证

- 目标平台是 Apple Silicon macOS，需要 Homebrew Node.js 22.12 或更新版本位于 `/opt/homebrew/bin/node`。
  应用包含 CLI 和固定版本的 sandbox-runtime。项目沙箱依赖 macOS Seatbelt。
- 从本仓库自己的构建取得 `Freehand.app`。构建为本机临时签名，未经 Apple 公证，不是 Microsoft 官方发行版。
  请验证来源和校验和，把原来的应用备份后将新应用放入 `/Applications`。
- CLI 可直接运行应用内的可执行文件，也可以将 PATH 上的 `freehand` 链接到下方的文件。先备份原有链接。

```sh
mkdir -p "$HOME/.local/bin"
ln -s /Applications/Freehand.app/Contents/Resources/freehand/freehand "$HOME/.local/bin/freehand"
freehand --check-permissions
```

离线自检使用临时项目和模拟审批。已有 Freehand Guard 审批密钥的用户可继续使用原来的钥匙串条目。
如需更新密钥，运行 `freehand --set-decisions-key`，按提示在终端中输入。主模型和审批服务分别配置。
请勿把密钥写入命令行、仓库或工作流。首次选择「替我决定」不会调用真实服务，直到有额外权限请求。

## 权限覆盖范围

- 模型 Bash 和手输 `!` 命令使用当前会话权限。项目内普通读写不需审批，**删除项目文件也可能直接执行**。
  重要文件请另行备份。沙箱不覆盖主进程、编辑器、Git 面板、MCP、快照等其他功能。
- 通过沙箱代理访问新的公网域名（80 或 443 端口）时按域名和端口审批，每条命令单独授权。
  预授权 HTTPS 域名可配置在 `~/.freehand/guard.json` 的 `allow_hosts` 数组中。
  已获批的目标可以接收数据。此功能不会解析 HTTPS 正文。
- 可在同一文件的 `review_roots` 数组中列出允许申请访问的其他项目绝对路径。
  模型必须显式请求一个现有文件。单文件申请获批后仅本条命令可用，同时禁用联网。
  无此配置时不允许额外文件申请。直接越界访问失败后不会自动重跑。
- 自动审核会向 OpenAI 发送任务文字、命令、项目名和权限目标。请避免将秘密写入任务或命令。
  手动审批的并发请求、关闭弹窗、无法完整显示或超过 45 秒均会拒绝。命令自己的超时可能更短。
- 已经打开的集成终端有自己的权限。以沙箱模式启动的后台会为集成终端保持离线隔离。
  如需彻底撤回完全访问，请结束所有任务和终端并完全退出应用。配置了未隔离 hooks 时无法启用沙箱。
- 审批服务不可用可以手动选「询问我」。如果主模型本身不可用，更改命令权限无法恢复模型服务。

## 手动跟进上游

保留 `permissions` 分支中的修改，在本地合并上游需要的发布标签。下方示例中的标签替换为希望跟进的版本。

```sh
git switch permissions
git remote add upstream https://github.com/microsoft/FreeHand.git
git fetch upstream --tags
git merge v0.1.6
```

已有 upstream 时跳过添加远程仓库。处理冲突后复核 Bash、手动命令、权限菜单、桌面服务和打包目录，运行以下检查。

```sh
uv sync --locked --extra dev --python 3.12
npm ci --prefix sandbox --ignore-scripts
uv run --no-sync pytest -q tests/test_permissions.py
node --test tests/desktop_permissions.js
.venv/bin/freehand --check-permissions
cd desktop
npm ci
npm run bundle:cli
npx --no-install electron-builder --mac dir --arm64 --publish never \
  --config.electronDist="$PWD/node_modules/electron/dist" \
  --config.mac.identity=- --config.mac.notarize=false --config.mac.hardenedRuntime=false
```

专用工作流 **Freehand permissions for Mac** 只接受手动触发。在 Actions 里选择 `permissions` 分支运行。
它会生成 ZIP 和 SHA-256 校验文件。勾选 draft 时还会建立预发布草稿，发布需另行确认。
没有自动跟进上游、自动发布或自动安装。上游 README 中的官方安装命令会安装原版。
