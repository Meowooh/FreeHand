"""Desktop adapter for Guardian. Only a live prompt can create a remembered grant."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import secrets
import shlex
import threading
import time
import weakref

from freehand import session
from freehand.runtime import auth, codex_native, codex_sandbox, decisions, guardian, permissions


def review_messages(entries):
    for item in entries:
        kind = item["kind"]
        if kind in ("user", "assistant") and not item.get("partial"):
            yield kind, item["text"]
            continue
        result = item.get("result")
        args = item.get("args") or {}
        if not result or args.get("_partial"):
            continue
        if kind == "bash" and isinstance(args.get("command"), str):
            # Freehand stores raw stdout in a separate file. Do not follow a
            # path from the journal, or give tool output user provenance.
            record = {"cmd": args["command"], "exit_code": result.get("exit_code"),
                      "killed": result.get("killed", False)}
            yield "bash", json.dumps(record, ensure_ascii=False)
        elif kind == "request_user_input" and args.get("wait") is True:
            # Only blocking replies arrive as tool results. Nonblocking replies
            # are delivered by Questions.answer as ordinary user messages.
            data = json.loads(result.get("result") or "{}")
            if data.get("status") == "answered":
                yield "answer", json.dumps(data["answers"], ensure_ascii=False)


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
            "network_access": codex_sandbox.network_access(),
            "rules": [{"id": key, "project": rule["project"], "target": rule["target"],
                       "command": bool(rule.get("prefix"))}
                      for key, rule in _saved().items() if isinstance(rule, dict)
                      and all(isinstance(rule.get(k), str) for k in ("project", "target"))]}


def revoke(key):
    if not isinstance(key, str):
        raise session.SettingsError("请选择一条项目授权。")
    _update(key)


def _target(request):
    if request["kind"] == "network":
        protocol = request.get("protocol", "")
        standard = {"https": 443, "http": 80}.get(protocol) == request["port"]
        label = "" if not protocol or standard else protocol + "://"
        return f"{label}{request['host']}:{request['port']}"
    return request["reason"]


def _network_key(project, request):
    # Existing HTTPS/443 and HTTP/80 grants retain their previous identities.
    return _rule_id(project, _target(request))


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
        self.reviews = {}
        self.review_status = None
        self.grants = set()
        self.command_grants = {}

    def prefixes(self, project):
        try:
            with self.lock:
                rules = dict(self.command_grants)
            for key, item in _saved().items():
                if isinstance(item, dict) and item.get("prefix"):
                    rules[key] = item["prefix"]
            return [p for key, p in rules.items() if isinstance(p, list) and all(isinstance(w, str) for w in p)
                    and _rule_id(project, p) == key]
        except (OSError, session.SettingsError):
            return []

    def remembered(self, project, request):
        if request["kind"] != "network":
            return False
        try:
            key = _network_key(project, request)
            with self.lock:
                if key in self.grants:
                    return True
            return key in _saved()
        except (OSError, session.SettingsError):
            return False

    def current(self):
        with self.lock:
            item = next(iter(self.pending.values()), None)
            if item or not self.reviews:
                return item["display"] if item else None
            if self.review_status is None:
                try:
                    self.review_status = codex_native.invoke("review-status", list(self.reviews.values()))
                except (ValueError, RuntimeError):
                    return None
            return self.review_status

    @contextmanager
    def reviewing(self, context, request):
        # PendingGuardianReviewStatus aggregates live actions. It has no approval ID.
        chat = self._chat()
        if chat is None or chat.closed:
            yield
            return
        ident = secrets.token_hex(16)
        detail = context["command"]
        if request["kind"] == "network":
            detail = f"network access to {request['host']}:{request['port']}"
        with self.lock:
            self.reviews[ident] = permissions.display_text(detail)
            self.review_status = None
        try:
            self._emit()
            yield
        finally:
            with self.lock:
                self.reviews.pop(ident, None)
                self.review_status = None
            self._emit()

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
            reviewing = bool(self.reviews)
            self.reviews.clear()
            self.review_status = None
            for item in self.pending.values():
                item["answer"] = "deny"
                item["ready"].set()
        if reviewing:
            self._emit()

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
        prefix = request.get("prefix_rule") if kind == "command" else None
        key = _network_key(project, request) if kind == "network" else _rule_id(project, prefix) if prefix else None
        prefix_label = permissions.display_text(shlex.join(prefix)) if prefix else ""
        ident = secrets.token_hex(16)
        display = {"id": ident, "project": label, "target": target, "kind": kind,
                   "command": permissions.display_text(context["command"]),
                   "prefix": prefix_label, "details": permissions.details(context),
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
                    if prefix:
                        self.command_grants[key] = prefix
                    else:
                        self.grants.add(key)
            if answer == "project":
                try:
                    rule = {"project": label, "target": prefix_label or target}
                    if prefix:
                        rule["prefix"] = prefix
                    _update(key, rule)
                except session.SettingsError as exc:
                    self.notify(str(exc))
                    return False, "could not save rule"
        return (True, "approved") if answer != "deny" else (False, "declined")
