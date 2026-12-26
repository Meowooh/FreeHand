"""Keep upstream CLI startup intact. Only the native key dialog uses the private pipe."""
import os
import runpy
import stat
import subprocess
import sys


def decision_key(action, stream):
    from freehand.runtime import decisions

    try:
        if action == "status":
            return 0 if decisions.keychain_configured() else 44
        if action not in ("add", "replace") or not stat.S_ISFIFO(os.fstat(stream.fileno()).st_mode):
            return 1
        raw = stream.read(513)
        if not raw or len(raw) > 512:
            return 2
        if decisions.keychain_configured() != (action == "replace"):
            return 3
        decisions.save_key(raw.decode("ascii").strip(), replace=action == "replace")
        return 0
    except ValueError:
        return 2
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return 1


if __name__ == "__main__":
    if sys.argv[1:2] == ["__decision_key__"]:
        if len(sys.argv) != 3 or sys.platform != "darwin":
            raise SystemExit(1)
        raise SystemExit(decision_key(sys.argv[2], sys.stdin.buffer))
    runpy.run_module("bundle_entry", run_name="__main__")
