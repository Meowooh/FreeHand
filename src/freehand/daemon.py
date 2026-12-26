"""The browser interface's server kept running in the background, for the desktop app.

Quitting the app (or closing its window) leaves the server, and every turn running in it, going; opening the app
again finds the server through ~/.freehand/web.guard.json and shows the same page. The server ends by itself once nothing
has run in it and no page has been open for IDLE_S. A server of an older build is replaced when it is idle, and
kept (and used) while it is working, so an update never cuts a running turn.
"""
from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import threading
import time
import urllib.error
from pathlib import Path
from typing import Any

from freehand.runtime import auth, osutil, permissions, pylaunch

# a server with nothing running and no page open this long ends (FREEHAND_WEB_IDLE_S: for tests)
IDLE_S = float(os.environ.get("FREEHAND_WEB_IDLE_S") or 600)
START_TIMEOUT_S = 45.0


def state_path() -> Path:
    return auth.home() / "web.guard.json"


def code_id() -> str:
    """What this installation's code is: changes with any file of the package, unlike the version number."""
    root = Path(__file__).resolve().parent
    h = hashlib.sha256()
    h.update(permissions.default_mode().encode())
    if getattr(sys, "frozen", False):
        with open(sys.executable, "rb") as binary:
            for block in iter(lambda: binary.read(1_000_000), b""):
                h.update(block)
    for p in sorted(root.rglob("*")):
        if p.is_file() and "__pycache__" not in p.parts and p.suffix not in (".pyc",):
            h.update(str(p.relative_to(root)).encode())
            h.update(p.read_bytes())
    return h.hexdigest()[:16]


def build_id(code: str | None = None) -> str:
    instance = os.environ.get("FREEHAND_GUARD_INSTANCE", "")
    return hashlib.sha256(((code or code_id()) + instance).encode()).hexdigest()[:16]


def desktop_id(code: str) -> str:
    # Only the bundled Tauri launcher opts in. A different build, command-line
    # policy, or unrestricted server must never be attached to a fresh window.
    if (permissions.default_mode() in ("auto", "ask")
            and os.environ.get("FREEHAND_GUARD_INSTANCE", "").startswith("tauri-")):
        return code
    return ""


def reattach(state: dict[str, Any], code: str) -> bool:
    fingerprint = desktop_id(code)
    if not fingerprint or state.get("desktop") != fingerprint:
        return False
    try:
        return _call(state, "/api/desktop-resume", {"desktop": fingerprint}).get("ok") is True
    except (OSError, ValueError, urllib.error.URLError, http.client.HTTPException):
        return False


def _port(state: dict[str, Any]) -> int:
    match = re.fullmatch(r"http://127\.0\.0\.1:([1-9]\d{0,4})/\?token=([A-Za-z0-9_-]{32})", str(state.get("url")))
    if not match or int(match[1]) > 65535 or match[2] != state.get("token"):
        raise ValueError("Invalid local service address")
    return int(match[1])


def read_state() -> dict[str, Any] | None:
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(state_path(), flags)
        with os.fdopen(fd, encoding="utf-8") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > 8192:
                return None
            if os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
                return None
            state = json.load(stream)
        if not isinstance(state, dict):
            return None
        _port(state)
        return state
    except PermissionError:
        raise
    except (OSError, ValueError):
        return None


def _call(state: dict[str, Any], path: str, body: dict[str, Any] | None = None, timeout: float = 3.0) -> Any:
    # A dead service's port may have been reassigned. Prove possession of the
    # secret on the same socket before sending it. No proxy, redirects or retries.
    conn = http.client.HTTPConnection("127.0.0.1", _port(state), timeout=timeout)
    try:
        challenge = secrets.token_hex(16)
        conn.request("GET", "/api/desktop-proof?challenge=" + challenge)
        proof = conn.getresponse()
        expected = hmac.digest(state["token"].encode(), challenge.encode(), "sha256").hex().encode()
        if proof.status != 200 or not hmac.compare_digest(proof.read(65), expected) or not conn.sock:
            raise ValueError("Local service identity changed")
        conn.auto_open = False
        conn.request("GET" if body is None else "POST", path, None if body is None else json.dumps(body).encode(),
                     {"Authorization": f"Bearer {state['token']}", "Content-Type": "application/json"})
        resp = conn.getresponse()
        if resp.status != 200:
            raise urllib.error.HTTPError(path, resp.status, "Local request refused", {}, None)
        return json.loads(resp.read(65537) or b"{}")
    finally:
        conn.close()


def ping(state: dict[str, Any]) -> dict[str, Any] | None:
    """The running server's answer (its build, whether it works), or None when nothing answers there."""
    try:
        return _call(state, "/api/ping")
    except (OSError, ValueError, urllib.error.URLError, http.client.HTTPException):
        return None


