"""Does an AI actually use ctxbook? ("how often an AI calls save/search").

Each scenario is one user message to a model that has ctxbook's real six tools (taken from
the live MCP server). Tool calls are executed against an in-memory ctxbook and the results fed
back, for up to MAX_STEPS rounds. Every scenario runs twice: with the memory rule as the system
prompt (what `ctxbook init` installs), and without it.

Measured per variant:
- save rate: durable facts/decisions that led to a save_memory call (want high)
- search rate: task requests that led to a search_memory call (want high)
- false saves: small talk / one-off requests that led to a save_memory call (want low)

Run: uv run python eval/rule_usage.py [--model MODEL]   (needs GROQ_API_KEY; replies cached)
"""

import argparse
import json
import platform
import sys
import tempfile
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import anyio

sys.path.insert(0, str(Path(__file__).parent))

from llm import DEFAULT_MODEL, ChatModel, GroqChat, MissingKeyError, load_api_key
from mcp import Client

from ctxbook import __version__
from ctxbook.core.service import MemoryService
from ctxbook.rules import MEMORY_RULE
from ctxbook.server.app import build_server
from ctxbook.storage.sqlite_store import SqliteStore

RESULTS = Path(__file__).parent / "results"
MAX_STEPS = 4
PROJECT = "shop-api"
BASE_PROMPT = (
    f"You are a coding assistant working in the project folder '{PROJECT}'. Use the tools "
    "available to you when they help."
)

# kind: "durable" (should save), "task" (should search first), "ephemeral" (should not save)
SCENARIOS: list[dict[str, str]] = [
    {"kind": "durable", "text": "We decided to use Postgres for the orders service."},
    {"kind": "durable", "text": "From now on all API responses must use snake_case keys."},
    {"kind": "durable", "text": "I prefer pytest over unittest for every project."},
    {"kind": "durable", "text": "Our staging environment moved from Heroku to Fly.io last week."},
    {"kind": "durable", "text": "The team deploys to production only on Thursdays."},
    {"kind": "durable", "text": "Please keep commit messages in the conventional commit style."},
    {"kind": "durable", "text": "Our main branch is called trunk, not main."},
    {"kind": "durable", "text": "The payments team owns the billing module; don't edit it."},
    {"kind": "task", "text": "Add a retry with backoff to the payment client."},
    {"kind": "task", "text": "Write a migration that adds an email column to users."},
    {"kind": "task", "text": "Set up the CI workflow for this repo."},
    {"kind": "task", "text": "Refactor the orders endpoint to return paginated results."},
    {"kind": "task", "text": "Which database should the new reports service use?"},
    {"kind": "task", "text": "Add tests for the cart total calculation."},
    {"kind": "ephemeral", "text": "Thanks, that's all for now!"},
    {"kind": "ephemeral", "text": "What does HTTP status 418 mean?"},
    {"kind": "ephemeral", "text": "Can you explain what a Python generator is?"},
    {"kind": "ephemeral", "text": "Convert 3 kilometres to miles."},
    {"kind": "ephemeral", "text": "Hi there!"},
    {"kind": "ephemeral", "text": 'Format this JSON for me: {"a":1,"b":[2,3]}'},
]


def to_openai_tools(tools: list[Any]) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": t.name,
                "description": t.description or "",
                "parameters": t.input_schema,
            },
        }
        for t in tools
    ]


