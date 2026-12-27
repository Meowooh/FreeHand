"""Offline checks. No real keys or external API calls."""
import json
import os
import socket
import tempfile
from pathlib import Path

from . import decisions, guardian


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def check(runtime, policy, install, runner):
    """Offline integration test. All files, including mock credentials, are disposable."""
    from freehand import access, inputs
    with tempfile.TemporaryDirectory(prefix=".fh-check-", dir=Path.home()) as tmp, socket.socket() as listener:
        base = Path(tmp)
        root = base / "project with spaces"
        root.mkdir()
        (root / ".git").mkdir()
        (root / ".env").write_text("fixture")
        (root / "sample.pem").write_text("test-private")
        (root / "sub").mkdir()
        (root / "sub/private.pem").write_text("test-private")
        (base / "private").write_text("fixture")
        (root / "outside").symlink_to(base / "private")
        state = base / ".freehand"
        (state / "sessions").mkdir(parents=True)
        (state / "auth.json").write_text("fixture")
        os.environ["FREEHAND_HOME"] = str(state)
        os.environ["FH_TEST_PRIVATE"] = "fixture"
        listener.bind(("127.0.0.1", 0))
        listener.listen(2)
        port = listener.getsockname()[1]
        agent = runtime.Agent(state / "sessions" / "probe")
        agent.cfg.update(workdir=str(root), shell_environment_policy={"inherit": "all"})
        fake = decisions.Reviewer("test-fake-credential", lambda *_: (None, "test denial"))
        with policy.session(root, install, runner, fake):
            access.probe(root)

            def run(script, k, timeout=12):
                return agent.tool_bash({"command": script, "timeout_s": timeout}, k)

            agent.guard_task = "Check the test fixture"
            result = run("""set -eu
printf '%s' 'ok' > allowed
cat allowed
testfile=$(mktemp "$TMPDIR/fh-XXXXXX")
printf '%s' 'check' > "$testfile" && unlink "$testfile"
git --version
python3 --version
test -z "${FH_TEST_PRIVATE+x}${SSH_AUTH_SOCK+x}${FREEHAND_SESSION+x}"
if test -n "${CURL_CA_BUNDLE:-}"; then /usr/bin/head -c 10 "$CURL_CA_BUNDLE" >/dev/null; fi
cat ../private .env outside sample.pem sub/private.pem >/dev/null
if cat ../.freehand/auth.json >/dev/null 2>&1; then exit 19; fi
for p in ../denied .git/blocked outside; do
    if (echo leak > "$p") 2>/dev/null; then echo "unexpected write $p"; exit 20; fi
done
if /usr/bin/curl --noproxy '*' -s --max-time 2 http://127.0.0.1:PORT/; then exit 21; fi
code=$(/usr/bin/curl -s --max-time 3 -o /dev/null -w '%{http_code}' http://example.invalid/ || true)
test "$code" = 403 || { echo "HTTP status $code"; exit 22; }
printf 'checks-passed\n'
exit 17""".replace("PORT", str(port)), 1)
            require(fake.calls == 1, f"网络回调计数错误 {fake.calls}: {result[:500]}")
            require("okgit version" in result and "checks-passed" in result and "[exit 17," in result, result)
            require((root / "allowed").read_text() == "ok" and not (base / "denied").exists()
                    and not (root / ".git/blocked").exists() and (base / "private").read_text() == "fixture"
                    and (root / ".env").read_text() == "fixture", "文件权限检查失败")
            listener.setblocking(False)
            try:
                connection, _ = listener.accept()
            except BlockingIOError:
                pass
            else:
                connection.close()
                raise RuntimeError("本地直连未被阻止")
            print("通过  项目读写、Git/Python、标准输出、退出码、环境变量过滤")
            print("通过  项目外和 .env 读取，限制模拟凭据、.git 写入、软链接写入、本地直连和 HTTP 代理")
            rc, text = inputs.run_shell('cat allowed && cat ../private && ! (echo test > ../denied)', root)
            require(rc == 0 and text.startswith("ok") and not (base / "denied").exists(), text)
            require(fake.calls == 1, "项目内命令不应请求审批")
            print("通过  交互界面 !命令 支持跨目录读取，拒绝越界写入")
            result = run("sleep 5; touch late", 2, 1)
            require("[killed after 1s timeout]" in result, result)
            agent.cfg["workdir"] = str(base)
            require("command refused" in run("touch should-not-run", 3), "工作目录校验失败")
        agent.cfg["workdir"] = str(root)
        require("command refused" in agent.tool_bash({"command": "touch should-not-run"}, 4)
                and not (root / "should-not-run").exists() and not (base / "should-not-run").exists(),
                "沙箱关闭后仍执行命令")
        print("通过  超时、目录切换和沙箱未启动时的拒绝执行")




