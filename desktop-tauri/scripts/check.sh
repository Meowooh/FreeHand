#!/bin/bash
# The in-process Hub tests bypass cli.main. Run them with the actual web policy.
set -euo pipefail
cd "$(dirname "$0")/../.."
: "${FH_WORK:?Set FH_WORK to a private build directory}"
[[ "$FH_WORK" = /* && "$FH_WORK" != / && "$(uname -m)" = arm64 && "$(uname -s)" = Darwin ]]
test -x /opt/homebrew/bin/node
test -r sandbox/node_modules/@anthropic-ai/sandbox-runtime/dist/cli.js
pyflakes src tests .github/scripts desktop-tauri/scripts desktop-tauri/tests
node --test desktop-tauri/tests/bridge.test.js tests/desktop_permissions.js
node --check desktop-tauri/ui/smoke.js
node --check desktop-tauri/ui/local.js
python desktop-tauri/scripts/bundle.py --test
(
  export HOME="$FH_WORK/test-home" TMPDIR="$FH_WORK/tmp" PYTHONDONTWRITEBYTECODE=1
  export FREEHAND_HOME="$HOME/.freehand"
  mkdir -p "$HOME" "$TMPDIR"
  unset OPENAI_API_KEY ANTHROPIC_API_KEY FREEHAND_DECISIONS_API_KEY GITHUB_TOKEN GH_TOKEN
  python -m pytest -q --tb=short tests/test_permissions.py tests/test_impact.py tests/test_daemon.py \
    tests/test_release_workflows.py desktop-tauri/tests/test_decision_key.py
  PYTHONPATH="$PWD/desktop-tauri/tests" python -m pytest -p tauri_guard -q --tb=short \
    desktop-tauri/tests/test_workspace.py tests/test_server.py tests/test_no_project.py \
    tests/test_workbench.py tests/test_web_server_extras.py tests/test_user_input.py
)
