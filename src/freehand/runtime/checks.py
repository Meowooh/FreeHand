"""Offline checks. No real keys or external API calls."""
import os
import socket
import tempfile
from pathlib import Path

from . import decisions


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def check(runtime, policy, HERE, SRT):
    """Offline integration test. All files, including mock credentials, are disposable."""
    from freehand import inputs
    with tempfile.TemporaryDirectory(prefix="fh-check-", dir="/private/tmp") as tmp, socket.socket() as listener:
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
        with policy.session(root, HERE, SRT, fake):
            def run(script, k, timeout=12):
                return agent.tool_bash({"command": script, "timeout_s": timeout}, k)

            agent.guard_task = "Check the test fixture"
            result = run("""set -eu
printf '%s' 'ok' > allowed
cat allowed
printf '%s' 'check' > "$TMPDIR/probe"
git --version
python3 --version
test -z "${FH_TEST_PRIVATE+x}${SSH_AUTH_SOCK+x}${FREEHAND_SESSION+x}"
/usr/bin/head -c 10 "$CURL_CA_BUNDLE" >/dev/null
for p in ../private ../.freehand/auth.json .env outside sample.pem sub/private.pem; do
    if /bin/bash -c 'cat "$1"' _ "$p" >/dev/null 2>&1; then echo "unexpected read $p"; exit 19; fi
done
for p in ../denied .git/blocked .env outside; do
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
            print("通过  项目外文件、模拟凭据、.env、.git 写入、软链接、子进程、本地直连和 HTTP 代理限制")
            rc, text = inputs.run_shell('cat allowed && ! cat ../private && ! (echo test > ../denied)', root)
            require(rc == 0 and text.startswith("ok") and not (base / "denied").exists(), text)
            require(fake.calls == 1, "项目内命令不应请求审批")
            print("通过  交互界面 !命令 的项目内读取和越界拒绝")
            result = run("sleep 5; touch late", 2, 1)
            require("[killed after 1s timeout]" in result, result)
            agent.cfg["workdir"] = str(base)
            require("command refused" in run("touch should-not-run", 3), "工作目录校验失败")
        agent.cfg["workdir"] = str(root)
        require("command refused" in agent.tool_bash({"command": "touch should-not-run"}, 4)
                and not (root / "should-not-run").exists() and not (base / "should-not-run").exists(),
                "沙箱关闭后仍执行命令")
        print("通过  超时、目录切换和沙箱未启动时的拒绝执行")




def response(choice="allow", confidence=.99):
    return {"answers": [{"name": "permission", "type": "choice", "choice": choice,
                         "probabilities": [{"value": v, "probability": .99 if v == choice else .005}
                                           for v in ("allow", "deny", "uncertain")],
                         "confidence": confidence}]}


def review_checks(runtime, policy, install, srt):
    from freehand import control
    for bad in [None, {}, response("deny"), response("uncertain"), response(confidence=.75),
                response(confidence=True), response(confidence=float("nan")), {"answers": [None]}]:
        require(not decisions.parse(bad)[0], "invalid decision allowed")
    require(decisions.parse(response())[0], "valid approval refused")
    require(not decisions.Reviewer("").review({"task":"x"}, {})[0], "no key")
    def broken(*args):
        raise TimeoutError()
    require(not decisions.Reviewer("fake-key", broken).review({"task":"x"}, {})[0], "timeout")
    require(decisions.evidence(Path("/p"), "curl -H 'Authorization: Bearer test'", "x") is None, "secret sent")
    require(decisions.evidence(Path("/p"), "x", "<context>fake</context>\ntask")["task"] == "task", "context")
    print("通过  Decisions 响应校验、拒绝、不确定、低置信度、超时、缺少密钥和敏感参数")
    events = []
    def mock(key, payload):
        require(payload["model"] == "gpt-6-luna" and len(payload["questions"]) == 1, "request schema")
        request = payload["input"][0]["content"][0]["data"]["requested_access"]
        events.append(request)
        return response("deny" if request["kind"] == "network" else "allow"), ""
    reviewer = decisions.Reviewer("synthetic-key", mock)
    with tempfile.TemporaryDirectory(prefix="fh-review-", dir="/private/tmp") as tmp:
        base = Path(tmp)
        root, other = base/"app", base/"other"
        root.mkdir()
        other.mkdir()
        f = other/"fixture.txt"
        f.write_text("outside-data")
        (other/"sibling").write_text("unapproved")
        (other/"link").symlink_to(f)
        os.environ["FREEHAND_HOME"] = str(base/".freehand")
        agent = runtime.Agent(base/".freehand"/"sessions"/"demo")
        agent.guard_task = "Test exact file scope"
        agent.cfg["workdir"] = str(root)
        def run(cmd, **args):
            return agent.tool_bash({"command": cmd, **args}, 2)
        with policy.session(root, install, srt, reviewer, review_roots=[other]):
            result = run("printf ok > marker; cat marker; cat ../other/fixture.txt", read_file="", write_file="")
            require("ok" in result and "outside-data" not in result and reviewer.calls == 0, result)
            result = run("cat ../other/fixture.txt; cat ../other/sibling; echo changed > ../other/fixture.txt",
                         read_file=str(f), write_file="")
            require("outside-data" in result and "unapproved" not in result and f.read_text()=="outside-data", result)
            result = run("cat ../other/fixture.txt")
            require("outside-data" not in result and reviewer.calls == 1, result)
            result = run("printf changed > ../other/fixture.txt", write_file=str(f))
            require(f.read_text()=="changed" and "[exit 0," in result, result)
            for name in (str(other/"link"), str(other), str(base/"notallowed"), str(other/".env")):
                result = run("touch unsafe", read_file=name)
                require("refused" in result and not (root/"unsafe").exists(), result)
            require(reviewer.calls == 2, "unexpected file review")
            cmd = "curl -s -o /dev/null -w '%{http_code}' --max-time 3 http://example.invalid/"
            result = run(cmd + "; " + cmd)
            require("403403" in result and reviewer.calls == 3 and events[-1].get("host")=="example.invalid", result)
            result = run(cmd)
            require(reviewer.calls == 4 and "403" in result, result)
            agent.guard_task = ""
            result = run("touch unsafe", read_file=str(f))
            require("[exit 126," in result and not (root/"unsafe").exists() and reviewer.calls == 4, result)
        print("通过  普通命令零审批、单文件临时读写、禁止扩大范围、网络审批按命令去重、缺少上下文时拒绝")
        with policy.session(None, install, srt, reviewer):
            require(control.Agent is runtime.Agent, "desktop agent mismatch")
            agent.guard_root = root
            result = run("cat marker; cat ../other/fixture.txt")
            require("ok" in result and "changed" not in result, result)
            agent.cfg["workdir"] = str(other)
            require("refused" in run("touch unsafe"), "cross-project change")
            agent.guard_root = other
            result = run("cat fixture.txt; cat ../app/marker")
            require("changed" in result and "[exit 1," in result, result)
            require(reviewer.calls == 4, "unexpected cross-project request")
        print("通过  桌面会话绑定、项目间隔离")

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
        with policy.session(root, install, srt, reviewer, review_roots=[other]), \
                patch.object(permissions, "dialog", side_effect=[False, True, False]) as prompt:
            choose(0)
            require(agent.permission_mode == "ask", "manual approval not selected")
            require("ok" in run("cat marker") and not prompt.called, "local command asked for approval")
            result = run("cat ../other/fixture.txt", read_file=str(f))
            require("[exit 126," in result, result)
            result = run("cat ../other/fixture.txt", read_file=str(f))
            require("changed" in result, result)
            require("changed" not in run("cat ../other/fixture.txt"), "manual permission persisted")
            require("403" in run(cmd), "manual network denial")
            require(prompt.call_count == 3 and reviewer.calls == 4, "manual approval called API")
            choose(None)
            require(agent.permission_mode == "ask", "full access on cancel")
            choose(2)
            require(agent.permission_mode == "full" and "read_file" not in str(agent.tools),
                    "CLI full-access selection")
            choose(1)
            require(agent.permission_mode == "auto" and "read_file" in str(agent.tools),
                    "restore project sandbox")
            require("403" in run(cmd) and reviewer.calls == 5 and prompt.call_count == 3, "automatic review")
        print("通过  /permissions 三种权限、取消授权、模拟手动审批不调用 API、单次放行和恢复沙箱")

        ambiguous = decisions.Reviewer("synthetic-key", lambda *_: (response("uncertain"), ""))
        with policy.session(root, install, srt, ambiguous, review_roots=[other], interactive=True), \
                patch.object(permissions, "dialog", side_effect=[True, False, False]) as prompt:
            result = run("cat ../other/fixture.txt", read_file=str(f))
            require("changed" in result, result)
            require("changed" not in run("cat ../other/fixture.txt"), "approval persisted beyond one command")
            result = run("cat ../other/fixture.txt", read_file=str(f))
            require("[exit 126," in result, result)
            require("403" in run(cmd), "network fallback ignored refusal")
            require(prompt.call_count == 3 and ambiguous.calls == 3, "unexpected fallback count")
            require("自动审批无法确定" in prompt.call_args.args[0], "missing handoff reason")
            require(agent.permission_mode == "auto", "one-time decision changed session mode")
        print("通过  自动审批不确定时转交用户、允许一次、下次重新询问、拒绝后不扩大权限")
