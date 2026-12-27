"""JSON interface to the pinned Codex library host. The Responses client stays in Freehand."""
from __future__ import annotations

from functools import lru_cache
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

NAME = "freehand-codex-sandbox"


def directory():
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / "sandbox"
    location = Path(__file__).resolve()
    if location.parents[2].name == "_internal":
        return location.parents[3] / "sandbox"
    work = os.environ.get("FH_WORK")
    if work and Path(work).is_absolute():
        return Path(work) / "rust-target" / "release"
    return location.parents[3] / "sandbox" / "target" / "release"


def invoke(operation, data=None):
    try:
        result = subprocess.run([directory() / NAME, "--" + operation], input=json.dumps(data).encode(),
                                capture_output=True, timeout=10,
                                env={"PATH": "/usr/bin:/bin", "TMPDIR": tempfile.gettempdir()})
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("Codex 权限组件不可用") from exc
    if result.returncode:
        # A serde error can contain model output or fragments of submitted commands.
        raise ValueError("Codex 权限组件无法处理这次请求")
    return json.loads(result.stdout)


@lru_cache(maxsize=1)
def catalog():
    return invoke("catalog")
