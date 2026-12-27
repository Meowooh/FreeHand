"""Host the direct tools allowed by Codex's reviewer_tool_policy in a single review."""
from __future__ import annotations

import base64
import errno
import json
import os
from pathlib import Path
import secrets
import select
import shlex
import signal
import subprocess
import time

if __package__:
    from . import codex_native, codex_sandbox
else:
    import codex_native, codex_sandbox


class _Process:
    def __init__(self, project, script, *, tty=False, **options):
        argv, env = codex_sandbox.investigation(project, script, tty=tty, **options)
        self.tty = tty
        master, slave = os.openpty() if tty else (None, None)
        try:
            self.process = subprocess.Popen(
                argv, env=env, cwd=project, start_new_session=True, stderr=subprocess.STDOUT,
                stdin=slave if tty else subprocess.DEVNULL, stdout=slave if tty else subprocess.PIPE)
        except BaseException:
            if tty:
                os.close(master)
            raise
        finally:
            if tty:
                os.close(slave)
        self.fd = master if tty else self.process.stdout.fileno()
        os.set_blocking(self.fd, False)

    def close(self):
        # A review may finish while one of its helpers still owns a pipe or PTY.
        try:
            os.killpg(self.process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.process.wait(timeout=2)
        if self.tty:
            os.close(self.fd)
        else:
            self.process.stdout.close()

    def read(self, until, check, limit, chars=b""):
        if chars and not self.tty:
            raise ValueError("stdin is closed for this session; rerun exec_command with tty=true to keep stdin open")
        chunks = bytearray()
        eof = False
        while time.monotonic() < until:
            check()
            wait = min(0.1, max(0, until - time.monotonic()))
            readable, writable, _ = select.select([] if eof else [self.fd], [self.fd] if chars else [], [], wait)
            if writable:
                chars = chars[os.write(self.fd, chars[:4096]):]
            if readable:
                try:
                    data = os.read(self.fd, 65536)
                except OSError as exc:
                    if exc.errno != errno.EIO or not self.tty:
                        raise
                    data = b""
                if not data:
                    eof = True
                if len(chunks) <= limit:
                    chunks.extend(data[:limit + 1 - len(chunks)])
            if eof and self.process.poll() is not None:
                break
        return bytes(chunks), self.process.returncode if eof else None


class Investigation:
    """Review-local session IDs never refer to a Freehand terminal or another review."""

    def __init__(self, project, deadline, connected, sensitive):
        self.project = Path(project)
        self.deadline = deadline
        self.connected = connected
        self.sensitive = sensitive
        self.sessions = {}
        self.shell = os.environ.get("SHELL") or "/bin/bash"

    def __enter__(self):
        return self

    def __exit__(self, *_):
        for process in self.sessions.values():
            process.close()
        self.sessions.clear()

    def _check(self):
        if time.monotonic() >= self.deadline or not self.connected():
            raise TimeoutError()

    def _exec(self, args):
        if (args.get("sandbox_permissions", "use_default") != "use_default"
                or args.get("additional_permissions")):
            return "approval policy is never; you cannot request escalated permissions"
        if not isinstance(args["cmd"], str):
            raise ValueError("expected cmd")
        cwd = (self.project / args.get("workdir", ".")).resolve(strict=True)
        shell = args.get("shell") or self.shell
        if not isinstance(shell, str) or not shell.startswith("/"):
            raise ValueError("expected absolute shell path")
        session = secrets.randbelow(90000) + 10000
        while session in self.sessions:
            session = secrets.randbelow(90000) + 10000
        self.sessions[session] = _Process(self.project, args["cmd"], workdir=cwd, shell=shell,
                                          tty=args.get("tty") is True, login=args.get("login", True) is True)
        return self._poll(args, session, initial=True)

    def _poll(self, args, session, *, initial=False):
        chars = b"" if initial else args.get("chars", "").encode()
        if chars or initial:
            wait = min(30000, max(250, int(args.get("yield_time_ms", 10000 if initial else 250))))
        else:
            wait = min(300000, max(5000, int(args.get("yield_time_ms", 5000))))
        limit = 4 * min(10000, max(1, int(args.get("max_output_tokens", 10000))))
        start = time.monotonic()
        data, code = self.sessions[session].read(start + wait / 1000, self._check, limit, chars)
        if code is not None:
            self.sessions.pop(session).close()
        text = data[:limit].decode(errors="replace")
        if self.sensitive(text):
            text = "[sensitive output omitted]"
        elif len(data) > limit:
            text += "\n[output truncated]"
        status = (f"Process exited with code {code}" if code is not None
                  else f"Process running with session ID {session}")
        return f"Wall time: {time.monotonic() - start:.4f} seconds\n{status}\nOutput:\n{text}"

    def _image(self, args):
        # Read bytes under the same Seatbelt policy, including for symlinks.
        path = self.project / args["path"]
        limit = 20 * 1024 * 1024
        process = _Process(self.project, f"/usr/bin/head -c {limit + 1} {shlex.quote(str(path))}")
        try:
            data, code = process.read(self.deadline, self._check, limit)
        finally:
            process.close()
        if code != 0 or len(data) > limit:
            return "Unable to read image"
        mime = next((kind for signature, kind in ((b"\x89PNG\r\n\x1a\n", "png"), (b"\xff\xd8\xff", "jpeg"),
                                                 (b"GIF87a", "gif"), (b"GIF89a", "gif"))
                     if data.startswith(signature)), None)
        if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
            mime = "webp"
        if mime is None:
            return "Unsupported image format"
        url = f"data:image/{mime};base64," + base64.b64encode(data).decode("ascii")
        return [{"type": "input_image", "image_url": url}]

    def _environment(self, args):
        if args["environment_id"] != "local":
            return "unknown environment"
        return json.dumps({"environment_id": "local", "status": "ready", "cwd": str(self.project),
                           "shell": self.shell, "permissions": {"sandbox": "read-only", "approval_policy": "never"}})

    def execute(self, call):
        self._check()
        handlers = {"exec_command": self._exec, "write_stdin": lambda args: self._poll(args, args["session_id"]),
                    "view_image": self._image, "environment_info": self._environment}
        name = call["name"]
        spec = next((tool for tool in codex_native.catalog()["tools"] if tool["name"] == name), None)
        try:
            args = json.loads(call["arguments"])
            if not spec or not isinstance(args, dict) or set(args) - spec["parameters"]["properties"].keys():
                raise ValueError("unknown reviewer tool or parameter")
            output = handlers[name](args)
        except TimeoutError:
            raise
        except (KeyError, TypeError, OSError, ValueError, AttributeError, OverflowError, subprocess.SubprocessError):
            output = "Tool invocation failed: invalid arguments, unavailable session or sandbox restriction"
        self._check()
        return {"type": "function_call_output", "call_id": call["call_id"], "output": output}
