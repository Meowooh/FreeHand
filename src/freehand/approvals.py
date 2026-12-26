"""Desktop adapter for Guardian. Only a live prompt can create a remembered grant."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import secrets
import threading
import time
import weakref

from freehand import session
from freehand.runtime import auth, decisions, guardian, permissions


def review_history(selection, context):
    """Reuse Freehand's rewind-aware view of delivered messages, including live steering."""
    if selection.session_dir is None or context.get("manual"):
        return context
    from freehand.control import HistoryIndex

    try:
        index = selection.panel.index if selection.panel is not None else HistoryIndex()
        page = index.page(selection.session_dir, for_review=True)
        messages = page.get("messages", []) if page else []
        last_user = next((text for role, text in reversed(messages) if role == "user"), None)
        if last_user == context["task"]:
            return {**context, "messages": messages, "omitted": bool(page.get("older"))}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    # A standalone task has no interactive journal. Never join it to a different turn.
    return context


def _path():
    return auth.home() / "command-grants.json"


def _saved():
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError()
        return data
    except FileNotFoundError:
        return {}
    except (ValueError, OSError, RecursionError):
        raise session.SettingsError("无法读取已记住的项目授权。") from None


def _update(key, rule=None):
    try:
        with session._settings_lock():
            rules = _saved()
            if rule is None:
                rules.pop(key, None)
            else:
                rules[key] = rule
            session._atomic_write_json(_path(), rules)
    except OSError:
        raise session.SettingsError("无法更新项目授权。") from None


def settings():
    plan = decisions.use_plan()
    return {"source": "plan" if plan else "key" if plan is False else "unavailable",
            "model": guardian.PLAN_MODEL if plan else guardian.KEY_MODEL,
            "rules": [{"id": key, "project": rule["project"], "target": rule["target"]}
                      for key, rule in _saved().items() if isinstance(rule, dict)
                      and all(isinstance(rule.get(k), str) for k in ("project", "target"))]}


def revoke(key):
    if not isinstance(key, str):
        raise session.SettingsError("请选择一条项目授权。")
    _update(key)


def _target(request):
    if request["kind"] == "network":
        return f"{request['host']}:{request['port']}"
    if request["kind"] in ("file_read", "file_write"):
        return permissions.display_text(request["path"])
    return request["reason"]


def _rule_id(root, target):
    # HostApprovalKey in Codex is host/protocol/port. A Freehand project may only
    # reuse its own grant. Folder names alone are neither unique nor stable identities.
    path = Path(root).resolve(strict=True)
    stat = path.stat()
    value = json.dumps([str(path), stat.st_dev, stat.st_ino, target])
    return hashlib.sha256(value.encode()).hexdigest()


class Panel:
    def __init__(self, controller):
        self.index = controller.history_index
        self._chat = weakref.ref(controller)
        self.lock = threading.Lock()
        self.pending = {}
        self.grants = set()

    def remembered(self, project, request):
        if request["kind"] != "network":
            return False
        try:
            key = _rule_id(project, _target(request))
            with self.lock:
                if key in self.grants:
                    return True
            return key in _saved()
        except (OSError, session.SettingsError):
            return False

    def current(self):
        with self.lock:
            item = next(iter(self.pending.values()), None)
            return item["display"] if item else None

    def _emit(self):
        chat = self._chat()
        if chat is not None and not chat.closed:
            with chat.lock:
                chat.emit({"type": "approval", "approval": self.current()})

    def notify(self, message):
        chat = self._chat()
        if chat is not None and not chat.closed:
            chat.emit({"type": "approval_notice", "message": message})

    def cancel(self):
        with self.lock:
            for item in self.pending.values():
                item["answer"] = "deny"
                item["ready"].set()

    def answer(self, ident, answer):
        with self.lock:
            item = self.pending.get(ident) if isinstance(ident, str) else None
            if item is None or item["ready"].is_set() or answer not in item["choices"]:
                raise session.SettingsError("这次审批已结束或选择无效。")
            item["answer"] = answer
            item["ready"].set()

    def ask(self, selection, context, request, project, *, outage="", uncertain=False, connected=None):
        chat = self._chat()
        if chat is None or chat.closed or (connected and not connected()):
            return False, "session closed"
        root = session.project_path(session.info(chat.dir))
        kind = request["kind"]
        target = _target(request)
        label = permissions.display_text(Path(root).name if root else str(project))
        key = _rule_id(project, target) if kind == "network" else None
        ident = secrets.token_hex(16)
        display = {"id": ident, "project": label, "target": target, "kind": kind,
                   "command": permissions.display_text(context["command"]),
                   "outage": outage, "uncertain": uncertain, "remember": bool(key and root)}
        choices = ["deny", "once"]
        if key:
            choices.append("session")
            if root:
                choices.append("project")
        item = {"display": display, "choices": choices, "ready": threading.Event(), "answer": "deny"}
        revision = context.get("revision", selection.revision)
        with self.lock:
            if selection.changed or selection.revision != revision:
                return False, "request superseded"
            self.pending[ident] = item
        try:
            self._emit()
            end = time.monotonic() + 45
            while not item["ready"].wait(.25):
                if chat.closed or time.monotonic() >= end or (connected and not connected()):
                    return False, "request expired"
        finally:
            with self.lock:
                self.pending.pop(ident, None)
            self._emit()
        with selection.lock:
            if selection.changed or selection.revision != revision or chat.closed or (connected and not connected()):
                return False, "request expired"
            answer = item["answer"]
            if answer == "session":
                with self.lock:
                    self.grants.add(key)
            if answer == "project":
                try:
                    _update(key, {"project": label, "target": target})
                except session.SettingsError as exc:
                    self.notify(str(exc))
                    return False, "could not save rule"
        return (True, "approved") if answer != "deny" else (False, "declined")
