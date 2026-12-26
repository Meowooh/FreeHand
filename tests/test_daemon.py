"""The desktop app's background server: reused while it runs, replaced when idle and out of date, ended when idle."""
from __future__ import annotations

import http.client
import json
import os
import secrets
import sys
import threading
import time
import urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from freehand import daemon


def stop(state):
    try:
        os.kill(state["pid"], 15)
    except (ProcessLookupError, TypeError, KeyError):
        pass


@pytest.mark.parametrize("truncated_shutdown", [False, True])
def test_a_background_server_is_started_reused_and_replaced_by_a_newer_build(
    tmp_path, monkeypatch, truncated_shutdown
):
    original_call = daemon._call

    def call(state, path, *args, **kwargs):
        result = original_call(state, path, *args, **kwargs)
        if path == "/api/shutdown" and truncated_shutdown:
            raise http.client.IncompleteRead(b"", 12)
        return result

    monkeypatch.setattr(daemon, "_call", call)
    monkeypatch.setenv("FREEHAND_GUARD_INSTANCE", "build-a")
    build_a = daemon.build_id()
    first = daemon.ensure(tmp_path)
    state = daemon.read_state()
    try:
        assert first["reused"] is False and state["build"] == build_a
        assert oct(daemon.state_path().stat().st_mode)[-3:] == "600"           # it holds the token
        assert daemon.ensure(tmp_path) == {**first, "reused": True}             # the app opened again: same server
        assert daemon.ping(state)["busy"] is False
        monkeypatch.setenv("FREEHAND_GUARD_INSTANCE", "build-b")
        second = daemon.ensure(tmp_path)
        assert second["reused"] is False and second["url"] != first["url"]
        assert daemon.ping(state) is None and daemon.read_state()["build"] == daemon.build_id() != build_a
    finally:
        stop(daemon.read_state() or {})


def test_an_out_of_date_server_that_is_working_is_kept(monkeypatch):
    state = {"url": "http://127.0.0.1:1/?token=t", "token": "t"}
    monkeypatch.setattr(daemon, "read_state", lambda: state)
    monkeypatch.setattr(daemon, "ping", lambda s: {"build": "old", "busy": True, "version": "0.1"})
    monkeypatch.setattr(daemon, "_call", lambda *a, **k: (_ for _ in ()).throw(AssertionError("asked to stop")))
    assert daemon.ensure(__import__("pathlib").Path(".")) == {"url": state["url"], "version": "0.1", "reused": True,
                                                              "stale": True}


def test_an_idle_background_server_ends_and_says_so(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEHAND_WEB_IDLE_S", "1")
    daemon.ensure(tmp_path)
    state = daemon.read_state()
    end = time.time() + 10
    while time.time() < end and daemon.read_state() is not None:
        time.sleep(0.2)
    assert daemon.read_state() is None and daemon.ping(state) is None
    assert json.loads(json.dumps(state))["pid"]


def test_ping_treats_an_incomplete_response_as_unavailable(monkeypatch):
    def incomplete(*args, **kwargs):
        raise http.client.IncompleteRead(b"", 12)

    monkeypatch.setattr(daemon, "_call", incomplete)
    assert daemon.ping({}) is None


@pytest.mark.parametrize("status", [409, 403, 500])
def test_a_refused_shutdown_never_starts_a_second_server(tmp_path, monkeypatch, status):
    state = {"url": "http://127.0.0.1:1/?token=t", "token": "t"}
    monkeypatch.setattr(daemon, "read_state", lambda: state)
    monkeypatch.setattr(daemon, "ping", lambda s: {"build": "old", "busy": False, "version": "0.1"})

    def refuse(state, path, body):
        assert path == "/api/shutdown"
        raise urllib.error.HTTPError(state["url"], status, "Refused", {}, None)

    def no_start(*args, **kwargs):
        pytest.fail("must not start a second server when the old one refused to stop")

    monkeypatch.setattr(daemon, "_call", refuse)
    monkeypatch.setattr(daemon.subprocess, "Popen", no_start)
    if status == 409:
        assert daemon.ensure(tmp_path) == {"url": state["url"], "version": "0.1", "reused": True, "stale": True}
    else:
        with pytest.raises(urllib.error.HTTPError) as error:
            daemon.ensure(tmp_path)
        assert error.value.code == status


@pytest.mark.parametrize("address", [
    "http://localhost:1275/", "https://127.0.0.1:444/", "http://127.0.0.1:99999/",
    "http://127.0.0.1:444@elsewhere.invalid/", "http://127.0.0.1:444/different/",
])
def test_state_requires_exact_private_loopback_address(address):
    path = daemon.state_path()
    secret = secrets.token_urlsafe(24)
    path.write_text(json.dumps(dict(url=address + "?token=" + secret, token=secret)))
    path.chmod(0o600)
    assert daemon.read_state() is None


def test_a_reused_port_never_gets_local_credentials():
    received = []

    class Stranger(BaseHTTPRequestHandler):
        def do_GET(self):
            received.append((self.path.split("?")[0], self.headers.get("Authorization")))
            self.send_response(302)
            self.send_header("Location", "/not-freehand")
            self.end_headers()

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Stranger) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            secret = secrets.token_urlsafe(24)
            url = f"http://127.0.0.1:{server.server_port}/?token={secret}"
            assert daemon.ping(dict(url=url, token=secret)) is None
            assert received == [("/api/desktop-proof", None)]
        finally:
            server.shutdown()
            worker.join()


@pytest.mark.skipif(sys.platform != "darwin", reason="the desktop guard runs on macOS")
def test_fresh_tauri_launch_can_recover_a_running_sandbox_terminal(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEHAND_GUARD_INSTANCE", "tauri-first")
    daemon.ensure(tmp_path)
    state = daemon.read_state()
    try:
        daemon._call(state, "/api/trust", {"cwd": str(tmp_path), "trusted": True})
        chat = daemon._call(state, "/api/sessions", {"cwd": str(tmp_path)})["id"]
        body = {"session": chat, "action": "start"}
        terminal = daemon._call(state, "/api/workbench/terminal", body)["id"]
        assert daemon.ping(state)["busy"]
        monkeypatch.setenv("FREEHAND_GUARD_INSTANCE", "tauri-second")
        result = daemon.ensure(tmp_path)
        assert result["reused"] and not result["stale"]
        assert daemon.read_state()["pid"] == state["pid"]
        monkeypatch.setenv("FREEHAND_GUARD_INSTANCE", "unrelated")
        assert daemon.ensure(tmp_path)["stale"]
        daemon._call(state, "/api/workbench/terminal", {**body, "id": terminal, "action": "close"})
    finally:
        stop(state)