def ensure(cwd: Path) -> dict[str, Any]:
    """The address of a background server of this build, started when there is none. {"url", "version", "reused",
    "stale"}: stale when an older build is kept because something is running in it."""
    from freehand import __version__
    code = code_id()
    build = build_id(code)
    state = read_state()
    answer = ping(state) if state else None
    if os.name == "posix" and state and not answer and type(state.get("pid")) is int and state["pid"] > 0:
        try:
            os.kill(state["pid"], 0)
        except ProcessLookupError:
            pass
        else:
            raise RuntimeError("已有后台尚未通过身份验证，请等待其退出后重试。")
    if answer is not None:
        if answer.get("build") == build or (answer.get("busy") and reattach(state, code)):
            return {"url": state["url"], "version": __version__, "reused": True, "stale": False}
        if answer.get("busy"):
            return {"url": state["url"], "version": answer.get("version"), "reused": True, "stale": True}
        # Older servers can exit before the shutdown response finishes arriving.
        try:                                              # idle and out of date: replaced
            _call(state, "/api/shutdown", {})
        except urllib.error.HTTPError as exc:
            if exc.code != 409:
                raise
            # A task started after the ping: keep tracking this server rather than starting a second one.
            return {"url": state["url"], "version": answer.get("version"), "reused": True, "stale": True}
        except (OSError, ValueError, urllib.error.URLError, http.client.HTTPException):
            pass
        end = time.time() + 10
        while time.time() < end and ping(state) is not None:
            time.sleep(0.1)
        if time.time() >= end:
            raise RuntimeError("原有后台尚未退出，请稍后重试。")
    auth.home().mkdir(parents=True, exist_ok=True, mode=0o700)
    log_path = auth.home() / "web.guard.log"
    try:
        if log_path.exists() and log_path.stat().st_size > 5_000_000:
            osutil.replace(log_path, auth.home() / "web.guard.log.1")
    except OSError:
        pass
    log_fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(log_fd, "ab") as log:
        args = ["--permission-mode", permissions.default_mode(), "web", "--daemon"]
        command = ([sys.executable, *args] if getattr(sys, "frozen", False)
                   else pylaunch.module_command("freehand", *args))
        child = osutil.popen_detached(command, cwd=str(cwd), stdin=subprocess.DEVNULL, env=pylaunch.child_env(),
                                      stdout=log, stderr=log)
    end = time.monotonic() + START_TIMEOUT_S
    while time.monotonic() < end and child.poll() is None:
        try:
            state = read_state()
        except PermissionError:
            # On Windows a retiring server can still hold the state file. Only wait after launch:
            # an inaccessible file before launch must never be taken as permission to start another server.
            if not osutil.WINDOWS or time.monotonic() + 0.1 >= end:
                raise
            time.sleep(0.1)
            continue
        if state and state.get("build") == build and ping(state) is not None:
            return {"url": state["url"], "version": __version__, "reused": False, "stale": False}
        time.sleep(0.1)
    detail = ""
    try:
        tail = log_path.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-5:]
        if tail:
            detail = ": " + " | ".join(tail)
    except OSError:
        pass
    raise RuntimeError(f"the background server did not start; see {log_path}{detail}")


def _remove_own_state(path: Path, tmp: Path) -> None:
    for attempt in range(40):
        current = read_state()
        if not current or current.get("pid") != os.getpid():
            return
        if not osutil.WINDOWS:
            path.unlink(missing_ok=True)
            return
        # An open handle can leave a deleted name inaccessible on Windows. Retire the published name
        # before unlinking. If a reader blocked the rename, recheck ownership before trying again.
        try:
            path.replace(tmp)
        except FileNotFoundError:
            return
        except PermissionError:
            if attempt == 39:
                raise
            time.sleep(0.025)
        else:
            tmp.unlink(missing_ok=True)
            return


def serve(cwd: Path) -> int:
    """Run as the background server: say where in web.guard.json (readable by this account only), end when idle."""
    from freehand import __version__, server
    httpd, hub = server.make_server(cwd, 0)
    code = code_id()
    build = build_id(code)
    hub.build = build
    hub.desktop_id = desktop_id(code)
    state = {"url": server.address(httpd, hub), "token": hub.token, "pid": os.getpid(), "build": build,
             "version": __version__, "started": time.time(), "desktop": hub.desktop_id}
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(json.dumps(state))
        f.flush()
        os.fsync(f.fileno())
    osutil.replace(tmp, path)
    os.chmod(path, 0o600)

    def watch() -> None:
        while True:
            time.sleep(min(30.0, IDLE_S / 4))
            if hub.idle_for() >= IDLE_S:
                httpd.shutdown()
                return
    threading.Thread(target=watch, name="freehand-idle", daemon=True).start()
    hub.on_shutdown = lambda: threading.Thread(target=httpd.shutdown, daemon=True).start()
    import signal
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=httpd.shutdown, daemon=True).start())
    try:
        httpd.serve_forever()
    finally:
        for c in list(hub.controllers.values()):         # stop what is running so every transcript is left closed
            c.interrupt()
        for c in list(hub.controllers.values()):
            if c.worker:
                c.worker.join(15)
        httpd.server_close()
        _remove_own_state(path, tmp)
    return 0
