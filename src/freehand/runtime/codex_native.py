"""The Freehand side of the local permission plugin. No Rust library is loaded into Python."""
from __future__ import annotations

from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import time
import weakref

if __package__:
    from . import auth
else:
    import auth

NAME = "freehand-codex-sandbox"


def bundled():
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / "sandbox"
    location = Path(__file__).resolve()
    if location.parents[2].name == "_internal":
        return location.parents[3] / "sandbox"
    work = os.environ.get("FH_WORK")
    if work and Path(work).is_absolute():
        return Path(work) / "rust-target" / "release"
    return location.parents[3] / "sandbox" / "target" / "release"


@lru_cache(maxsize=1)
def selected():
    # Pin both components for the life of this backend. A running session must
    # never change authority because a new binary was installed alongside it.
    plugins = auth.home().resolve() / "plugins"
    config = plugins / "codex.json"
    if plugins.is_symlink() or config.is_symlink():
        raise RuntimeError("权限插件目录或配置不能是符号链接")
    if not config.exists():
        return {}
    data = json.loads(config.read_bytes())
    if not isinstance(data, dict) or set(data) - {"sandbox", "guardian"}:
        raise RuntimeError("权限插件配置无效")
    paths = {}
    for role, digest in data.items():
        if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise RuntimeError("权限插件校验值无效")
        path = plugins / digest / NAME
        if (path.resolve(strict=True) != path or not path.is_file() or not os.access(path, os.X_OK)
                or hashlib.sha256(path.read_bytes()).hexdigest() != digest):
            raise RuntimeError("权限插件校验失败")
        paths[role] = path.parent
    return paths


def directory(role="sandbox"):
    return selected().get(role) or bundled()


def _environment():
    return {"PATH": "/usr/bin:/bin", "TMPDIR": tempfile.gettempdir()}


def invoke(operation, data=None, *, role=None):
    role = role or ("sandbox" if operation in ("inspect", "instructions") else "guardian")
    try:
        result = subprocess.run([directory(role) / NAME, "--" + operation], input=json.dumps(data).encode(),
                                capture_output=True, timeout=10, env=_environment())
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("Codex 权限组件不可用") from exc
    if result.returncode:
        # A serde error can contain model output or fragments of submitted commands.
        raise ValueError("Codex 权限组件无法处理这次请求")
    return json.loads(result.stdout)


@lru_cache(maxsize=1)
def catalog():
    guardian = invoke("catalog", role="guardian")
    sandbox = guardian if directory("guardian") == directory() else invoke("catalog", role="sandbox")
    if not (isinstance(guardian, dict) and isinstance(guardian.get("tools"), list) and guardian["tools"]
            and isinstance(guardian.get("schema"), dict) and isinstance(guardian.get("timeout"), int)
            and guardian["timeout"] > 0 and isinstance(sandbox, dict)
            and isinstance(sandbox.get("approval_parameters"), dict)):
        raise RuntimeError("权限插件未提供所需的功能")
    return {**guardian, "approval_parameters": sandbox["approval_parameters"]}


def _retire(process):
    try:
        process.stdin.close()
        process.wait(timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        process.kill()
        process.wait()
    finally:
        process.stdout.close()


class Channel:
    """A serial JSON pipe. Abandon the entire channel if a reply becomes stale."""

    def __init__(self, operation):
        self.process = subprocess.Popen(
            [directory("guardian") / NAME, "--" + operation], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, env=_environment(), start_new_session=True)
        self.retire = weakref.finalize(self, _retire, self.process)

    def send(self, data):
        if not self.retire.alive:
            raise OSError("reviewer closed")
        self.process.stdin.write(json.dumps(data).encode() + b"\n")
        self.process.stdin.flush()

    def request(self, data, *, deadline=None, connected=None):
        if deadline is None:
            deadline = time.monotonic() + 10
        try:
            self.send(data)
            buf = bytearray()
            fd = self.process.stdout.fileno()
            while not buf.endswith(b"\n"):
                left = deadline - time.monotonic()
                if left <= 0 or (connected and not connected()):
                    raise TimeoutError()
                if not select.select([fd], [], [], min(.1, left) if connected else left)[0]:
                    continue
                chunk = os.read(fd, 65536)
                if not chunk:
                    raise OSError("reviewer closed")
                buf.extend(chunk)
            return json.loads(buf)
        except (OSError, ValueError):
            self.retire()
            raise
