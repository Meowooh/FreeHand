#!/bin/sh
# Build on each target OS/architecture. Never copy a developer's home, settings or credentials into the bundle.
set -eu
cd "$(dirname "$0")/../.."
uv run --with pyinstaller pyinstaller --noconfirm --clean --onedir --name freehand \
  --distpath desktop/runtime --workpath desktop/.pyinstaller --specpath desktop/.pyinstaller \
  --collect-all freehand --collect-all anthropic --collect-all prompt_toolkit --collect-all rich \
  --hidden-import freehand.terminal_child --hidden-import freehand.__main__ desktop/bundle_entry.py
if [ "$(uname -s)" = Darwin ]; then
  mkdir -p desktop/runtime/freehand/sandbox
  cp sandbox/package*.json sandbox/guard-runner.mjs desktop/runtime/freehand/sandbox/
  npm ci --prefix desktop/runtime/freehand/sandbox --ignore-scripts --no-fund --no-audit
fi
FREEHAND_HOME="$(mktemp -d)" desktop/runtime/freehand/freehand --version