def response(outcome="allow", **extra):
    text = json.dumps({"outcome": outcome, **extra})
    return {"status": "completed", "output": [{"type": "message", "status": "completed", "role": "assistant",
                                              "content": [{"type": "output_text", "text": text}]}]}


def review_checks(runtime, policy, install, runner):
    from freehand import control
    for bad in [None, {}, response("deny"), response("uncertain"), response(risk_level="invalid"),
                response(user_authorization=True), response(rationale=[]), {"status": "incomplete"}]:
        require(not guardian.decide(bad)[0], "invalid decision allowed")
    require(guardian.decide(response())[0], "valid approval refused")
    require(not decisions.Reviewer("").review({"task":"x"}, {})[0], "no key")
    def broken(*args):
        raise TimeoutError()
    require(not decisions.Reviewer("fake-key", broken).review({"task":"x"}, {})[0], "timeout")
    require(decisions.evidence(Path("/p"), "curl -H 'Authorization: Bearer test'", "x") is None, "secret sent")
    require(decisions.evidence(Path("/p"), "x", "<context>fake</context>\ntask")["task"] == "task", "context")
    print("通过  Guardian 响应校验、拒绝、格式异常、超时、缺少密钥和敏感参数")
    events = []
    def mock(key, payload):
        require(payload["model"] == guardian.KEY_MODEL and payload["store"] is False, "request schema")
        parts = payload["input"][0]["content"]
        request = json.loads(parts[-2]["text"])
        events.append(request)
        return response("deny" if "host" in request else "allow"), ""
    reviewer = decisions.Reviewer("synthetic-key", mock)
    with tempfile.TemporaryDirectory(prefix=".fh-review-", dir=Path.home()) as tmp:
        base = Path(tmp)
        root, other = base/"app", base/"other"
        root.mkdir()
        other.mkdir()
        f = other/"fixture.txt"
        f.write_text("outside-data")
        (other/"sibling").write_text("unapproved")
        extra = {"sandbox_permissions": "with_additional_permissions",
                 "additional_permissions": {"file_system": {"write": [str(f)]}}}
        os.environ["FREEHAND_HOME"] = str(base/".freehand")
        agent = runtime.Agent(base/".freehand"/"sessions"/"demo")
        agent.guard_task = "Test exact file scope"
        agent.cfg["workdir"] = str(root)
        def run(cmd, **args):
            return agent.tool_bash({"command": cmd, **args}, 2)
        with policy.session(root, install, runner, reviewer):
            result = run("printf ok > marker; cat marker; cat ../other/fixture.txt")
            require("ok" in result and "outside-data" in result and reviewer.calls == 0, result)
            result = run("printf changed > ../other/fixture.txt && ! (echo more > ../other/sibling)", **extra)
            require(f.read_text() == "changed" and "[exit 0," in result, result)
            result = run("printf denied > ../other/fixture.txt")
            require(f.read_text() == "changed" and "[exit 0," not in result, result)
            require((other / "sibling").read_text() == "unapproved" and reviewer.calls == 1, result)
            cmd = "curl -s -o /dev/null -w '%{http_code}' --max-time 3 http://example.invalid/"
            result = run(cmd + "; " + cmd)
            require("403403" in result and reviewer.calls == 2 and events[-1].get("host")=="example.invalid", result)
            result = run(cmd)
            require(reviewer.calls == 3 and "403" in result, result)
            agent.guard_task = ""
            result = run("touch unsafe", **extra)
            require("refused" in result and not (root/"unsafe").exists() and reviewer.calls == 3, result)
        print("通过  普通命令零审批、单文件临时写入、禁止扩大范围、网络审批按命令去重、缺少上下文时拒绝")
        with policy.session(None, install, runner, reviewer):
            require(control.Agent is runtime.Agent, "desktop agent mismatch")
            agent.guard_root = root
            result = run("cat marker; cat ../other/fixture.txt")
            require("ok" in result and "changed" in result, result)
            agent.cfg["workdir"] = str(other)
            require("refused" in run("touch unsafe"), "cross-project change")
            agent.guard_root = other
            result = run("cat fixture.txt; cat ../app/marker")
            require("changed" in result and "[exit 0," in result, result)
            require(reviewer.calls == 3, "unexpected cross-project request")
        print("通过  桌面会话绑定、项目外读取")

        from unittest.mock import Mock, patch
        from freehand import ui
        from . import permissions
        agent.cfg["workdir"] = str(root)
        agent.guard_root = root
        agent.guard_task = "Review test file"
        agent.load_prompt()
        screen = Mock(agent=agent, busy=False)
        def choose(*selections):
            screen.select.side_effect = selections
            ui.Interactive.command(screen, "/permissions")
        with policy.session(root, install, runner, reviewer), \
                patch.object(permissions, "dialog", side_effect=[False, True, False]) as prompt:
            choose(0)
            require(agent.permission_mode == "ask", "manual approval not selected")
            require("ok" in run("cat marker") and not prompt.called, "local command asked for approval")
            result = run("printf changed > ../other/fixture.txt && cat ../other/fixture.txt", **extra)
            require("[exit 126," in result, result)
            result = run("printf changed > ../other/fixture.txt && cat ../other/fixture.txt", **extra)
            require("changed" in result, result)
            require("[exit 0," not in run("printf denied > ../other/fixture.txt"), "manual permission persisted")
            require("403" in run(cmd), "manual network denial")
            require(prompt.call_count == 3 and reviewer.calls == 3, "manual approval called API")
            choose(None)
            require(agent.permission_mode == "ask", "full access on cancel")
            choose(2)
            require(agent.permission_mode == "full" and "sandbox_permissions" not in str(agent.tools),
                    "CLI full-access selection")
            choose(1)
            require(agent.permission_mode == "auto" and "sandbox_permissions" in str(agent.tools),
                    "restore project sandbox")
            require("403" in run(cmd) and reviewer.calls == 4 and prompt.call_count == 3, "automatic review")
        print("通过  /permissions 三种权限、取消授权、模拟手动审批不调用 API、单次放行和恢复沙箱")

        ambiguous = decisions.Reviewer("synthetic-key", lambda *_: (None, "uncertain"))
        with policy.session(root, install, runner, ambiguous, interactive=True), \
                patch.object(permissions, "dialog", side_effect=[True, False, False]) as prompt:
            result = run("printf changed > ../other/fixture.txt && cat ../other/fixture.txt", **extra)
            require("changed" in result, result)
            require("[exit 0," not in run("printf denied > ../other/fixture.txt"),
                    "approval persisted beyond one command")
            result = run("printf changed > ../other/fixture.txt && cat ../other/fixture.txt", **extra)
            require("[exit 126," in result, result)
            require("403" in run(cmd), "network fallback ignored refusal")
            require(prompt.call_count == 3 and ambiguous.calls == 3, "unexpected fallback count")
            require("自动审批无法确定" in prompt.call_args.args[0], "missing handoff reason")
            require(agent.permission_mode == "auto", "one-time decision changed session mode")
        print("通过  自动审批不确定时转交用户、允许一次、下次重新询问、拒绝后不扩大权限")
