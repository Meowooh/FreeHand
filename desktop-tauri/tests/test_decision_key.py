"""Exercise the bundled key helper with an anonymous pipe and a simulated keychain."""
import importlib.util
import os
from pathlib import Path
import subprocess
from unittest.mock import Mock

import pytest

from freehand.runtime import decisions

ENTRY = Path(__file__).parents[1] / "scripts" / "entry.py"
spec = importlib.util.spec_from_file_location("tauri_entry", ENTRY)
entry = importlib.util.module_from_spec(spec)
spec.loader.exec_module(entry)


def invoke(action, data=b""):
    read, write = os.pipe()
    with os.fdopen(read, "rb") as stream:
        with os.fdopen(write, "wb") as sender:
            sender.write(data)
        return entry.decision_key(action, stream)


@pytest.mark.parametrize("status, expected", [(0, 0), (44, 44), (1, 1), (-9, 1)])
def test_status_only_requests_item_metadata(status, expected, monkeypatch):
    run = Mock(return_value=subprocess.CompletedProcess([], status))
    monkeypatch.setattr(subprocess, "run", run)
    assert invoke("status") == expected
    args, kwargs = run.call_args
    assert args[0] == ["/usr/bin/security", "find-generic-password", *decisions.KEYCHAIN]
    assert kwargs["stdin"] == kwargs["stdout"] == kwargs["stderr"] == subprocess.DEVNULL


def test_locked_or_timed_out_keychain_is_never_reported_as_missing(monkeypatch):
    monkeypatch.setattr(subprocess, "run", Mock(side_effect=subprocess.TimeoutExpired("security", 5)))
    assert invoke("status") == 1


def test_add_replace_and_verify_never_use_argv_or_return_the_value(monkeypatch, capsys):
    stored = None
    writes = []

    def run(args, **kwargs):
        nonlocal stored
        assert args[0] == "/usr/bin/security"
        if args[1:] == ["-i"]:
            data = kwargs["input"]
            assert kwargs["capture_output"] is True
            assert data.startswith(b"add-generic-password ") and data.count(b"\n") == 1
            writes.append(b" -U " in data)
            stored = data.split(b" -w ")[-1].strip()
            return subprocess.CompletedProcess(args, 0)
        assert args[1:] in (["find-generic-password", *decisions.KEYCHAIN],
                            ["find-generic-password", *decisions.KEYCHAIN, "-w"])
        return subprocess.CompletedProcess(args, 0 if stored else 44, stored if args[-1] == "-w" else b"")

    monkeypatch.setattr(subprocess, "run", run)
    first = b"sk-" + b"a" * 240
    second = b"sk-" + b"b" * 400
    assert invoke("status") == 44
    assert invoke("replace", first) == 3
    assert invoke("add", first) == 0
    assert stored == first and invoke("status") == 0
    assert invoke("add", second) == 3 and stored == first
    assert invoke("replace", second) == 0
    assert stored == second and writes == [False, True]
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("data", [b"", b"sk-short", b"bad\ncommand", b"sk-" + b"x" * 510, b"\xff"])
def test_bad_input_never_reaches_the_writer(data, monkeypatch):
    monkeypatch.setattr(decisions, "keychain_configured", lambda: True)
    run = Mock(side_effect=AssertionError("unexpected access to keychain"))
    monkeypatch.setattr(subprocess, "run", run)
    assert invoke("replace", data) == 2
    run.assert_not_called()


def test_refuse_non_pipe_and_unrecognized_actions(tmp_path, monkeypatch):
    monkeypatch.setattr(decisions, "keychain_configured", Mock(side_effect=AssertionError))
    with (tmp_path / "example").open("wb+") as stream:
        assert entry.decision_key("add", stream) == 1
    assert invoke("read") == 1


def test_failed_verification_does_not_report_success(monkeypatch):
    monkeypatch.setattr(decisions, "keychain_configured", lambda: True)
    monkeypatch.setattr(subprocess, "run", Mock(return_value=subprocess.CompletedProcess([], 0, b"different")))
    assert invoke("replace", b"sk-" + b"a" * 120) == 1


def test_next_review_picks_up_rotation_without_resuming_paused_chats(monkeypatch):
    monkeypatch.delenv(decisions.KEY_ENV, raising=False)
    monkeypatch.setattr(decisions, "use_plan", lambda: False)
    read = Mock(side_effect=["first", "second", "", "third"])
    monkeypatch.setattr(decisions, "keychain_key", read)
    seen = []

    def review(self, context, request):
        seen.append(self.key)
        return (True, "allowed") if self.key else (False, "review key unavailable")

    monkeypatch.setattr(decisions.Reviewer, "review", review)
    check = decisions.OnDemandReviewer()
    read.assert_not_called()
    context = {"command": "demo"}
    assert check.review(context, {})[0]
    assert check.review(context, {})[0]
    assert not check.review(context, {})[0] and check.paused
    assert not check.review(context, {})[0] and read.call_count == 3
    check.retry()
    assert check.review(context, {})[0]
    assert seen == ["first", "second", "", "third"]
