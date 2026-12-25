"""Permission selection must never be derived from a task or from project settings."""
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


@pytest.mark.parametrize("choice,score,interact,approve,expected,ask", [
    ("allow", .99, True, False, True, False),
    ("deny", .99, True, True, False, False),
    ("uncertain", .99, True, True, True, True),
    ("uncertain", .99, True, False, False, True),
    ("allow", .65, True, True, True, True),
    ("deny", .65, True, True, True, True),
    ("allow", .65, False, True, False, False),
    ("uncertain", .99, False, True, False, False),
    ("invalid", .99, True, True, False, False),
])
def test_decision_handoff(monkeypatch, choice, score, interact, approve, expected, ask):
    from freehand.runtime import checks
    prompt = Mock(return_value=approve)
    monkeypatch.setattr(permissions, "dialog", prompt)
    reviewer = decisions.Reviewer("synthetic-test", lambda *_: (checks.response(choice, score), ""))
    request = {"reviewer": "auto", "project": "/tmp/example", "context": {"command": "fetch", "task": "test"},
               "request": {"kind": "network", "host": "example.invalid", "port": 443}}
    allowed, reason = decisions.adjudicate(reviewer, request, interactive=interact)
    assert allowed is expected and (reason == "approved") is expected
    assert prompt.called is ask and reviewer.calls == 1
    if ask:
        title, message, button = prompt.call_args.args
        assert "自动审批无法确定" in title and button == "允许这一次"
        assert "example.invalid:443" in message and "/tmp/example" in message and "fetch" in message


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
