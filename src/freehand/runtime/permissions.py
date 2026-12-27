"""Chat permissions. Desktop requests use the chat's approval panel, CLI uses macOS."""
from __future__ import annotations

import json
from contextlib import contextmanager
import sys
import os
from pathlib import Path
import secrets
import subprocess
import threading
import unicodedata
import weakref

if __package__:
    from . import codex_native, codex_sandbox, osutil, shellenv
else:
    import codex_native, codex_sandbox, osutil, shellenv

LABELS = {"ask": "询问我", "auto": "替我决定", "full": "完全访问"}
ROWS = [
    ("询问我", "项目沙箱，额外权限由你批准"),
    ("替我决定", "项目沙箱，额外权限由 Guardian 审批"),
    ("完全访问", "关闭命令沙箱和审批"),
]
_dialog_lock = threading.Lock()


_default = "auto" if sys.platform == "darwin" else "full"
_protect = None
_reviewer = None


@contextmanager
def launch(mode, protect, reviewer=None):
    global _default, _protect, _reviewer
    if mode not in LABELS:
        raise ValueError("无效的权限选项")
    previous = _default, _protect, _reviewer
    _default, _protect, _reviewer = mode, protect, reviewer
    try:
        yield
    finally:
        _default, _protect, _reviewer = previous


def review_generation():
    return _reviewer.generation if _reviewer is not None else 0


def watch_review(callback):
    if _reviewer is not None:
        _reviewer.on_pause = weakref.WeakMethod(callback)


def default_mode():
    if _default == "auto" and _reviewer is not None and _reviewer.interactive and _reviewer.paused:
        return "ask"
    return _default


def backend_identity():
    # An old desktop server may still have work in flight on a different plugin.
    mode = default_mode()
    plugins = {} if mode == "full" else {k: v.name for k, v in codex_native.selected().items()}
    return json.dumps([mode, plugins], sort_keys=True).encode()


def sandbox_active():
    return codex_sandbox.active()


def terminal_command(cwd):
    if default_mode() == "full" and not sandbox_active():
        return None
    return codex_sandbox.command(cwd, "", terminal=True)


def prepare(mode):
    if mode != "full" and _protect is not None:
        _protect()
    if mode == "auto" and _reviewer is not None:
        _reviewer.retry()


def prewarm(selection, root):
    if _reviewer is not None and root and selection.mode == "auto":
        _reviewer.prewarm(selection, root)


class Selection:
    """One choice in one chat. Invalidate it on a switch, even if the user later switches back."""

    _active = weakref.WeakValueDictionary()

    def __init__(self, mode, previous=None, *, session_dir=None):
        self._mode = mode
        self._generation = review_generation()
        self.lock = threading.RLock()
        self.changed = False
        self.dialog = None
        self.session_dir = previous.session_dir if previous is not None else session_dir
        self.panel = previous.panel if previous is not None else None
        self.pool = None
        self.warming = None
        self.revision = 0
        self._full = previous._full if previous is not None else weakref.WeakSet()
        self.id = secrets.token_hex(16)
        self._active[self.id] = self

    @property
    def mode(self):
        # Retrying review in one chat must not re-enable it in other affected chats.
        if self._mode == "auto" and self._generation != review_generation():
            return "ask"
        return self._mode

    @classmethod
    def lookup(cls, ident):
        return cls._active.get(ident)

    def switch(self, mode):
        if mode not in LABELS:
            raise ValueError("无效的权限选项")
        if mode == self.mode:
            return self
        prepare(mode)
        with self.lock:
            replacement = Selection(mode, self)
            self.changed = True
            self.cancel_approval()
            return replacement

    def configure_bash(self, spec):
        if self.mode == "full":
            spec["description"] = spec["description"].replace(
                "inside the Codex workspace-write sandbox", "as the current user without a sandbox")
        elif sandbox_active():
            spec["parameters"]["properties"].update(codex_native.catalog()["approval_parameters"])

    def prompt(self, base, root):
        # Grants and reviewer availability can change between model calls.
        instructions = codex_sandbox.instructions(self, root)
        return base + "\n" + instructions if instructions else base

    def agent_command(self, cwd, command, output, *, task, args, bound, session, env_policy):
        if self.mode != "full":
            return codex_sandbox.command(cwd, command, output, task=task, args=args, bound=bound, selection=self)
        if not cwd or (bound and Path(cwd).resolve(strict=True) != bound):
            raise ValueError("会话项目与执行路径不一致")
        env = shellenv.filter_env(dict(os.environ), env_policy)
        env["FREEHAND_SESSION"] = str(session)
        return original_bash(command, env)

    def manual_command(self, cwd, command):
        if self.mode == "full":
            return original_bash(command)
        return codex_sandbox.command(cwd, command, selection=self, manual=True,
                                     task="Manual shell command requested directly by the user: " + command)

    def release_reviewer(self):
        with self.lock:
            self.revision += 1
            pool, self.pool = self.pool, None
        if pool is not None:
            pool.close()

    def cancel_approval(self):
        self.release_reviewer()
        if self.panel is not None:
            self.panel.cancel()
        if self.dialog is not None:
            try:
                self.dialog.kill()
            except OSError:
                pass

    def start(self, *args, **kwargs):
        # Serialize the spawn only. A running command retains its original OS sandbox.
        with self.lock:
            if self.changed:
                raise RuntimeError("权限已切换，旧命令未启动。")
            proc = osutil.popen(*args, **kwargs)
            if self.mode == "full":
                self._full.add(proc)
            return proc

    def running_full(self):
        return any(p.returncode is None for p in self._full)


