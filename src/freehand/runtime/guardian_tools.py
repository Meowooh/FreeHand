"""Forward a review's tool calls to a single, isolated Codex execution host."""
from __future__ import annotations

from pathlib import Path
import time

if __package__:
    from . import codex_native, codex_sandbox
else:
    import codex_native, codex_sandbox


class Investigation:
    def __init__(self, project, deadline, connected, sensitive):
        self.project = Path(project)
        self.deadline = deadline
        self.connected = connected
        self.sensitive = sensitive
        self.channel = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        if self.channel is not None:
            self.channel.retire()

    def execute(self, call):
        if time.monotonic() >= self.deadline or not self.connected():
            raise TimeoutError()
        if self.channel is None:
            # Most approvals need no tools. Never give the tool process a login, broker or grant.
            environment = codex_sandbox.investigation(self.project)
            self.channel = codex_native.Channel("investigate")
            self.channel.send(environment)
        output = self.channel.request({"name": call["name"], "arguments": call["arguments"]},
                                      deadline=self.deadline, connected=self.connected)
        if isinstance(output, str) and self.sensitive(output):
            output = "[sensitive output omitted]"
        return {"type": "function_call_output", "call_id": call["call_id"], "output": output}
