"""Only classify inert strings. No destructive command is executed."""
from unittest.mock import Mock

import pytest

from freehand.runtime import impact, permissions


@pytest.mark.parametrize("script", [
    "/bin/rm -rf build", "cd demo && rm -R folder", "rm --recursive old", "find . -name '*.o' -delete",
    "git reset --hard HEAD~1", "git -C other clean -fdx", "git restore .", "git checkout -- .",
    "psql -c 'DROP DATABASE staging'", "mysql -e 'truncate table t'", "sqlite3 db 'delete from users;'",
    "mongosh --eval 'db.dropDatabase()'", "redis-cli FLUSHALL", "dropdb temp",
    "bash -lc 'rm -rf old'", "pwd\nrm *.cc",
])
def test_destructive_operations_need_a_local_user(script, tmp_path, monkeypatch):
    ask = Mock(return_value=False)
    monkeypatch.setattr(permissions, "dialog", ask)
    with pytest.raises(ValueError):
        impact.confirm(tmp_path, script, interactive=False)
    assert not ask.called
    with pytest.raises(ValueError):
        impact.confirm(tmp_path, script, interactive=True)
    title, message, button = ask.call_args.args
    assert "丢失数据" in title and str(tmp_path) in message and "这一次" in button
    ask.return_value = True
    impact.confirm(tmp_path, script, interactive=True)
    assert ask.call_count == 2


@pytest.mark.parametrize("script", [
    "git status", "git clean -nd", "git clean --dry-run", "rm -f test.o", "git reset --soft HEAD~1",
    "go test ./...", "cmake --build build", "g++ -c foo.cpp", "printf '%s' 'rm -rf docs'",
    "rg 'DROP TABLE' sql", "psql -c 'DELETE FROM tab WHERE id = 3'", "mysql -e 'SELECT * FROM t'",
])
def test_routine_work_does_not_prompt(script, tmp_path, monkeypatch):
    monkeypatch.setattr(permissions, "dialog", Mock(side_effect=AssertionError))
    impact.confirm(tmp_path, script, interactive=True)
