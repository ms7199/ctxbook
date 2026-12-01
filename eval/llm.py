"""Minimal chat client for the evaluation (Groq, OpenAI-style HTTP API) with a disk cache.

Uses httpx, which ctxbook already depends on (via mcp), so the evaluation adds no dependency.
API facts were checked against console.groq.com/docs on 2026-12-01: POST
https://api.groq.com/openai/v1/chat/completions, `Authorization: Bearer $GROQ_API_KEY`,
OpenAI-style messages / tools / tool_calls / response_format json_object.

Every response is cached under eval/.cache/llm keyed by the full request, so re-running an
evaluation costs nothing and works offline once the cache is warm.
"""

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any, Protocol

import httpx

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
DEFAULT_MODEL = "llama-3.3-70b-versatile"
CACHE = Path(__file__).parent / ".cache" / "llm"


class ChatModel(Protocol):
    name: str

    def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        json_mode: bool = False,
    ) -> dict[str, Any]:
        """Return the assistant message (``content`` and optional ``tool_calls``)."""
        ...


class MissingKeyError(RuntimeError):
    pass


def load_api_key(env_file: Path | None = None) -> str:
    """GROQ_API_KEY from the environment, or from a gitignored .env file at the repo root."""
    key = os.environ.get("GROQ_API_KEY")
    env_file = env_file or Path(__file__).resolve().parents[1] / ".env"
    if not key and env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            name, _, value = line.partition("=")
            if name.strip() == "GROQ_API_KEY":
                key = value.strip().strip('"').strip("'")
    if not key:
        raise MissingKeyError(
            "GROQ_API_KEY is not set. Put `GROQ_API_KEY=...` in the repo's .env file "
            "(it is gitignored) or export it in your shell. Never paste keys into chats."
        )
    return key


class GroqChat:
    def __init__(
        self,
        model: str = DEFAULT_MODEL,
        *,
        api_key: str | None = None,
        cache_dir: Path = CACHE,
        max_retries: int = 8,
        timeout: float = 120.0,
    ) -> None:
        self.name = model
        self._key = api_key
        self._cache = cache_dir
        self._retries = max_retries
        self._timeout = timeout
        self.calls = 0  # real API calls (cache misses)

    def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        json_mode: bool = False,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"model": self.name, "messages": messages, "temperature": 0}
        if tools:
            body["tools"] = tools
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        key = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
        path = self._cache / f"{key}.json"
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
        message = self._post(body)
        self._cache.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(message), encoding="utf-8")
        return message

    def _post(self, body: dict[str, Any]) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {self._key or load_api_key()}"}
        delay = 2.0
        for _attempt in range(self._retries):
            response = httpx.post(GROQ_URL, json=body, headers=headers, timeout=self._timeout)
            if response.status_code in (429, 500, 502, 503):
                wait = float(response.headers.get("retry-after") or delay)
                time.sleep(min(wait, 60.0))
                delay = min(delay * 2, 60.0)
                continue
            if response.status_code >= 400:
                raise RuntimeError(f"Groq API error {response.status_code}: {response.text[:300]}")
            self.calls += 1
            return response.json()["choices"][0]["message"]
        raise RuntimeError(f"Groq API still rate-limited after {self._retries} attempts")


def parse_json(message: dict[str, Any]) -> dict[str, Any]:
    """Parse a JSON-mode reply; tolerate a fenced block."""
    text = (message.get("content") or "").strip()
    if text.startswith("```"):
        text = text.strip("`").removeprefix("json").strip()
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}
