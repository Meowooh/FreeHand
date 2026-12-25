"""Permission selection must never be derived from a task or from project settings."""
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from freehand import access, cli, style, tui
from freehand.runtime import decisions, permissions


def options(**kwargs):
    return SimpleNamespace(**dict(dict(command=None, task=None, permission_mode=None), **kwargs))


@pytest.mark.parametrize("picked, mode", [(0, "ask"), (1, "auto"), (2, "full"), (None, None)])
def test_interactive_choice(monkeypatch, tmp_path, picked, mode):
    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    choose = Mock(return_value=picked)
    monkeypatch.setattr(tui, "select", choose)
    monkeypatch.setattr("freehand.style.detect", lambda *_: next(iter(style.PALETTES)))
    assert access.pick_mode(options()) == mode
    assert choose.call_args.kwargs["initial"] == 1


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
