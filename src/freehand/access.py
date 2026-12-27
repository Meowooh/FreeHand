"""macOS permission selection shared by the CLI and desktop service."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time

from freehand import session
from freehand.runtime import auth, codex_native, codex_sandbox, decisions, guardian_session, guardian_tools, permissions


def sandbox_dir() -> Path:
    return codex_native.directory()


def pick_mode(args):
    # The composer and /permissions own interactive changes. Only an explicit
    # command-line option can change the startup default.
    return args.permission_mode or "auto"


def probe(root):
    with tempfile.TemporaryDirectory(dir="/private/tmp", prefix="freehand-probe-") as tmp:
        outside = Path(tmp) / "fixture"
        outside.write_text("probe")
        command = f'if [ "$(/bin/cat {outside})" = probe ]; then printf ready; fi'
        argv, env = codex_sandbox.command(root, command)
        test = subprocess.run(argv, env=env, capture_output=True, timeout=15)
        if test.returncode != 0 or test.stdout != b"ready":
            raise RuntimeError("项目沙箱检查失败 " + test.stderr.decode(errors="replace")[:240])
        command = f'! (echo changed > "{outside}") 2>/dev/null && printf readonly'
        try:
            guardian_session.probe()
            with guardian_tools.Investigation(root, time.monotonic() + 15, lambda: True, lambda _: False) as tools:
                result = tools.execute({"name": "exec_command", "call_id": "probe",
                                        "arguments": json.dumps({"cmd": command, "login": False})})
        except (OSError, ValueError) as exc:
            raise RuntimeError("Guardian 审批或只读调查接口不可用。请检查插件或恢复内置组件。") from exc
        output = result["output"]
        if not isinstance(output, str) or not output.endswith("readonly") or outside.read_text() != "probe":
            raise RuntimeError("Guardian 只读沙箱检查失败")


def policy_options():
    path = auth.home() / "guard.json"
    if path.is_symlink():
        raise ValueError("guard.json 不能是符号链接")
    policy = json.loads(path.read_text()) if path.exists() else {}
    # review_roots from the old sandbox is accepted for existing installations.
    if (not isinstance(policy, dict) or set(policy) - {"allow_hosts", "review_roots", "network_access"}
            or not isinstance(policy.get("network_access", False), bool)
            or not all(isinstance(v, list) and all(isinstance(s, str) for s in v)
                       for k, v in policy.items() if k != "network_access")
            or any(not Path(p).is_absolute() for p in policy.get("review_roots", []))):
        raise ValueError("请检查 guard.json 中的 network_access、allow_hosts 和 review_roots")
    return dict(hosts=policy.get("allow_hosts", []), network_access=policy.get("network_access", False))


@contextmanager
def startup(mode, project, background=False, *, interactive=False):
    # A user who explicitly selected full access can still work without the helper, a
    # Keychain item, or a functional sandbox. Start the sandbox once on switching back.
    from freehand.approvals import review_history
    reviewer = decisions.OnDemandReviewer(interactive=interactive, history=review_history)
    lock = threading.Lock()
    ready = False
    with ExitStack() as stack:
        def protect():
            nonlocal ready
            with lock:
                if ready:
                    return
                if session.read_settings().get("hooks"):
                    raise RuntimeError("检测到未隔离的 hooks，请先停用")
                folder = sandbox_dir()
                with ExitStack() as trial:
                    trial.enter_context(codex_sandbox.session(project, folder, folder / codex_native.NAME,
                                                           reviewer, interactive=interactive, **policy_options()))
                    if project is None:
                        with tempfile.TemporaryDirectory(dir="/private/tmp", prefix="freehand-test-") as tmp:
                            probe(Path(tmp))
                    else:
                        probe(project)
                    stack.enter_context(trial.pop_all())
                ready = True

        with permissions.launch(mode, protect, reviewer):
            if mode != "full" and not background:
                protect()
            yield


def run(args, dispatch):
    if args.check_permissions:
        from freehand.runtime import agent, checks
        folder = sandbox_dir()
        runner = folder / codex_native.NAME
        checks.check(agent, codex_sandbox, folder, runner)
        checks.review_checks(agent, codex_sandbox, folder, runner)
        return 0
    if args.set_decisions_key:
        if not sys.stdin.isatty():
            raise RuntimeError("请在交互终端输入密钥")
        decisions.configure_key()
        return 0
    mode = pick_mode(args)
    web = args.command == "web"
    # The desktop daemon has no TTY. Batch invocations must not block on a dialog.
    interactive = web or (args.task is None and sys.stdin.isatty() and sys.stdout.isatty())
    with startup(mode, None if web else Path.cwd(), web and args.background, interactive=interactive):
        return dispatch(args)
