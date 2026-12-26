"""In-memory chat permissions and local, one-time macOS approvals."""
from __future__ import annotations

import json
from contextlib import contextmanager
import sys
import os
from pathlib import Path
import subprocess
import threading
import unicodedata
import weakref

if __package__:
    from . import osutil
else:
    import osutil

LABELS = {"ask": "询问我", "auto": "替我决定", "full": "完全访问"}
ROWS = [
    ("询问我", "额外权限由你批准"),
    ("替我决定", "自动审批，拿不准时询问你"),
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


def prepare(mode):
    if mode != "full" and _protect is not None:
        _protect()
    if mode == "auto" and _reviewer is not None:
        _reviewer.retry()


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


def dialog(title, message, button):
    if len(message) > 1100 or not _dialog_lock.acquire(blocking=False):
        return False
    try:
        result = subprocess.run(
            ["/usr/bin/osascript", "-l", "JavaScript", "-e", _DIALOG],
            input=json.dumps(dict(title=title, message=message, button=button)).encode(),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=49,
            env={"PATH": "/usr/bin:/bin", "HOME": str(Path.home())})
        return result.returncode == 0 and result.stdout.strip() == b"approved"
    except (OSError, subprocess.SubprocessError):
        return False
    finally:
        _dialog_lock.release()


def confirm_full(project):
    return dialog("Freehand · 切换到完全访问？",
                  "本会话的模型命令和 ! 命令将以你的权限运行，可联网、读取和删除项目外文件。"
                  "仅在信任项目和任务时继续。\n\n项目\n" + display_text(str(project)),
                  "开启完全访问")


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


def ask(context, request, project, *, uncertain=False, outage=""):
    if not context or not context.get("command") or not project:
        return False, "missing or sensitive command context"
    kind = request["kind"]
    if kind == "network":
        target = f"访问 {request['host']}:{request['port']}"
    elif kind in ("file_read", "file_write"):
        target = ("读取 " if kind == "file_read" else "读写 ") + display_text(request["path"])
    else:
        return False, "unsupported permission"
    message = (f"仅允许本条命令及其子进程{target}？\n\n项目\n{display_text(project)}"
               f"\n\n命令\n{display_text(context['command'])}")
    if outage:
        message = f"{outage}。已切换为「询问我」，沙箱仍开启。恢复后可重新选择「替我决定」。\n\n" + message
    if len(message) > 1100:
        if outage:
            dialog("Freehand · 自动审批不可用", f"{outage}。已切换为「询问我」。命令过长，本次已拒绝。", "知道了")
        return False, "command too long to display safely"
    title = "Freehand · 自动审批无法确定，请你决定" if uncertain else "Freehand · 请求额外权限"
    if outage:
        title = "Freehand · 自动审批不可用"
    if dialog(title, message, "允许这一次"):
        return True, "approved"
    return False, "declined or local approval unavailable"
