"""Trusted parent only. No API keys in child environments or on the review socket."""
from __future__ import annotations

import getpass
import hashlib
import json
import os
import re
import secrets
import select
import socketserver
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
import warnings
from contextlib import contextmanager, nullcontext
from pathlib import Path

if __package__:
    from . import auth, codex_native, guardian, guardian_session, guardian_tools, permissions, providers
else:
    import auth, codex_native, guardian, guardian_session, guardian_tools, permissions, providers

KEY_ENV = "FREEHAND_DECISIONS_API_KEY"
KEYCHAIN = ["-s", "Freehand Guard Decisions", "-a", "freehand-srt"]


def keychain_configured() -> bool:
    """Check only the item metadata. A locked or unavailable keychain is not an empty one."""
    result = subprocess.run(["/usr/bin/security", "find-generic-password", *KEYCHAIN],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            timeout=5)
    if result.returncode == 44:  # errSecItemNotFound (-25300) as a process exit code
        return False
    if result.returncode:
        raise RuntimeError("无法检查钥匙串。")
    return True


def keychain_key() -> str:
    try:
        result = subprocess.run(["/usr/bin/security", "find-generic-password", *KEYCHAIN, "-w"],
                                capture_output=True, stdin=subprocess.DEVNULL, timeout=4)
        return result.stdout.decode().strip() if result.returncode == 0 else ""
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        return ""


def configure_key() -> None:
    # The macOS security -w prompt silently discards bytes after byte 128.
    # Never put the key in process arguments, a shell command or a temporary file.
    os.environ.pop(KEY_ENV, None)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            key = getpass.getpass("OpenAI API Key (输入隐藏): ").strip()
    except (EOFError, KeyboardInterrupt, getpass.GetPassWarning):
        raise RuntimeError("输入已取消或终端不能隐藏输入，未保存。") from None
    save_key(key)


