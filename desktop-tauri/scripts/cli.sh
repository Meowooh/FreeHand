#!/bin/bash
# Run in a virtual environment created from uv.lock with PyInstaller installed.
set -euo pipefail
cd "$(dirname "$0")/../.."
: "${FH_WORK:?Set FH_WORK to an absolute, private build directory}"
[[ "$FH_WORK" = /* && "$FH_WORK" != / ]]
mkdir -p "$FH_WORK"/{dist,freeze}
python sandbox/build.py
python -m PyInstaller --noconfirm --clean --onedir --name freehand \
  --distpath "$FH_WORK/dist" --workpath "$FH_WORK/freeze" --specpath "$FH_WORK/freeze" \
  --collect-all freehand --collect-all anthropic --collect-all prompt_toolkit --collect-all rich \
  --hidden-import freehand.terminal_child --hidden-import freehand.__main__ \
  --paths "$PWD/desktop" --hidden-import bundle_entry desktop-tauri/scripts/entry.py
app="$FH_WORK/dist/freehand"
mkdir -p "$app/sandbox"
cp "$FH_WORK/rust-target/release/freehand-codex-sandbox" "$app/sandbox/"
FREEHAND_HOME="$FH_WORK/probe" "$app/freehand" --version
