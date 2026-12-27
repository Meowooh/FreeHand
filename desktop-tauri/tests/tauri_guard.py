"""Use the desktop guard for upstream tests that construct a web Hub directly."""
import sys

import pytest

from freehand import access
from freehand.runtime import decisions, permissions, codex_sandbox


@pytest.fixture(autouse=True)
def web_guard(monkeypatch):
    if sys.platform != "darwin":
        pytest.fail("Run the desktop guard tests on macOS")
    # These tests construct Hub directly instead of invoking cli.main. Supply
    # the same web policy, without any login, live reviewer, or native prompts.
    monkeypatch.delenv(decisions.KEY_ENV, raising=False)
    monkeypatch.setattr(decisions, "keychain_key", lambda: "")
    folder = access.sandbox_dir()
    reviewer = decisions.OnDemandReviewer(interactive=False)
    with permissions.launch("auto", None, reviewer):
        with codex_sandbox.session(None, folder, folder / "freehand-codex-sandbox", reviewer):
            yield
