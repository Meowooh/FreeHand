"""macOS permission selection shared by the CLI and desktop service."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading

from freehand import session
from freehand.runtime import auth, decisions, permissions, srt_policy


def sandbox_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / "sandbox"
    return Path(__file__).resolve().parents[2] / "sandbox"


def pick_mode(args):
    if args.permission_mode:
        return args.permission_mode
    if args.command or args.task is not None or not (sys.stdin.isatty() and sys.stdout.isatty()):
        return "auto"
    from freehand import style, tui
    palette = style.PALETTES[style.detect(session.load_settings().get("theme"))]
    selection = tui.select("Freehand · 命令权限", permissions.ROWS, initial=1, filterable=False,
                           subtitle="仅本次启动 · 进入会话后用 /permissions 切换 · Esc 退出",
                           style=style.pt_style(palette))
    return None if selection is None else tuple(permissions.LABELS)[selection]


def probe(root):
    with tempfile.TemporaryDirectory(dir="/private/tmp", prefix="freehand-probe-") as tmp:
        outside = Path(tmp) / "fixture"
        outside.write_text("probe")
        command = f"if /bin/cat {outside} >/dev/null 2>&1; then exit 1; fi; printf ready"
        argv, env = srt_policy.command(root, command)
        test = subprocess.run(argv, env=env, capture_output=True, timeout=15)
        if test.returncode != 0 or test.stdout != b"ready":
            raise RuntimeError("项目沙箱检查失败 " + test.stderr.decode(errors="replace")[:240])


def policy_options():
    path = auth.home() / "guard.json"
    if path.is_symlink():
        raise ValueError("guard.json 不能是符号链接")
    policy = json.loads(path.read_text()) if path.exists() else {}
    if (not isinstance(policy, dict) or set(policy) - {"allow_hosts", "review_roots"}
            or not all(isinstance(v, list) and all(isinstance(s, str) for s in v) for v in policy.values())
            or any(not Path(p).is_absolute() for p in policy.get("review_roots", []))):
        raise ValueError("请检查 guard.json 中的 allow_hosts 和 review_roots")
    return dict(hosts=policy.get("allow_hosts", []), review_roots=policy.get("review_roots", []))


@contextmanager
def startup(mode, project, background=False):
    # A user who explicitly selected full access can still work without Node, a
    # Keychain item, or a functional sandbox. Start the sandbox once on switching back.
    reviewer = decisions.OnDemandReviewer()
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
                    trial.enter_context(srt_policy.session(project, folder, folder / "guard-runner.mjs",
                                                           reviewer, **policy_options()))
                    if project is None:
                        with tempfile.TemporaryDirectory(dir="/private/tmp", prefix="freehand-test-") as tmp:
                            probe(Path(tmp))
                    else:
                        probe(project)
                    stack.enter_context(trial.pop_all())
                ready = True

        with permissions.launch(mode, protect):
            if mode != "full" and not background:
                protect()
            yield


def run(args, dispatch):
    if args.check_permissions:
        from freehand.runtime import agent, checks
        folder = sandbox_dir()
        runner = folder / "guard-runner.mjs"
        checks.check(agent, srt_policy, folder, runner)
        checks.review_checks(agent, srt_policy, folder, runner)
        return 0
    if args.set_decisions_key:
        if not sys.stdin.isatty():
            raise RuntimeError("请在交互终端输入密钥")
        decisions.configure_key()
        return 0
    mode = pick_mode(args)
    if mode is None:
        return 0
    web = args.command == "web"
    with startup(mode, None if web else Path.cwd(), web and args.background):
        return dispatch(args)
