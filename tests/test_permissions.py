"""Permission selection must never be derived from a task or from project settings."""
import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from freehand import access, cli, tui
from freehand.runtime import decisions, permissions


def options(**kwargs):
    return SimpleNamespace(**dict(dict(command=None, task=None, permission_mode=None), **kwargs))


@pytest.mark.parametrize("flag, mode", [(None, "auto"), ("ask", "ask"), ("auto", "auto"), ("full", "full")])
def test_interactive_start_has_no_permission_dialog(monkeypatch, flag, mode):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    choose = Mock(side_effect=AssertionError("unexpected permission dialog at startup"))
    monkeypatch.setattr(tui, "select", choose)
    assert access.pick_mode(options(permission_mode=flag)) == mode
    choose.assert_not_called()


def test_noninteractive_and_web_never_infer_full_access(monkeypatch):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.setenv("FREEHAND_GUARD_REVIEWER", "full")
    assert access.pick_mode(options()) == "auto"
    assert access.pick_mode(options(task="--full-access")) == "auto"
    assert access.pick_mode(options(command="web")) == "auto"
    assert access.pick_mode(options(permission_mode="ask")) == "ask"
    assert cli.first_message(["--permission-mode", "auto", "web", "--background"], {"web"})[1] is None


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS desktop guard")
def test_headless_guard_failure_returns_one_result_and_never_runs_the_task(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(access, "policy_options", Mock(side_effect=ValueError("guard unavailable")))
    dispatch = Mock(side_effect=AssertionError("must not start without a sandbox"))
    monkeypatch.setattr(cli, "dispatch", dispatch)
    assert cli.main(["--json", "-p", "example"]) == 2
    output = capsys.readouterr()
    assert "guard unavailable" in output.err
    assert json.loads(output.out) == {"type": "result", "status": "error", "error_code": "environment",
                                      "summary": output.err.strip()}
    dispatch.assert_not_called()


def test_explicit_full_access_does_not_need_sandbox_or_key(tmp_path, monkeypatch):
    from freehand.runtime import agent
    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(decisions, "keychain_key", Mock(side_effect=AssertionError))
    monkeypatch.setattr(access, "policy_options", Mock(side_effect=ValueError("unavailable")))
    previous = permissions.default_mode()
    with access.startup("full", tmp_path):
        a = agent.Agent(tmp_path / "session")
        a.load_prompt()
        assert a.permission_mode == "full"
        with pytest.raises(ValueError, match="unavailable"):
            a.set_permission_mode("ask")
        assert a.permission_mode == "full"
    assert permissions.default_mode() == previous


def test_permission_decline_never_approves(monkeypatch):
    response = Mock(return_value=False)
    monkeypatch.setattr(permissions, "dialog", response)
    request = {"kind": "network", "host": "example.invalid", "port": 443}
    assert not permissions.ask({"command": "example"}, request, "project")[0]
    assert not permissions.ask(None, request, "project")[0]
    response.assert_called_once()
    auto = decisions.Reviewer("test", lambda *_: (None, "HTTP 429"))
    assert not auto.review({"task": "demo"}, request)[0]
    assert auto.calls == 1


@pytest.mark.parametrize("choice,interact,approve,expected,ask", [
    ("allow", True, False, True, False),
    ("deny", True, True, False, False),
    ("uncertain", True, True, True, True),
    ("uncertain", True, False, False, True),
    ("allow", False, True, True, False),
    ("deny", False, True, False, False),
    ("uncertain", False, True, False, False),
    ("invalid", True, True, False, False),
])
def test_decision_handoff(monkeypatch, choice, interact, approve, expected, ask):
    from freehand.runtime import checks
    prompt = Mock(return_value=approve)
    monkeypatch.setattr(permissions, "dialog", prompt)
    reply = (None, "uncertain") if choice == "uncertain" else (checks.response(choice), "")
    reviewer = decisions.Reviewer("synthetic-test", lambda *_: reply)
    request = {"reviewer": "auto", "project": "/tmp/example", "context": {"command": "fetch", "task": "test"},
               "request": {"kind": "network", "host": "example.invalid", "port": 443}}
    allowed, reason = decisions.adjudicate(reviewer, request, interactive=interact)
    assert allowed is expected and (reason == "approved") is expected
    assert prompt.called is ask and reviewer.calls == 1
    if ask:
        title, message, button = prompt.call_args.args
        assert "自动审批无法确定" in title and button == "允许这一次"
        assert "example.invalid:443" in message and "项目\nexample" in message and "fetch" in message
        assert "/tmp/example" not in message


@pytest.mark.parametrize("command,task,tty,interactive", [
    (None, None, True, True),
    ("web", None, False, True),
    (None, "scripted", True, False),
    (None, None, False, False),
])
def test_only_desktop_and_interactive_cli_prompt_on_uncertainty(monkeypatch, command, task, tty, interactive):
    from contextlib import nullcontext
    monkeypatch.setattr(sys.stdin, "isatty", lambda: tty)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: tty)
    startup = Mock(return_value=nullcontext())
    monkeypatch.setattr(access, "startup", startup)
    args = options(command=command, task=task, check_permissions=False, set_decisions_key=False, background=False)
    access.run(args, lambda a: 0)
    assert startup.call_args.kwargs["interactive"] is interactive


