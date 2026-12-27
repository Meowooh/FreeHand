"""Freehand's authenticated transport for the per-conversation Codex ReviewerPool."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import select
import subprocess
import threading
import time
import weakref

if __package__:
    from . import auth, codex_native, guardian, providers, wsclient
else:
    import auth, codex_native, guardian, providers, wsclient


def _remaining(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError()
    return left


class _Wire:
    """One connection per selected reviewer. Response IDs are connection-local."""

    def __init__(self, token, thread, deadline):
        self.previous = None
        self.offset = 0
        self.ws = wsclient.WebSocket(
            "wss" + auth.RESOURCE[len("https"):] + "/responses",
            {"Authorization": "Bearer " + token, "User-Agent": auth.USER_AGENT, "session_id": thread},
            timeout=_remaining(deadline))

    def close(self):
        self.ws.close()

    def request(self, body, deadline, *, prewarm=False):
        data = {k: v for k, v in body.items() if k != "stream"}
        data["type"] = "response.create"
        if prewarm:
            data["generate"] = False
        elif self.previous:
            data["previous_response_id"] = self.previous
            data["input"] = body["input"][self.offset:]
        self.ws.sock.settimeout(_remaining(deadline))
        self.ws.send_json(data)
        items = providers._ResponseItems()
        while True:
            self.ws.sock.settimeout(_remaining(deadline))
            event = self.ws.recv_json()
            kind = event["type"]
            if kind == "response.output_item.done":
                items.add(event)
            elif kind == "response.completed":
                response = items.finish(event)
                if response.get("status") != "completed" or not response.get("id"):
                    raise ValueError("incomplete reviewer response")
                self.previous = response["id"]
                self.offset = len(body["input"]) + len(providers.Responses().digest(response)[0])
                return response
            elif kind in ("error", "response.failed", "response.incomplete"):
                error = event.get("error") or (event.get("response") or {}).get("error") or {}
                raise providers.StreamFailure(error.get("code") or event.get("code"), "review unavailable")


def _retire(process):
    try:
        process.stdin.close()
        process.wait(timeout=1)
    except (OSError, subprocess.TimeoutExpired):
        process.kill()
        process.wait()
    finally:
        process.stdout.close()


class Pool:
    """The Rust host selects the trunk or a fork and commits transcript cursors.
    Only completed trunk turns update the encrypted replay history kept here.
    """

    def __init__(self, identity):
        self.identity = identity
        self.lock = threading.Lock()
        self.process = subprocess.Popen(
            [codex_native.directory() / codex_native.NAME, "--reviewer"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env={"PATH": "/usr/bin:/bin"}, start_new_session=True)
        self.retire = weakref.finalize(self, _retire, self.process)
        self.thread = None
        self.count = 0
        self.history = []
        self.wire = None
        self.busy = False

    def _call(self, op, **data):
        if not self.retire.alive:
            raise OSError("reviewer closed")
        try:
            self.process.stdin.write(json.dumps(dict(data, op=op)).encode() + b"\n")
            self.process.stdin.flush()
            if not select.select([self.process.stdout], [], [], 10)[0]:
                raise TimeoutError()
            line = self.process.stdout.readline()
            if not line:
                raise OSError("reviewer closed")
            return json.loads(line)
        except (OSError, ValueError):
            # Never consume a late reply as the answer to a different action.
            self._reset()
            self.retire()
            raise

    def _reset(self):
        if self.wire:
            self.wire.close()
        self.thread, self.wire = None, None
        self.count, self.history = 0, []
        self.busy = False

    def close(self):
        with self.lock:
            self._reset()
            self.retire()

    def prewarm(self, token, policy):
        with self.lock:
            if self.thread:
                return
            ready = self._call("prewarm")
            self.thread = ready["thread"]
        deadline = time.monotonic() + 15
        wire = None
        try:
            # Policy lookup and the TLS upgrade have no dependency on each other.
            with ThreadPoolExecutor(max_workers=1) as worker:
                lookup = worker.submit(policy.get, token)
                wire = _Wire(token, ready["thread"], deadline)
                config = lookup.result()
            with self.lock:
                if self.busy or self.count or self.thread != ready["thread"]:
                    return
                prompt = self._call("warmup_prompt", config=config or {})
            body = guardian.request(prompt, plan=True)
            body["prompt_cache_key"] = ready["cache_key"]
            response = wire.request(body, deadline, prewarm=True)
            # An actual approval can win the race while the connection is warming.
            with self.lock:
                if (not response.get("output") and not self.busy and not self.count and self.retire.alive
                        and self.thread == ready["thread"]):
                    self.wire, wire = wire, None
        finally:
            if wire:
                wire.close()

    @contextmanager
    def turn(self, facts, policy, plan, token, deadline, connected):
        with self.lock:
            if not connected():
                raise InterruptedError()
            start = self._call("start", facts={**facts, **(policy or {})})
            trunk = start["kind"] != "ephemeral_forked"
            if start["kind"] == "trunk_new":
                self._reset()
                self.thread = start["thread"]
            if ((trunk and self.thread != start["thread"])
                    or (trunk or start["count"]) and start["count"] != self.count):
                self._reset()
                self.retire()
                raise ValueError("review history changed")
            if trunk:
                self.busy = True
            turn = Turn(self, start, trunk, plan, token, deadline, connected)
        try:
            yield turn
        finally:
            turn.close()


class Turn:
    def __init__(self, pool, start, trunk, plan, token, deadline, connected):
        self.pool, self.trunk = pool, trunk
        self.ident, self.thread = start["id"], start["thread"]
        self.token, self.deadline, self.connected = token, deadline, connected
        self.wire = pool.wire if trunk else None
        self.http = False
        self.body = guardian.request(start["prompt"], plan=plan)
        self.body["prompt_cache_key"] = start["cache_key"]
        if start["count"]:
            self.body["input"] = pool.history + self.body["input"]
        self.final_items = []

    def send(self, body):
        if __package__:
            from . import decisions
        else:
            import decisions
        if not self.connected():
            return None, "request superseded"
        if not self.http:
            try:
                if self.wire is None:
                    self.wire = _Wire(self.token, self.thread, self.deadline)
                    if not self.connected() or not self.pool.retire.alive:
                        return None, "request superseded"
                response = self.wire.request(body, self.deadline)
                self.final_items = providers.Responses().digest(response)[0]
                return response, ""
            except providers.StreamFailure as exc:
                if exc.code not in ("previous_response_not_found", "websocket_connection_limit_reached"):
                    return None, decisions._error(exc.code, "review unavailable")
            except wsclient.HandshakeError as exc:
                if exc.status in (401, 403, 429) or exc.status >= 500:
                    return None, decisions._error(auth.error_code(exc.body), f"HTTP {exc.status}")
            except (OSError, wsclient.Closed):
                pass
            if self.wire:
                self.wire.close()
                self.wire = None
            self.http = True
        # Replay the complete request on the same account if the socket was lost.
        if not self.connected():
            return None, "request superseded"
        response, error = decisions.ask_api(self.token, body, deadline=self.deadline, thread=self.thread)
        if not error:
            self.final_items = providers.Responses().digest(response)[0]
        return response, error

    def assess(self, text):
        with self.pool.lock:
            if not self.connected() or not self.pool.retire.alive:
                raise InterruptedError()
            reply = self.pool._call("finish", id=self.ident, text=text)
            self.ident = None
            if not reply or not reply.get("assessment"):
                if self.trunk:
                    self.pool._reset()
                raise ValueError("invalid reviewer assessment")
            if self.trunk:
                self.pool.history = self.body["input"] + self.final_items
                self.pool.count += 1
                self.pool.wire, self.wire = self.wire, None
                self.pool.busy = False
            return reply["assessment"]

    def close(self):
        if self.wire:
            self.wire.close()
        if self.ident is not None:
            with self.pool.lock:
                if self.pool.retire.alive:
                    self.pool._call("finish", id=self.ident, text=None)
                if self.trunk:
                    self.pool._reset()
