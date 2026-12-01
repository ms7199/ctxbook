"""LongMemEval harness, driven by a scripted fake LLM (no network, no key)."""

import json
from pathlib import Path
from typing import Any

import longmemeval as lme
import pytest
from llm import MissingKeyError, load_api_key, parse_json

from tests.fakes import FakeEmbedder

QUESTION = {
    "question_id": "q1",
    "question_type": "knowledge-update",
    "question": "What is my personal best 5K time?",
    "answer": "25:50",
    "question_date": "2023/06/01 (Thu) 00:58",
    "haystack_session_ids": ["s2", "s1"],  # out of order on purpose
    "haystack_dates": ["2023/05/27 (Sat) 10:20", "2023/05/25 (Thu) 20:21"],
    "haystack_sessions": [
        [
            {"role": "user", "content": "New PB! 25:50 in the charity 5K."},
            {"role": "assistant", "content": "Congrats!"},
        ],
        [
            {"role": "user", "content": "My 5K personal best is 27:12."},
            {"role": "assistant", "content": "Nice."},
        ],
    ],
}
OLD = "The user's personal best 5K time is 27:12."
NEW = "The user's personal best 5K time is 25:50."


class FakeLLM:
    """Answers by prompt type; records what it was shown."""

    name = "fake-llm"

    def __init__(self, resolve: dict[str, Any] | None = None) -> None:
        self.resolve = resolve or {"decision": "update", "target_id": None}
        self.answer_inputs: list[str] = []

    def chat(self, messages: list[dict[str, Any]], **_: Any) -> dict[str, Any]:
        system, user = messages[0]["content"], messages[-1]["content"]
        if system == lme.EXTRACT_SYSTEM:
            facts = [NEW] if "25:50" in user else [OLD]
            assert "Congrats" not in user and "Nice." not in user  # user turns only
            return {"content": json.dumps({"facts": facts})}
        if system == lme.RESOLVE_SYSTEM:
            decision = dict(self.resolve)
            if decision.get("target_id") is None and decision["decision"] in {"update"}:
                decision["target_id"] = int(user.split("- id ")[1].split(" ")[0])
            return {"content": json.dumps(decision)}
        if system == lme.ANSWER_SYSTEM:
            self.answer_inputs.append(user)
            latest = "25:50" if "25:50" in user else "27:12"
            return {"content": f"Your best is {latest}."}
        if system == lme.JUDGE_SYSTEM:
            response = user.split("Response: ")[1]
            return {"content": json.dumps({"correct": "25:50" in response})}
        raise AssertionError(f"unexpected prompt: {system[:40]}")


def test_sessions_are_sorted_by_date_and_keep_user_turns_only() -> None:
    rows = lme.sessions_in_order(QUESTION)

    assert [r[0] for r in rows] == ["s1", "s2"]
    assert rows[0][2] == ["My 5K personal best is 27:12."]


def test_conflict_handling_removes_the_old_value_before_answering() -> None:
    llm = FakeLLM()

    result = lme.evaluate([QUESTION], llm, FakeEmbedder())

    with_conflicts = result["per_question"]["conflicts"][0]
    assert [m["fact"] for m in with_conflicts["retrieved"]] == [NEW]
    assert with_conflicts["correct"] is True
    assert with_conflicts["decisions"]["resolved:update"] == 1
    assert result["summary"]["conflicts"]["accuracy"] == 1.0

    without = result["per_question"]["no_conflicts"][0]
    assert {m["fact"] for m in without["retrieved"]} == {OLD, NEW}
    assert [e["session_id"] for e in result["extractions"]] == ["s1", "s2"]


@pytest.mark.parametrize(
    "reply",
    [
        {"decision": "merge"},  # unknown decision
        {"decision": "update", "target_id": 999},  # target not among candidates
        {"decision": "contradiction"},  # missing target
    ],
)
def test_bad_llm_decisions_fall_back_to_keeping_both(reply: dict[str, Any]) -> None:
    candidates = [{"id": 1, "fact": OLD, "date": "2023-05-25"}]

    class Stub:
        name = "stub"

        def chat(self, *_a: Any, **_k: Any) -> dict[str, Any]:
            return {"content": json.dumps(reply)}

    assert lme.resolve_with_llm(
        Stub(), NEW, lme.parse_date(QUESTION["question_date"]), candidates
    ) == ("new", None)


def test_dates_parse() -> None:
    assert lme.parse_date("2023/05/25 (Thu) 20:21").isoformat() == "2023-05-25T20:21:00+00:00"


def test_parse_json_tolerates_fences_and_garbage() -> None:
    assert parse_json({"content": '```json\n{"a": 1}\n```'}) == {"a": 1}
    assert parse_json({"content": "not json"}) == {}
    assert parse_json({"content": None}) == {}


def test_api_key_from_env_file_and_clear_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    env = tmp_path / ".env"

    with pytest.raises(MissingKeyError, match="Never paste keys"):
        load_api_key(env)

    env.write_text('OTHER=1\nGROQ_API_KEY="gsk_test"\n')
    assert load_api_key(env) == "gsk_test"