def failed_request(monkeypatch, reason, *, interactive=True):
    monkeypatch.delenv(decisions.KEY_ENV, raising=False)
    monkeypatch.setattr(decisions, "use_plan", lambda: False)
    monkeypatch.setattr(decisions, "keychain_key", lambda: "")
    reviewer = decisions.OnDemandReviewer(interactive=interactive)
    transport = Mock(return_value=(False, reason))
    monkeypatch.setattr(decisions.Reviewer, "review", transport)
    request = dict(reviewer="auto", project="/example", context={"command": "fetch", "task": "test"},
                   request={"kind": "network", "host": "example.invalid", "port": 443})
    prompt = Mock(return_value=True)
    monkeypatch.setattr(permissions, "dialog", prompt)
    return reviewer, request, prompt, transport


@pytest.mark.parametrize("reason,note", [
    ("HTTP 429 (insufficient_quota)", "额度已用尽"),
    ("HTTP 429", "速率限制"),
    ("HTTP 401", "密钥"),
    ("HTTP 503", "暂时无法使用"),
    ("review key unavailable", "密钥"),
    ("review unavailable", "暂时无法使用"),
])
def test_outage_pauses_review_until_explicit_retry(tmp_path, monkeypatch, reason, note):
    from freehand.runtime.agent import Agent
    review, req, prompt, transport = failed_request(monkeypatch, reason)
    with permissions.launch("auto", lambda: None, review):
        a, b = Agent(tmp_path / "a"), Agent(tmp_path / "b")
        a.load_prompt()
        assert decisions.adjudicate(review, req, interactive=True) == (True, "approved")
        title, message, button = prompt.call_args.args
        assert note in message and "自动审批不可用" in title and button == "允许这一次"
        assert "example.invalid" in message and "fetch" in message and "完全访问" not in message
        assert not decisions.adjudicate(review, req, interactive=True)[0]  # a concurrent, stale wrapper
        assert transport.call_count == prompt.call_count == 1
        assert a.permission_mode == b.permission_mode == permissions.default_mode() == "ask"
        a.set_permission_mode("auto")
        assert a.permission_mode == "auto" and b.permission_mode == "ask"
        assert not review.paused and transport.call_count == 1
        prompt.return_value = False
        assert not decisions.adjudicate(review, req, interactive=True)[0]
        assert transport.call_count == 2 and a.permission_mode == "ask"


def test_outage_in_batch_does_not_prompt(monkeypatch):
    review, req, prompt, transport = failed_request(monkeypatch, "HTTP 503", interactive=False)
    for _ in range(2):
        assert not decisions.adjudicate(review, req, interactive=False)[0]
    assert not prompt.called and transport.call_count == 1


def test_outage_updates_composer_before_local_confirmation(tmp_path, monkeypatch):
    from freehand import server
    review, req, prompt, _ = failed_request(monkeypatch, "HTTP 429")
    with permissions.launch("auto", lambda: None, review):
        hub = server.Hub(tmp_path)
        chat = hub.create(None)
        seen = []
        chat.listeners.append(seen.append)
        prompt.side_effect = lambda *_, **kw: bool(
            seen and seen[-1]["type"] == "permissions" and seen[-1]["mode"] == "ask")
        assert decisions.adjudicate(review, req, interactive=True)[0]
        assert chat.state()["permission_mode"] == "ask"
        assert prompt.call_count == 1


def test_invalid_results_and_hard_denial_stay_denied(monkeypatch):
    review, req, prompt, transport = failed_request(monkeypatch, "denied")
    assert not decisions.adjudicate(review, req, interactive=True)[0]
    assert not prompt.called and not review.paused
    transport.return_value = (False, "invalid schema")
    assert not decisions.adjudicate(review, req, interactive=True)[0]
    assert review.paused and prompt.call_args.args[-1] == "知道了"