def display_text(text):
    # Do not allow control codes or right-to-left overrides to hide parts of a command.
    return "".join(c if unicodedata.category(c) not in {"Cc", "Cf", "Zl", "Zp"}
                   else ascii(c)[1:-1] for c in text)


# Static program. The proposed command is data on stdin, never source code or argv.
_DIALOG = """
ObjC.import("Foundation")
const data = $.NSFileHandle.fileHandleWithStandardInput.readDataToEndOfFile
const q = JSON.parse(ObjC.unwrap($.NSString.alloc.initWithDataEncoding(data, $.NSUTF8StringEncoding)))
const app = Application.currentApplication()
app.includeStandardAdditions = true
const result = app.displayDialog(q.message, {
  withTitle: q.title, buttons: ["拒绝", q.button], defaultButton: "拒绝",
  cancelButton: "拒绝", givingUpAfter: 45, withIcon: "caution"
})
result.gaveUp !== true && result.buttonReturned === q.button ? "approved" : "denied"
"""


def dialog(title, message, button, *, selection=None):
    if len(message) > 1100 or not _dialog_lock.acquire(blocking=False):
        return False
    try:
        payload = json.dumps(dict(title=title, message=message, button=button)).encode()
        with subprocess.Popen(
                ["/usr/bin/osascript", "-l", "JavaScript", "-e", _DIALOG],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env={"PATH": "/usr/bin:/bin", "HOME": str(Path.home())}) as proc:
            if selection is not None:
                with selection.lock:
                    if selection.changed:
                        proc.kill()
                        return False
                    selection.dialog = proc
            try:
                output, _ = proc.communicate(payload, timeout=49)
                return (proc.returncode == 0 and output.strip() == b"approved"
                        and (selection is None or not selection.changed))
            except subprocess.TimeoutExpired:
                proc.kill()
                return False
            finally:
                if selection is not None:
                    with selection.lock:
                        selection.dialog = None
    except (OSError, subprocess.SubprocessError):
        return False
    finally:
        _dialog_lock.release()


def original_bash(command, env=None):
    env = dict(os.environ) if env is None else env
    for name in ("FREEHAND_BIN", "FREEHAND_DECISIONS_API_KEY", "FREEHAND_GUARD_REVIEWER",
                 "FREEHAND_GUARD_LAUNCHER", "FREEHAND_GUARD_INSTANCE"):
        env.pop(name, None)
    shell = osutil.find_bash()
    if shell is None and osutil.WINDOWS:
        raise FileNotFoundError(osutil.NO_BASH)
    env = osutil.bash_env(env)
    return osutil.bash_argv(shell or "bash", command, env), env


def details(context):
    lines = []
    if context.get("justification"):
        lines.append(display_text(context["justification"]))
    extra = context.get("additional_permissions") or {}
    for access, label in (("read", "读取"), ("write", "读写")):
        for path in extra.get("file_system", {}).get(access, []):
            lines.append(label + " " + display_text(path))
    if extra.get("network", {}).get("enabled"):
        lines.append("本次命令允许联网")
    return "\n".join(lines)


def ask(context, request, project, *, uncertain=False, outage="", selection=None, connected=None):
    if not context or not context.get("command") or not project:
        return False, "missing or sensitive command context"
    kind = request["kind"]
    if selection is not None and selection.panel is not None:
        return selection.panel.ask(selection, context, request, project, outage=outage,
                                   uncertain=uncertain, connected=connected)
    if kind == "network":
        target = f"访问 {request['host']}:{request['port']}"
    elif kind == "command":
        target = request["reason"]
    elif kind in ("file_read", "file_write"):
        target = ("读取 " if kind == "file_read" else "读写 ") + display_text(request["path"])
    else:
        return False, "unsupported permission"
    message = (f"允许{target}？\n{details(context)}\n项目\n{display_text(Path(project).name or str(project))}"
               f"\n\n命令\n{display_text(context['command'])}")
    if outage:
        message = f"{outage}。已切换为「询问我」，沙箱仍开启。恢复后可重新选择「替我决定」。\n\n" + message
    if len(message) > 1100:
        if outage:
            dialog("Freehand · 自动审批不可用", f"{outage}。已切换为「询问我」。命令过长，本次已拒绝。", "知道了",
                   selection=selection)
        return False, "command too long to display safely"
    title = "Freehand · 自动审批无法确定，请你决定" if uncertain else "Freehand · 请求额外权限"
    if outage:
        title = "Freehand · 自动审批不可用"
    if dialog(title, message, "允许这一次", selection=selection):
        return True, "approved"
    return False, "declined or local approval unavailable"
