"""Offline Seatbelt checks for Freehand-managed workspaces and neighboring private files."""
from pathlib import Path

import pytest

from freehand import access, inputs, session
from freehand.runtime import codex_sandbox


def test_unattended_destructive_request_stops_before_start(tmp_path):
    project = tmp_path / "example"
    project.mkdir()
    # Only ask the policy to construct an argv. No shell is launched here.
    with pytest.raises(ValueError, match="未获本机确认"):
        codex_sandbox.command(project, "rm -rf build", reviewer="auto")


def test_no_project_scope(tmp_path, monkeypatch):
    state = tmp_path / ".freehand"
    monkeypatch.setenv("FREEHAND_HOME", str(state))
    first = Path(session.info(session.create(None, interactive=True))["cwd"])
    other = Path(session.info(session.create(None, interactive=True))["cwd"])
    protected = [state / "auth.json", state / "guard.json", state / "web.guard.json"]
    outside = [other / "private", state / "sessions" / "marker"]
    for item in protected + outside:
        item.write_text("protected")
    (first / "shortcut").symlink_to(protected[0])
    (first / ".env").write_text("protected")
    (first / ".freehand").mkdir()
    (first / ".freehand" / "private").write_text("protected")
    rc, result = inputs.run_shell("printf ok > made && cat made", first, permission_mode="auto")
    assert rc == 0 and result == "ok"
    for item in outside:
        rc, result = inputs.run_shell(f'cat "{item}" && printf test > "{item}"', first, permission_mode="auto")
        assert rc != 0 and "protected" in result and item.read_text() == "protected"
    for item in [first / ".env", first / ".freehand" / "private"]:
        rc, result = inputs.run_shell(f'cat "{item}" && printf test > "{item}"', first, permission_mode="auto")
        assert rc == 0 and result == "protected" and item.read_text() == "test"
    for item in [*protected, first / "shortcut"]:
        rc, result = inputs.run_shell(f'cat "{item}" && printf test > "{item}"', first, permission_mode="auto")
        assert rc != 0 and "protected" not in result
        rc, result = inputs.run_shell(f'printf test > "{item}"', first, permission_mode="auto")
        assert rc != 0 and item.read_text() == "protected"
    for root in (state, state / "workspaces", state / "sessions"):
        with pytest.raises(ValueError):
            codex_sandbox.validate_project(root, access.sandbox_dir(), web_workspace=True)
    with pytest.raises(ValueError):
        codex_sandbox.validate_project(first, access.sandbox_dir())  # not an eligible CLI or external review root
    link = state / "workspaces" / "20260101-123456-abcdef"
    link.symlink_to(first, target_is_directory=True)
    with pytest.raises(ValueError):
        codex_sandbox.validate_project(link, access.sandbox_dir(), web_workspace=True)
