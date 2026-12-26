"""Local confirmation for common destructive shell operations inside a writable project.

This is an accident guard, not an interpreter. The actual isolation boundary remains Seatbelt.
"""
from __future__ import annotations

import re
import shlex
from pathlib import Path

if __package__:
    from . import permissions
else:
    import permissions


_SQL = re.compile(r"\b(?:DROP\s+(?:DATABASE|SCHEMA|TABLE)|TRUNCATE(?:\s+TABLE)?|"
                  r"DELETE\s+FROM\s+[^\s;]+(?:\s*;|\s*$))", re.I)


def _operation(words, depth):
    while words and (words[0] in ("!", "command", "exec", "env", "time", "sudo", "then", "do")
                     or re.match(r"^[a-zA-Z_][a-zA-Z0-9_]*=", words[0])):
        words = words[1:]
    if not words:
        return ""
    tool, args = Path(words[0]).name, words[1:]
    if tool in ("sh", "bash", "zsh") and depth < 2:
        for index, option in enumerate(args[:-1]):
            if option.startswith("-") and "c" in option:
                return classify(args[index + 1], depth + 1)
    if tool == "rm":
        if any(arg == "--recursive" or re.match(r"^-[^-]*[rR]", arg) or "*" in arg for arg in args):
            return "递归或批量删除文件"
    if tool == "find" and "-delete" in args:
        return "按条件批量删除文件"
    if tool == "git":
        if "reset" in args and "--hard" in args:
            return "丢弃未提交的 Git 改动"
        if "clean" in args and not any(arg == "--dry-run" or re.match(r"^-[^-]*n", arg) for arg in args):
            return "删除未跟踪的项目文件"
        if ("restore" in args or ("checkout" in args and "--" in args)) and "." in args:
            return "批量还原工作区文件"
    if tool in ("psql", "mysql", "mariadb", "sqlite3", "sqlcmd", "clickhouse-client"):
        if _SQL.search(" ".join(args)):
            return "删除数据库对象或清空表"
    if tool in ("mongosh", "mongo") and re.search(r"\.(?:dropDatabase|drop)\s*\(", " ".join(args)):
        return "删除数据库或集合"
    if tool == "dropdb" or (tool == "redis-cli" and any(arg.upper() in ("FLUSHDB", "FLUSHALL") for arg in args)):
        return "删除数据库或清空数据"
    return ""


def classify(script, depth=0):
    if not script:
        return ""
    separators = ";&|()\n"
    parser = shlex.shlex(script, posix=True, punctuation_chars=separators)
    parser.whitespace = " \t\r"
    parser.whitespace_split = True
    parser.commenters = ""
    words = []
    try:
        for word in parser:
            if word and all(c in separators for c in word):
                reason = _operation(words, depth)
                if reason:
                    return reason
                words = []
            else:
                words.append(word)
    except ValueError:
        # Incomplete quoting cannot be treated as evidence that an operation is safe.
        return _operation(words, depth)
    return _operation(words, depth)


def confirm(root, command, *, interactive, selection=None):
    reason = classify(command)
    if not reason:
        return
    message = (f"这条命令可能{reason}。请确认目标和备份。沙箱仍会限制项目外的访问。"
               f"\n\n项目\n{permissions.display_text(str(root))}\n\n命令\n{permissions.display_text(command)}")
    if not interactive or not permissions.dialog("Freehand · 有丢失数据的风险", message, "仅运行这一次",
                                                 selection=selection):
        raise ValueError(f"未获本机确认，已拒绝{reason}")
