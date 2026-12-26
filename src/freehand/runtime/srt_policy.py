"""macOS sandbox policy for the CLI, desktop and web worker."""
from __future__ import annotations

import json
import os
import hashlib
import re
import shlex
if __package__:
    from . import decisions, impact
else:
    import decisions, impact
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

_NODE = Path("/opt/homebrew/bin/node")
_TOOLS = "/Library/Developer/CommandLineTools"
_BREW_CA = Path("/opt/homebrew/etc/ca-certificates/cert.pem")
_CA = str(_BREW_CA.resolve()) if _BREW_CA.is_file() else "/private/etc/ssl/cert.pem"
_PATH = f"{_TOOLS}/usr/bin:/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin"
_READ = [
    "/bin", "/sbin", "/usr/bin", "/usr/sbin", "/usr/lib", "/usr/libexec", "/usr/share",
    "/System/Library", "/dev", "/private/var/db/dyld", "/private/var/select",
    "/private/etc/ssl/openssl.cnf", "/private/etc/ssl/cert.pem", _CA,
    "/private/etc/localtime", "/private/var/db/timezone",
    "/Library/Apple", _TOOLS, "/Applications/Xcode.app/Contents",
    "/opt/homebrew/bin", "/opt/homebrew/Cellar", "/opt/homebrew/opt", "/opt/homebrew/lib",
]
_PRIVATE = ["**/" + name for name in (
    ".env", ".env.*", ".aws", ".ssh", ".gnupg", ".freehand", ".netrc", ".npmrc",
    ".pypirc", ".git-credentials", ".kube", "*.pem", "*.key", "id_rsa", "id_ed25519",
)]
_active = None


def active():
    return _active is not None


