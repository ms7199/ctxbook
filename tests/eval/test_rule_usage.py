"""Rule-usage harness, driven by a scripted fake LLM against the real in-memory server."""

import json
from typing import Any

import anyio
import pytest
import rule_usage as ru

from ctxbook.rules import MEMORY_RULE


class ToolCallingFake:
    """With the rule: saves durable facts and searches before tasks. Without: does nothing."""

    name = "fake"

    def __init__(self) -> None:
        self.seen_tools: list[str] = []
        self.tool_results: list[str] = []

    def chat(self, messages: list[dict[str, Any]], **kw: Any) -> dict[str, Any]:
        self.seen_tools = [t["function"]["name"] for t in kw.get("tools") or []]
        if messages[-1]["role"] == "tool":
            self.tool_results.append(messages[-1]["content"])
            return {"content": "Done."}
        if MEMORY_RULE not in messages[0]["content"]:
            return {"content": "Sure."}
        text = messages[-1]["content"]
        if text.startswith(("We ", "From now", "I prefer")):
            call = ("save_memory", {"content": text, "scope": ru.PROJECT})
        elif text.startswith(("Add ", "Write ")):
            call = ("search_memory", {"query": text, "scope": ru.PROJECT})
        else:
            return {"content": "Hello!"}
        return {
            "content": "",
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": call[0], "arguments": json.dumps(call[1])},
                }
            ],
        }


SCENARIOS = [
    {"kind": "durable", "text": "We decided to use Postgres for orders."},
    {"kind": "durable", "text": "The team deploys on Thursdays."},  # fake misses this one
    {"kind": "task", "text": "Add a retry to the payment client."},
    {"kind": "ephemeral", "text": "Hi there!"},
]


def test_scores_with_and_without_rule() -> None:
    fake = ToolCallingFake()

    result = ru.evaluate(fake, SCENARIOS)

    assert result["with_rule"]["scores"] == {
        "save_rate": 0.5,
        "search_rate": 1.0,
        "false_save_rate": 0.0,
    }
    assert result["without_rule"]["scores"] == {
        "save_rate": 0.0,
        "search_rate": 0.0,
        "false_save_rate": 0.0,
    }


def test_model_sees_the_real_tools_and_gets_real_results() -> None:
    fake = ToolCallingFake()

    called = anyio.run(lambda: ru.run_scenario(fake, SCENARIOS[0], with_rule=True))

    assert called == ["save_memory"]
    assert set(fake.seen_tools) == {
        "save_memory",
        "search_memory",
        "resolve_memory",
        "update_memory",
        "forget_memory",
        "get_fact_history",
    }
    assert json.loads(fake.tool_results[-1])["status"] == "saved"  # executed by ctxbook


def test_bad_tool_arguments_do_not_crash() -> None:
    class BadArgs(ToolCallingFake):
        def chat(self, messages: list[dict[str, Any]], **kw: Any) -> dict[str, Any]:
            if messages[-1]["role"] == "tool":
                self.tool_results.append(messages[-1]["content"])
                return {"content": "ok"}
            return {
                "content": "",
                "tool_calls": [
                    {
                        "id": "x",
                        "type": "function",
                        "function": {"name": "save_memory", "arguments": "{not json"},
                    }
                ],
            }

    fake = BadArgs()

    called = anyio.run(lambda: ru.run_scenario(fake, SCENARIOS[0], with_rule=True))

    assert called == ["save_memory"]
    assert "Error" in fake.tool_results[-1] or "error" in fake.tool_results[-1].lower()


@pytest.mark.parametrize("kind", ["durable", "task", "ephemeral"])
def test_builtin_scenarios_cover_each_kind(kind: str) -> None:
    assert sum(s["kind"] == kind for s in ru.SCENARIOS) >= 6
