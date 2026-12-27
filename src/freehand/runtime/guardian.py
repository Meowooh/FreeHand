"""Adapt Freehand's Responses transport to the pinned Codex Guardian libraries."""
from __future__ import annotations

import time

if __package__:
    from . import codex_native, providers
else:
    import codex_native, providers

PLAN_MODEL = "codex-auto-review"
KEY_MODEL = "gpt-5.6-luna"


def payload(facts, *, plan, auto_review=None):
    catalog = codex_native.catalog()
    prompt = codex_native.invoke("review", {**facts, **(auto_review or {})})
    return {
        "model": PLAN_MODEL if plan else KEY_MODEL, "store": False, "stream": plan,
        "reasoning": {"effort": "low"}, "include": ["reasoning.encrypted_content"],
        **prompt, "tools": catalog["tools"], "tool_choice": "auto",
        "text": {"format": {"type": "json_schema", "name": "codex_output_schema", "strict": False,
                            "schema": catalog["schema"]}},
    }


def assessment(response):
    if not isinstance(response, dict) or response.get("status") != "completed":
        raise ValueError("incomplete review")
    messages = [item for item in response["output"] if item.get("type") != "reasoning"]
    if not messages or any(item.get("type") != "message" or item.get("role") != "assistant"
                           or item.get("status") != "completed" for item in messages):
        raise ValueError("invalid message")
    if any(item.get("phase") != "commentary" for item in messages[:-1]) or messages[-1].get("phase") == "commentary":
        raise ValueError("missing final answer")
    part, = messages[-1]["content"]
    if part.get("type") != "output_text" or not isinstance(part.get("text"), str):
        raise ValueError("invalid content")
    return codex_native.invoke("assessment", part["text"])


def decide(response):
    try:
        result = assessment(response)
    except (KeyError, AttributeError, TypeError, ValueError, RecursionError):
        return False, "invalid response"
    if result["outcome"] == "allow":
        return True, "approved"
    why = " ".join((result.get("rationale") or "").split())[:180]
    return False, ("denied: " + why if why else "denied")


def review(body, send, investigation, investigating=None):
    # store=false requires replaying encrypted reasoning and tool results within
    # this review only. Never insert them into the parent agent's conversation.
    seen = set()
    while investigation.connected():
        if time.monotonic() >= investigation.deadline:
            raise TimeoutError()
        response, error = send(body)
        if error:
            return False, error
        if not investigation.connected():
            break
        if time.monotonic() >= investigation.deadline:
            raise TimeoutError()
        if not isinstance(response, dict) or response.get("status") != "completed":
            raise ValueError("incomplete review")
        items, calls, _ = providers.Responses().digest(response)
        if not calls:
            return decide(response)
        if any(item.get("type") not in ("reasoning", "message", "function_call") for item in items):
            raise ValueError("unexpected reviewer item")
        if investigating and not seen:
            investigating()
        body["input"].extend(items)
        for call in calls:
            call_id = call["call_id"]
            if not isinstance(call_id, str) or not call_id or call_id in seen:
                raise ValueError("invalid call id")
            seen.add(call_id)
            body["input"].append(investigation.execute(call))
    return False, "request superseded"