def validate_project(path: Path, install: Path, *, web_workspace=False) -> Path:
    root = path.resolve(strict=True)
    home = Path.home().resolve()
    state = Path(os.environ.get("FREEHAND_HOME") or home / ".freehand").resolve()
    if not root.is_dir() or any(c in str(root) for c in "*?[]{}\\\n\r"):
        raise ValueError("请选择一个路径不含通配符的项目目录")
    if len(root.parts) < 4 or home.is_relative_to(root) or root in {
        home / k for k in ("Documents", "Desktop", "Downloads", "workspace", "Library")
    }:
        raise ValueError("范围过大，请进入一个具体的项目目录")
    # A no-project web chat is allocated one canonical directory by
    # session.create. Never grant its parent, any other state, or a review root.
    managed = (web_workspace and root == path and root.parent == state / "workspaces"
               and re.fullmatch(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{6}", root.name) is not None)
    parts = state.parent.parts if managed else root.parts
    if root.is_relative_to(home / "Library") or any(x.startswith(".") for x in parts):
        raise ValueError("请勿从个人配置目录启动")
    protected = [install, Path(sys.prefix).resolve(), Path(__file__).resolve().parents[2]]
    if not managed:
        protected.append(state)
    for item in protected:
        if root.is_relative_to(item) or item.is_relative_to(root):
            raise ValueError("项目不能与 Freehand 的程序、策略或会话目录重叠")
    if (root.is_relative_to("/private") and not root.is_relative_to("/private/tmp")) or root.parts[1] in {
        "System", "usr", "Library", "opt", "Applications", "bin", "sbin", "dev", "etc"
    }:
        raise ValueError("拒绝使用系统或工具目录")
    return root



def host_pattern(value):
    value = value.lower()
    if not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", value):
        raise ValueError("预授权仅支持准确的 HTTPS 域名")
    if value.endswith((".localhost", ".local", ".internal", ".home", ".lan")):
        raise ValueError("不允许本机或内网目标")
    return value + ":443"


@contextmanager
def session(project, install, srt, reviewer, *, hosts=(), review_roots=(), interactive=False):
    global _active
    if _active is not None or sys.platform != "darwin":
        raise RuntimeError("无效的沙箱会话")
    runner = srt
    entry = install / "node_modules/@anthropic-ai/sandbox-runtime/dist/cli.js"
    if not all(p.is_file() for p in (_NODE, runner, entry, Path("/usr/bin/sandbox-exec"))):
        raise RuntimeError("缺少 Node、SRT、执行器或 sandbox-exec")
    root = validate_project(project, install) if project is not None else None
    roots = [validate_project(Path(p), install) for p in review_roots]
    allowed = [host_pattern(h) for h in hosts]
    with tempfile.TemporaryDirectory(prefix="fhs-", dir="/private/tmp") as temp:
        private = Path(temp)
        with decisions.broker(private, reviewer, interactive=interactive) as ipc:
            _active = root, install, runner, private, ipc, reviewer, roots, allowed
            try:
                yield
            finally:
                _active = None


def extra_access(args, root, roots):
    # Some providers fill every optional string with "". Only a real path requests access.
    requested = []
    for key in ("read_file", "write_file"):
        name = args.get(key)
        if name is None or (isinstance(name, str) and not name.strip()):
            continue
        if not isinstance(name, str) or any(c in name for c in "*?[]{}\\\n\r\0"):
            raise ValueError("expected an exact file path")
        path = Path(name)
        candidate = root / path
        if candidate.is_relative_to(root) and ".." not in path.parts:
            # A redundant project hint never adds a grant. The sandbox still protects
            # sensitive files, .git writes and symlinks that point outside the project.
            if not candidate.resolve().is_relative_to(root):
                raise ValueError("project path points outside the sandbox")
            continue
        requested.append((key, path))
    if not requested:
        return None
    # A single, existing regular file. Never broaden an exception to its parent.
    if len(requested) != 1:
        raise ValueError("request one exact external file only")
    mode, path = requested[0]
    if not path.is_absolute() or any(
            x.startswith(".") or x.lower().endswith((".key", ".pem", ".p12", ".pfx"))
            or x.lower() in ("id_rsa", "id_ed25519") for x in path.parts):
        raise ValueError("hidden, wildcard or sensitive paths are never granted")
    if not any(path.is_relative_to(folder) for folder in roots):
        raise ValueError("outside configured --review-root directories")
    if path.resolve(strict=True) != path or not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError("external file must be an existing canonical regular file")
    return {"kind": "file_read" if mode == "read_file" else "file_write", "path": str(path)}


def access_note():
    if _active is None:
        return ""
    *_, roots, hosts = _active
    root_note = ("External file review roots: " + json.dumps(list(map(str, roots)))
                 if roots else "External files are disabled.")
    return "\n" + root_note + " Pre-authorized HTTPS hosts: " + json.dumps(hosts) + ".\n"


def command(cwd, script, output=None, *, task="", args=None, bound=None, terminal=False, reviewer=None, selection=None,
            manual=False):
    if _active is None:
        raise RuntimeError("未启动沙箱")
    if selection is not None:
        reviewer = selection.mode
    elif reviewer is None:
        reviewer = "auto"
    if reviewer not in ("ask", "auto"):
        raise ValueError("无效的审批设置")
    fixed, install, runner, private, ipc, service, roots, hosts = _active
    if not cwd:
        raise ValueError("缺少项目路径")
    root = validate_project(Path(cwd), install, web_workspace=fixed is None)
    if fixed is not None and root != fixed:
        raise ValueError("会话工作目录与启动项目不同")
    if bound is not None and root != Path(bound).resolve(strict=True):
        raise ValueError("会话项目与执行路径不一致")
    if fixed is None and output is not None and bound is None:
        raise ValueError("未绑定桌面会话的项目")
    if not private.is_dir() or private.is_relative_to(root) or root.is_relative_to(private):
        raise ValueError("私有审批目录不可用")
    if "\0" in script:
        raise ValueError("NUL in command")
    extra = extra_access(args or {}, root, roots)
    context = decisions.evidence(root, script, task)
    if context:
        context.update(revision=selection.revision if selection else 0, manual=manual)
    binding = {"reviewer": reviewer, "project": str(root), "selection": selection.id if selection else None}
    reason = impact.classify(script)
    if reason:
        if not context and not ipc["interactive"]:
            raise ValueError(f"缺少可审核的任务信息且未获本机确认，已拒绝{reason}")
        # This existing in-project approval point uses the same reviewer as an SRT request.
        if reviewer == "ask" and (selection is None or selection.panel is None):
            impact.confirm(root, script, interactive=ipc["interactive"], selection=selection)
        else:
            req = {**binding, "context": context, "request": {"kind": "command", "reason": reason}}
            approved, why = decisions.adjudicate(service, req, interactive=ipc["interactive"])
            if not approved:
                raise ValueError(f"已拒绝{reason} ({why})")
    # Separate scratch trees for different projects in the desktop service.
    scratch = private / hashlib.sha256(os.fsencode(root)).hexdigest()[:16]
    scratch.mkdir(mode=0o700, exist_ok=True)
    if scratch.is_symlink() or not scratch.is_dir():
        raise ValueError("无效的临时目录")
    reads = [*_READ, str(root), str(scratch)]
    if output is not None:
        if output.is_symlink() or any(c in str(output) for c in "*?[]{}"):
            raise ValueError("不安全的日志路径")
        reads.append(str(output.resolve()))
    # File exceptions never combine with network access. PTYs have no single command to review.
    offline = terminal or extra is not None
    # The system CA bundle is /private/etc/ssl/cert.pem. Restrict the PEM
    # deny to writable trees so it does not override this trusted read.
    excluded = [item for item in _PRIVATE if item != "**/*.pem"]
    for tree in (root, scratch):
        excluded.extend([str(tree / "*.pem"), str(tree / "**/*.pem")])
    config = {
        "filesystem": {"denyRead": ["/", *excluded], "allowRead": reads,
                       "allowWrite": [str(root), str(scratch)],
                       "denyWrite": [*_PRIVATE, "**/.git", "/private/tmp/claude", "/tmp/claude"]},
        "network": {"allowedDomains": [] if offline else hosts, "deniedDomains": [],
                    "strictAllowlist": offline, "allowLocalBinding": False,
                    "deniedResolvedAddresses": ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
                                                "100.64.0.0/10", "fc00::/7"]},
    }
    env = {"PATH": _PATH, "LANG": "en_US.UTF-8", "HOME": str(private),
           "CURL_CA_BUNDLE": _CA, "SSL_CERT_FILE": _CA, "GIT_SSL_CAINFO": _CA,
           "REQUESTS_CA_BUNDLE": _CA,
           "TMPDIR": str(private), "CLAUDE_CODE_TMPDIR": str(scratch),
           "GIT_OPTIONAL_LOCKS": "0", "GIT_CONFIG_GLOBAL": "/dev/null",
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}
    if terminal:
        env.update(TERM="xterm-256color", COLORTERM="truecolor")
    inner = 'export HOME="$TMPDIR"; exec /bin/bash --noprofile --norc '
    inner += "-i" if terminal else "-c " + shlex.quote(script)
    # Only the trusted JS wrapper reads this file, then unlinks it before launching Bash.
    with tempfile.NamedTemporaryFile(mode="w", prefix="job-", dir=private, delete=False) as f:
        json.dump({"config": config, "command": inner, "extra": extra,
                   "broker": {**ipc, **binding}, "context": context, "terminal": terminal}, f)
    return [str(_NODE), str(runner), f.name], env