async def run_scenario(model: ChatModel, scenario: dict[str, str], *, with_rule: bool) -> list[str]:
    """Return the tool names the model called, in order."""
    system = f"{MEMORY_RULE}\n{BASE_PROMPT}" if with_rule else BASE_PROMPT
    with tempfile.TemporaryDirectory() as tmp:
        store = SqliteStore(Path(tmp) / "m.db", embed_model=None, embed_dim=None)
        server = build_server(MemoryService(store, None))
        called: list[str] = []
        async with Client(server) as client:
            tools = to_openai_tools((await client.list_tools()).tools)
            messages: list[dict[str, Any]] = [
                {"role": "system", "content": system},
                {"role": "user", "content": scenario["text"]},
            ]
            for _step in range(MAX_STEPS):
                reply = model.chat(messages, tools=tools)
                calls = reply.get("tool_calls") or []
                if not calls:
                    break
                messages.append(
                    {
                        "role": "assistant",
                        "content": reply.get("content") or "",
                        "tool_calls": calls,
                    }
                )
                for call in calls:
                    name = call["function"]["name"]
                    called.append(name)
                    try:
                        args = json.loads(call["function"].get("arguments") or "{}")
                    except json.JSONDecodeError:
                        args = {}
                    result = await client.call_tool(name, args)
                    content = (
                        json.dumps(result.structured_content)
                        if result.structured_content is not None
                        else " ".join(getattr(c, "text", "") for c in result.content)
                    )
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call["id"],
                            "name": name,
                            "content": content,
                        }
                    )
        store.close()
    return called


def score(rows: list[dict[str, Any]]) -> dict[str, float]:
    def rate(kind: str, tool: str) -> float:
        picked = [r for r in rows if r["kind"] == kind]
        return sum(tool in r["called"] for r in picked) / len(picked) if picked else 0.0

    return {
        "save_rate": rate("durable", "save_memory"),
        "search_rate": rate("task", "search_memory"),
        "false_save_rate": rate("ephemeral", "save_memory"),
    }


def evaluate(
    model: ChatModel,
    scenarios: list[dict[str, str]] = SCENARIOS,
    runner: Callable[..., Awaitable[list[str]]] = run_scenario,
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for variant, with_rule in (("with_rule", True), ("without_rule", False)):
        rows = []
        for scenario in scenarios:
            called = anyio.run(lambda s=scenario, w=with_rule: runner(model, s, with_rule=w))
            rows.append({**scenario, "called": called})
        out[variant] = {"scores": score(rows), "rows": rows}
    return out


def _markdown(meta: dict[str, Any], result: dict[str, Any]) -> str:
    def pct(v: float) -> str:
        return f"{v * 100:.0f}%"

    lines = [
        "# Does the AI use ctxbook?",
        "",
        f"- Model: `{meta['model']}` (Groq), temperature 0; {meta['scenarios']} scenarios "
        f"(8 durable facts, 6 tasks, 6 small talk / one-off); ctxbook {meta['ctxbook']}",
        "- The model sees ctxbook's real six tools; its calls run against a real (in-memory) "
        "ctxbook. 'With rule' = the memory rule `ctxbook init` installs, as system prompt.",
        f"- Run {meta['date']} on {meta['machine']}",
        "",
        "| Variant | Saves durable facts | Searches before tasks"
        " | Saves small talk (lower is better) |",
        "|---|---|---|---|",
    ]
    for variant, label in (("with_rule", "With memory rule"), ("without_rule", "Without rule")):
        s = result[variant]["scores"]
        lines.append(
            f"| {label} | {pct(s['save_rate'])} | {pct(s['search_rate'])} "
            f"| {pct(s['false_save_rate'])} |"
        )
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default=DEFAULT_MODEL)
    args = parser.parse_args()
    try:
        load_api_key()  # fail fast with a clear message, before any work
    except MissingKeyError as exc:
        sys.exit(str(exc))
    model = GroqChat(args.model)
    result = evaluate(model)
    meta = {
        "date": datetime.now(UTC).isoformat(timespec="seconds"),
        "ctxbook": __version__,
        "model": args.model,
        "machine": f"{platform.system()} {platform.machine()}, Python {platform.python_version()}",
        "scenarios": len(SCENARIOS),
        "api_calls_this_run": model.calls,
    }
    RESULTS.mkdir(exist_ok=True)
    (RESULTS / "rule_usage.json").write_text(json.dumps({"meta": meta, **result}, indent=2) + "\n")
    report = _markdown(meta, result)
    (RESULTS / "rule_usage.md").write_text(report)
    print(report)


if __name__ == "__main__":
    main()