def save_key(key: str, *, replace: bool = True) -> None:
    # security -i reads a line from a private pipe. Accept only a single safe token.
    if not re.fullmatch(r"sk-[A-Za-z0-9_-]{20,509}", key):
        raise ValueError("请输入完整的 sk- 密钥，不要带引号、Bearer 或省略号。未保存。")
    service, account = KEYCHAIN[1], KEYCHAIN[3]
    update = "-U " if replace else ""
    line = f'add-generic-password {update}-s "{service}" -a "{account}" -w {key}\n'
    try:
        result = subprocess.run(["/usr/bin/security", "-i"], input=line.encode("ascii"),
                                capture_output=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        raise RuntimeError("无法写入钥匙串，请检查钥匙串是否已解锁。") from None
    if result.returncode or not secrets.compare_digest(key.encode("ascii"), keychain_key().encode()):
        raise RuntimeError("钥匙串回读与输入不一致，已停止测试。请解锁钥匙串后重试。")


def _error(code, default):
    # Only static labels leave this process. The wire error can echo credentials or input.
    if code in ("insufficient_quota", "credit_balance_exhausted", "subscription_sharing_usage_limit_exceeded",
                "usage_limit_reached"):
        return "HTTP 429 (insufficient_quota)"
    if code == "rate_limit_exceeded":
        return "HTTP 429"
    return default


def _bounded(reply, deadline):
    remaining = 512 * 1024
    while True:
        line = reply.readline(remaining + 1)
        if time.monotonic() > deadline:
            raise TimeoutError()
        if not line:
            return
        remaining -= len(line)
        if remaining < 0:
            raise ValueError("oversized approval stream")
        yield line


class PlanPolicy:
    """Cache only the model's published template/policy, never a token or conversation."""

    def __init__(self):
        self.lock = threading.Lock()
        self.settings = None
        self.owner = None

    def get(self, token):
        with self.lock:
            owner = hashlib.sha256(token.encode()).digest()
            if self.owner != owner:
                self.owner, self.settings = owner, None
            if self.settings is None:
                try:
                    catalog = auth.get_json(auth.RESOURCE + "/models", token, timeout=5)
                    models = catalog.get("models", [])
                    model = next((m for m in models if m.get("slug") == guardian.PLAN_MODEL), {})
                    config = (model.get("model_messages") or {}).get("auto_review") or {}
                    self.settings = {k: config[k] for k in ("policy", "policy_template")
                                     if isinstance(config.get(k), str)}
                except (AttributeError, TypeError, ValueError, OSError):
                    # The bundled Guardian policy is also Codex's fallback for absent metadata.
                    return None
            return self.settings


def ask_api(token, body, *, deadline, thread):
    """Use Freehand's existing plan sign-in on the public Responses endpoint only."""
    plan = body["model"] == guardian.PLAN_MODEL
    try:
        headers = {"Content-Type": "application/json", "User-Agent": auth.USER_AGENT,
                   "Authorization": "Bearer " + token, "session_id": thread}
        if plan:
            headers["Accept"] = "text/event-stream"
        req = urllib.request.Request(auth.RESOURCE + "/responses", json.dumps(body).encode(), headers)
        timeout = deadline - time.monotonic()
        if timeout <= 0:
            raise TimeoutError()
        with auth.api_opener().open(req, timeout=timeout) as reply:
            if plan:
                return providers.read_stream(_bounded(reply, deadline)), ""
            raw = reply.read(65537)
            if time.monotonic() > deadline:
                raise TimeoutError()
            if len(raw) > 65536:
                return None, "response too large"
            return json.loads(raw), ""
    except urllib.error.HTTPError as exc:
        with exc:
            code = auth.error_code(exc.read(65536).decode(errors="replace"))
            return None, _error(code, f"HTTP {exc.code}")
    except providers.StreamFailure as exc:
        return None, _error(exc.code, "review unavailable")
    except auth.AuthError:
        return None, "HTTP 401"
    except (providers.StreamInterrupted, OSError):
        return None, "review unavailable"


# Keep credentials out of the transcript and investigation results.
_SENSITIVE = re.compile(r"(?i)(?:\b(?:bearer|basic)\s+\S+|(?:https?://)[^/\s]+:[^/\s]+@|"
                        r"(?:password|passwd|api[_-]?key|token|secret|cookie|authorization)[\"']?\s*[:=]|"
                        r"\b(?:sk-|gh[pousr]_|github_pat_|xox[baprs]-|AKIA)[a-zA-Z0-9_\-]{8,}|"
                        r"-----BEGIN [^\n]*PRIVATE KEY|\s--(?:password|user)\s|"
                        r"[?&](?:[\w.-]*[-_.])?(?:key|sig|signature|credential|auth|code|session|jwt)=|"
                        r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.)")


def _message(text):
    if text.startswith("<context>"):
        if text.count("</context>") != 1:
            return ""
        text = text.partition("</context>")[2]
    text = text.strip()
    if text.startswith(("I ran this command myself:\n$", "[harness]")):
        return ""
    return text


def evidence(root, command, task):
    task = _message(task)
    if not task or _SENSITIVE.search(command):
        return None
    if _SENSITIVE.search(task):
        task = ""  # Keep the local question usable without exporting private or partial instructions.
    return {"project": root.name, "cwd": str(root), "command": command, "task": task}


def review_facts(context, request):
    # Codex allocates its own role and token budgets. Do not discard the
    # task preceding a short "continue" or include machine-generated task text.
    history = context.get("messages") or [("user", context["task"])]
    messages = []
    omitted = context.get("omitted", False)
    for role, text in history:
        if not text or _SENSITIVE.search(text):
            omitted = True
            if role in ("user", "answer"):
                messages.clear()
        elif role in ("user", "assistant", "answer", "bash"):
            messages.append((role, text))
    if next((text for role, text in reversed(messages) if role == "user"), None) != context["task"]:
        return None
    facts = {"messages": messages, "omitted": omitted, "command": context.get("command", ""),
             "cwd": context.get("cwd") or str(Path.cwd()), "session_id": str(uuid.uuid4()),
             "sandbox_permissions": context.get("sandbox_permissions", "use_default"),
             "additional_permissions": context.get("additional_permissions"),
             "justification": context.get("justification")}
    if request.get("kind") == "network":
        port = request["port"]
        facts["network"] = {"host": request["host"], "port": port,
                            "protocol": request.get("protocol", "https" if port == 443 else "http")}
    return facts


class Reviewer:
    def __init__(self, key, transport=None, *, plan=False):
        self.key = key
        self.plan = plan
        self.policy = PlanPolicy() if plan and transport is None else None
        self.transport = transport
        self.slots = threading.BoundedSemaphore(4)
        self.calls = 0
        self._lock = threading.Lock()

    def _sensitive(self, text):
        return _SENSITIVE.search(text) or (self.key and self.key in text)

    def session(self, selection, root, revision):
        token = auth.Store().access_token(timeout=5) if self.plan else self.key
        identity = (Path(root).resolve(), self.plan, hashlib.sha256(token.encode()).digest())
        with selection.lock:
            if selection.changed or selection.revision != revision or selection.mode != "auto":
                raise InterruptedError()
            pool = selection.pool
            if pool and (pool.identity != identity or not pool.retire.alive or pool.process.poll() is not None):
                pool.close()
                pool = None
            if pool is None:
                pool = selection.pool = guardian_session.Pool(identity)
            return pool, token

    def review(self, context, request):
        if not self.plan and not self.key:
            return False, "review key unavailable"
        if not context:
            return False, "missing context"
        facts = review_facts(context, request)
        if facts is None:
            return False, "uncertain"
        if self._sensitive(json.dumps(facts, ensure_ascii=False)):
            return False, "sensitive context"
        if not self.slots.acquire(blocking=False):
            return False, "review capacity exceeded"
        connected = context.get("connected") or (lambda: True)

        try:
            deadline = time.monotonic() + codex_native.catalog()["timeout"]
            with self._lock:
                self.calls += 1
            with guardian_tools.Investigation(facts["cwd"], deadline, connected, self._sensitive) as tools:
                if self.transport:
                    body = guardian.payload(facts, plan=self.plan)
                    allowed, reason = guardian.review(body, lambda data: self.transport(self.key, data), tools)
                else:
                    selection = context.get("selection") or permissions.Selection("auto")
                    pool, token = self.session(selection, facts["cwd"], context.get("revision", 0))
                    policy = self.policy.get(token) if self.policy else None
                    with pool.turn(facts, policy, self.plan, token, deadline, connected) as turn:
                        allowed, reason = guardian.review(turn.body, turn.send, tools, turn.assess)
            if reason.startswith("denied:") and self._sensitive(reason):
                reason = "denied"
            return allowed, reason
        except auth.AuthError:
            return False, "HTTP 401"
        except (ValueError, UnicodeError, KeyError, TypeError, AttributeError):
            return False, "invalid response"
        except Exception:
            return False, "review unavailable" if connected() else "request superseded"
        finally:
            self.slots.release()


def outage_message(reason, plan=False):
    source = "ChatGPT 订阅" if plan else "OpenAI API"
    if "insufficient_quota" in reason or "credit_balance_exhausted" in reason or reason.startswith("HTTP 402"):
        return source + " 额度已用尽"
    if reason.startswith("HTTP 429"):
        return source + " 达到用量或速率限制"
    if reason == "review key unavailable" or reason.startswith(("HTTP 401", "HTTP 403")):
        return "请检查 ChatGPT 登录和订阅权限" if plan else "请检查 OpenAI API 密钥和访问权限"
    return source + " 暂时无法使用"


def use_plan():
    # A broken login store is not the same as an intentional sign-out. Never
    # select the metered API because the active subscription cannot be read.
    try:
        return auth.Store().has_login()
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


class OnDemandReviewer:
    """Ask mode and ordinary local operations never need a Keychain lookup."""
    def __init__(self, *, interactive=True, history=None):
        self._key = os.environ.pop(KEY_ENV, "").strip()
        self._lock = threading.Lock()
        self._reviewer = None
        self.history = history
        self.interactive = interactive
        self.generation = 0
        self.paused = False
        self.on_pause = None

    def retry(self):
        with self._lock:
            if self.paused:
                self._reviewer = None
                self.paused = False

    def prewarm(self, selection, root):
        with selection.lock:
            revision = selection.revision
            if selection.pool or selection.warming == revision or selection.changed:
                return
            selection.warming = revision

        def warm():
            try:
                # Never consult the Keychain, run a model or pause reviews for a speculative warmup.
                if not use_plan():
                    return
                with self._lock:
                    if self.paused or selection.changed or selection.revision != revision:
                        return
                    if self._reviewer is None or not self._reviewer.plan:
                        self._reviewer = Reviewer(None, plan=True)
                    engine = self._reviewer
                pool, token = engine.session(selection, root, revision)
                pool.prewarm(token, engine.policy)
            except Exception:
                # The synchronous path still authenticates and checks the original request.
                return
            finally:
                with selection.lock:
                    if selection.warming == revision:
                        selection.warming = None

        threading.Thread(target=warm, name="guardian-prewarm", daemon=True).start()

    def review(self, context, request):
        if not context or not context.get("command"):
            return False, "missing or sensitive command context"
        with self._lock:
            if self.paused:
                return False, "review paused"
            # Desktop and CLI can rotate the key while the daemon is serving other chats.
            # Resolve it only on an actual review. A paused chat still requires explicit retry.
            plan = use_plan()
            key = (self._key or keychain_key()) if plan is False else None
            if self._reviewer is None or self._reviewer.key != key or self._reviewer.plan != plan:
                self._reviewer = Reviewer(key, plan=plan)
            reviewer = self._reviewer
        allowed, reason = reviewer.review(context, request) if plan is not None else (False, "HTTP 401")
        with self._lock:
            if self.paused or self._reviewer is not reviewer:
                return False, "review paused"
            if allowed or reason.startswith("denied:") or reason in (
                    "denied", "uncertain", "review capacity exceeded", "sensitive context", "missing context",
                    "request superseded"):
                return allowed, reason
            self.paused = True
            if self.interactive:
                self.generation += 1
        callback = self.on_pause and self.on_pause()
        if callback:
            callback()
        unavailable = reason.startswith(("HTTP ", "review "))
        return False, ("outage: " if unavailable else "invalid reply: ") + outage_message(reason, plan is not False)


def adjudicate(reviewer, req, *, interactive):
    context, request, project = req["context"], req["request"], req["project"]
    selection = None
    if req.get("selection") is not None:
        selection = permissions.Selection.lookup(req["selection"])
        if selection is None or selection.changed or selection.mode != req.get("reviewer"):
            return False, "permission mode changed"
        if context and context.get("revision", 0) != selection.revision:
            return False, "request superseded"
        if context and selection.panel is not None and selection.panel.remembered(project, request):
            return True, "approved"
    def ask(**options):
        return permissions.ask(context, request, project, selection=selection, connected=req.get("connected"),
                               **options)

    if req.get("reviewer") == "ask":
        return ask()
    if req.get("reviewer") != "auto":
        return False, "invalid reviewer"
    history = getattr(reviewer, "history", None)
    if context and context.get("task") and selection is not None and history:
        context = history(selection, context)
    def connected():
        if req.get("connected") and not req["connected"]():
            return False
        return selection is None or (not selection.changed and selection.mode == "auto"
                                     and context.get("revision", 0) == selection.revision)

    panel = selection.panel if selection is not None else None
    with panel.reviewing(context, request) if panel is not None and context else nullcontext():
        if context:
            context = {**context, "connected": connected, "selection": selection}
        allowed, reason = reviewer.review(context, request)
    if selection is not None and (selection.changed or (context and context.get("revision", 0) != selection.revision)):
        return False, "permission mode changed"
    if interactive and not allowed and reason.startswith("outage: "):
        return ask(outage=reason[len("outage: "):])
    if interactive and not allowed and reason.startswith("invalid reply: "):
        if selection is not None and selection.panel is not None:
            selection.panel.notify("审批结果异常，本次已拒绝。已切换为「询问我」，沙箱仍开启。")
        else:
            permissions.dialog("Freehand · 自动审批不可用", "审批结果异常，本次请求已拒绝。已切换为「询问我」，沙箱仍开启。",
                               "知道了", selection=selection)
    # A human can resolve uncertainty, never a hard denial or an invalid response.
    if interactive and not allowed and reason == "uncertain":
        return ask(uncertain=True)
    return allowed, reason


@contextmanager
def broker(directory: Path, reviewer: Reviewer, *, interactive=False):
    """Only the native Codex host sees the ephemeral token. Bash sees neither socket nor token."""
    token = secrets.token_urlsafe(32)
    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            self.request.settimeout(3)
            try:
                req = json.loads(self.rfile.readline(4 * 1024 * 1024))
                if not secrets.compare_digest(req["token"], token):
                    return
                # Exactly one message is sent per connection. Readability now means
                # the wrapper has gone away, for example after a command timeout.
                req["connected"] = lambda: not select.select([self.request], [], [], 0)[0]
                allowed, why = adjudicate(reviewer, req, interactive=interactive)
                self.wfile.write(json.dumps({"allow": allowed, "reason": why}, ensure_ascii=False).encode() + b"\n")
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                return

    class Listener(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True

    path = str(directory / "approval.sock")
    with Listener(path, Handler) as server:
        os.chmod(path, 0o600)
        worker = threading.Thread(target=server.serve_forever, args=(0.1,), daemon=True)
        worker.start()
        try:
            yield {"socket": path, "token": token, "interactive": interactive,
                   "review_timeout_ms": codex_native.catalog()["timeout"] * 1000}
        finally:
            server.shutdown()
            worker.join()
