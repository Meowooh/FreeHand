"""Bind a Freehand workspace to Codex's macOS SandboxManager and managed network proxy."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import sys
import tempfile

if __package__:
    from . import auth, codex_native, decisions
else:
    import auth, codex_native, decisions

@dataclass(frozen=True, repr=False)
class _Sandbox:
    project: Path | None
    install: Path
    runner: Path
    private: Path
    ipc: dict
    hosts: tuple[str, ...]
    network_access: bool


_active: _Sandbox | None = None
_CA = Path("/opt/homebrew/etc/ca-certificates/cert.pem")
_PATH = "/Library/Developer/CommandLineTools/usr/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"


def active():
    return _active is not None


def network_access():
    return _active.network_access if active() else None


def validate_project(path: Path, install: Path, *, web_workspace=False) -> Path:
    root = path.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("请选择项目文件夹")
    state = auth.home().resolve()
    # No-project chats are assigned a single managed folder by session.create.
    managed = (web_workspace and root == path and root.parent == state / "workspaces"
               and re.fullmatch(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{6}", root.name) is not None)
    if (not managed and (root.is_relative_to(state) or state.is_relative_to(root))) or root.is_relative_to(install):
        raise ValueError("项目不能与 Freehand 的应用或配置目录重叠")
    return root


@contextmanager
def session(project, install, runner, reviewer, *, hosts=(), network_access=False, interactive=False):
    global _active
    if _active is not None or sys.platform != "darwin":
        raise RuntimeError("无效的沙箱会话")
    if (runner != codex_native.directory() / codex_native.NAME or not os.access(runner, os.X_OK)
            or not Path("/usr/bin/sandbox-exec").is_file()):
        raise RuntimeError("找不到 Codex 沙箱或 macOS Seatbelt")
    codex_native.catalog()
    root = validate_project(project, install) if project is not None else None
    with tempfile.TemporaryDirectory(prefix="fh-codex-", dir="/private/tmp") as directory:
        private = Path(directory)
        with decisions.broker(private, reviewer, interactive=interactive) as ipc:
            _active = _Sandbox(root, install, runner, private, ipc, tuple(hosts), network_access)
            try:
                yield
            finally:
                _active = None


def prefixes(selection, root):
    if selection is not None and selection.panel is not None:
        return selection.panel.prefixes(root)
    return []


def instructions(selection, root):
    if not active() or selection.mode == "full":
        return ""
    cwd = Path(root or Path.cwd()).resolve()
    rules = tuple(tuple(p) for p in prefixes(selection, cwd))
    return _instructions(str(cwd), rules, network_access(), selection.mode, tempfile.gettempdir())


@lru_cache(maxsize=32)
def _instructions(cwd, rules, network, mode, tmpdir):
    return codex_native.invoke("instructions", {"cwd": cwd, "prefixes": rules, "network_access": network,
                                                "reviewer": "auto_review" if mode == "auto" else "user"})


def _options(args, root):
    mode = args.get("sandbox_permissions") or "use_default"
    if mode not in ("use_default", "with_additional_permissions", "require_escalated"):
        raise ValueError("invalid sandbox_permissions")
    justification = args.get("justification") or None
    if justification and not isinstance(justification, str):
        raise ValueError("invalid justification")
    prefix = args.get("prefix_rule") or None
    if prefix and (not isinstance(prefix, list) or not all(isinstance(word, str) and word for word in prefix)):
        raise ValueError("invalid prefix_rule")
    extra = args.get("additional_permissions") or {}
    if not isinstance(extra, dict) or set(extra) - {"file_system", "network"}:
        raise ValueError("invalid additional_permissions")
    files, net = extra.get("file_system") or {}, extra.get("network") or {}
    if not isinstance(files, dict) or set(files) - {"read", "write"}:
        raise ValueError("invalid file_system permissions")
    if not isinstance(net, dict) or set(net) - {"enabled"} or not isinstance(net.get("enabled", False), bool):
        raise ValueError("invalid network permissions")
    paths = {}
    for kind, names in files.items():
        if not names:
            continue
        if not isinstance(names, list) or not all(isinstance(s, str) and s and "\0" not in s for s in names):
            raise ValueError("invalid file_system paths")
        paths[kind] = [str((root / name).resolve()) for name in names]
    # Old chats may replay the former single-file field. All new calls use the Codex schema.
    legacy = args.get("write_file")
    if isinstance(legacy, str) and legacy.strip() and mode == "use_default":
        path = (root / legacy).resolve()
        if not path.is_relative_to(root):
            paths["write"] = [str(path)]
            mode = "with_additional_permissions"
    grant = {}
    if paths:
        grant["file_system"] = paths
    if net.get("enabled"):
        grant["network"] = {"enabled": True}
    if bool(grant) != (mode == "with_additional_permissions"):
        raise ValueError("additional_permissions requires with_additional_permissions")
    return {"sandbox_permissions": mode, "additional_permissions": grant or None, "justification": justification,
            "prefix_rule": prefix if mode == "require_escalated" else None}


def _make_job(root, script, *, workdir=None, terminal=False, reviewer=False, tty=False, shell=None, login=False):
    if not active():
        raise RuntimeError("未启动沙箱")
    sandbox = _active
    root = validate_project(root, sandbox.install, web_workspace=sandbox.project is None)
    if (sandbox.project is not None and sandbox.project != root) or not sandbox.private.is_dir():
        raise ValueError("会话工作目录与启动项目不同")
    if "\0" in script:
        raise ValueError("NUL in command")
    # Only the native host receives the review socket. No bearer token or Freehand login in the child.
    state = auth.home().resolve()
    private_paths = [sandbox.private, state / "auth.json", state / "web.guard.json", state / "command-grants.json",
                     state / "guard.json"]
    env = {"PATH": _PATH, "LANG": "en_US.UTF-8", "HOME": str(Path.home()), "TMPDIR": tempfile.gettempdir(),
           "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0", "SHELL": shell or "/bin/bash"}
    if _CA.is_file():
        env["CURL_CA_BUNDLE"] = str(_CA)
    if terminal or tty:
        env.update(TERM="xterm-256color", COLORTERM="truecolor")
    return {"project": str(root), "cwd": str(workdir or root), "command": script, "env": env,
            "deny_read": list(map(str, private_paths)), "hosts": sandbox.hosts,
            "network_access": sandbox.network_access, "terminal": terminal,
            "reviewer": reviewer, "tty": tty, "shell": shell, "login": login}


def _launch(job):
    with tempfile.NamedTemporaryFile(mode="w", prefix="job-", dir=_active.private, delete=False) as f:
        json.dump(job, f)
    return [str(_active.runner), f.name], job["env"]


def investigation(project, script, **options):
    # No broker, approval prefixes, or permission overrides can enter the reviewer's job.
    return _launch(_make_job(Path(project), script, reviewer=True, **options))


def command(cwd, script, output=None, *, task="", args=None, bound=None, terminal=False, reviewer=None,
            selection=None, manual=False):
    if not cwd or not active():
        raise RuntimeError("未启动沙箱或缺少项目路径")
    ipc = _active.ipc
    job = _make_job(Path(cwd), script, terminal=terminal)
    root = Path(job["project"])
    if (bound is not None and root != Path(bound).resolve(strict=True)
            or _active.project is None and output is not None and bound is None):
        raise ValueError("会话项目与执行路径不一致")
    if terminal:
        return _launch(job)
    reviewer = selection.mode if selection is not None else reviewer or "auto"
    if reviewer not in ("ask", "auto"):
        raise ValueError("无效的审批设置")
    options = _options(args or {}, root)
    context = decisions.evidence(root, script, task)
    if context:
        context.update(options, cwd=str(root), revision=selection.revision if selection else 0, manual=manual)
    elif not ipc["interactive"] and codex_native.invoke("inspect", {"command": script, **options})["prompt"]:
        raise ValueError("缺少可审核的任务信息且未获本机确认")
    job["broker"] = {**ipc, "reviewer": reviewer, "project": str(root), "context": context,
                     "selection": selection.id if selection else None}
    job.update(options)
    job["prefixes"] = prefixes(selection, root)
    if options["sandbox_permissions"] == "require_escalated":
        job["request"] = {"kind": "command", "reason": "在沙箱外执行命令"}
    elif options["additional_permissions"]:
        job["request"] = {"kind": "command", "reason": "为本次命令追加权限"}
    return _launch(job)
