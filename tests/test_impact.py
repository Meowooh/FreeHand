"""Only classify inert strings. No destructive command is executed."""
import sys

import pytest

from freehand.runtime import codex_native

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="macOS Codex sandbox")


@pytest.mark.parametrize("script", ["/bin/rm -rf build", "bash -lc 'rm -rf old'", "rm -f test.o"])
def test_codex_dangerous_command_review(script):
    assert codex_native.invoke("inspect", {"command": script})["prompt"]


@pytest.mark.parametrize("script", [
    "cd demo && rm -R folder", "rm --recursive old", "find . -name '*.o' -delete",
    "git reset --hard HEAD~1", "git -C other clean -fdx", "git restore .", "git checkout -- .",
    "psql -c 'DROP DATABASE staging'", "mysql -e 'truncate table t'", "sqlite3 db 'delete from users;'",
    "mongosh --eval 'db.dropDatabase()'", "redis-cli FLUSHALL", "dropdb temp", "pwd\nrm *.cc",
    "git status", "git clean -nd", "git clean --dry-run", "git reset --soft HEAD~1",
    "go test ./...", "cmake --build build", "g++ -c foo.cpp", "printf '%s' 'rm -rf docs'",
    "rg 'DROP TABLE' sql", "psql -c 'DELETE FROM tab WHERE id = 3'", "mysql -e 'SELECT * FROM t'",
])
def test_codex_defers_to_workspace_sandbox(script):
    assert not codex_native.invoke("inspect", {"command": script})["prompt"]
