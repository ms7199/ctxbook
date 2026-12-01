"""LongMemEval knowledge-update evaluation.

LongMemEval (Wu et al., ICLR 2025; MIT licence; data: Hugging Face
xiaowu0162/longmemeval-cleaned) gives chat sessions, but ctxbook stores facts, so each run:

1. Extracts short durable facts from every session with an LLM. Only *user* turns are sent:
   in the oracle file all 144 evidence turns (has_answer) of the knowledge-update questions are
   user turns, and this cuts the input about 10x (checked 2026-12-01).
2. Saves the facts into a fresh ctxbook in session-date order, in two configurations:
   - "hybrid, no conflict handling": every fact stored active;
   - "hybrid + conflict handling": save_memory, and when it returns needs_resolution a real
     LLM picks new / duplicate / update / contradiction (no oracle here).
3. At the question date, search_memory (top 5) -> an LLM answers from those memories only ->
   an LLM judge compares with the gold answer (judging rule adapted from LongMemEval's
   knowledge-update judge: an answer that also mentions old values counts as correct if the
   updated value is the one given as the answer).

Run: uv run python eval/longmemeval.py [--limit N] [--model MODEL]
Needs GROQ_API_KEY (see eval/llm.py). Every LLM reply is cached, so re-runs are free.
Extracted facts are also written to eval/datasets/longmemeval_ku_extractions.jsonl.
"""

import argparse
import json
import platform
import sys
import tempfile
import urllib.request
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent))

from llm import DEFAULT_MODEL, ChatModel, GroqChat, MissingKeyError, load_api_key, parse_json

from ctxbook import __version__
from ctxbook.core.service import MemoryService
from ctxbook.embeddings.base import Embedder
from ctxbook.models import Decision, Status
from ctxbook.storage.sqlite_store import SqliteStore

HERE = Path(__file__).parent
RAW = HERE / "datasets" / "raw" / "longmemeval_oracle.json"
RAW_URL = (
    "https://huggingface.co/datasets/xiaowu0162/longmemeval-cleaned/resolve/main/"
    "longmemeval_oracle.json"
)
EXTRACTIONS = HERE / "datasets" / "longmemeval_ku_extractions.jsonl"
RESULTS = HERE / "results"
SCOPE = "user"
K = 5

EXTRACT_SYSTEM = (
    "You maintain a memory of durable facts about the user. From the user's messages in one "
    "chat session, list every fact about the user that could matter in a later conversation: "
    "personal details, possessions, plans, preferences, routines, achievements, numbers and "
    "dates. Write each as one short, self-contained sentence in the third person ('The user "
    "...'), keeping exact values (times, counts, names). Skip questions and requests that "
    'reveal nothing about the user. Reply with JSON: {"facts": ["...", ...]} (at most 30).'
)
RESOLVE_SYSTEM = (
    "You manage a memory of facts about the user. A new fact may overlap with existing ones. "
    "Decide: 'new' (a different fact, keep both), 'duplicate' (same information as a "
    "candidate), 'update' (replaces a candidate with a newer value) or 'contradiction' (a "
    'candidate is no longer true). Reply with JSON: {"decision": "...", "target_id": <id or '
    "null>}; target_id is required for update and contradiction."
)
ANSWER_SYSTEM = (
    "Answer the user's question using only the memories provided (each has the date it was "
    "last confirmed). If memories disagree, trust the most recent. If the memories do not "
    "contain the answer, say you don't know. Answer in one short sentence."
)
JUDGE_SYSTEM = (
    "You grade answers. Given a question, the correct answer and a response, decide whether "
    "the response gives the correct answer. If the response also mentions earlier information "
    "but gives the updated (correct) answer as its answer, it is correct. Reply with JSON: "
    '{"correct": true or false}.'
)


def load_questions(path: Path = RAW) -> list[dict[str, Any]]:
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        print(f"downloading LongMemEval oracle file (15 MB, MIT) to {path} ...", file=sys.stderr)
        urllib.request.urlretrieve(RAW_URL, path)
    data = json.loads(path.read_text(encoding="utf-8"))
    return [q for q in data if q["question_type"] == "knowledge-update"]


def parse_date(text: str) -> datetime:
    """'2023/05/25 (Thu) 20:21' -> aware datetime (UTC; the dataset has no zone)."""
    day, _, clock = text.partition(") ")
    return datetime.strptime(f"{day.split(' (')[0]} {clock}", "%Y/%m/%d %H:%M").replace(tzinfo=UTC)


def sessions_in_order(question: dict[str, Any]) -> list[tuple[str, datetime, list[str]]]:
    rows = []
    for session_id, date, turns in zip(
        question["haystack_session_ids"],
        question["haystack_dates"],
        question["haystack_sessions"],
        strict=True,
    ):
        user_turns = [t["content"] for t in turns if t["role"] == "user"]
        rows.append((session_id, parse_date(date), user_turns))
    return sorted(rows, key=lambda r: r[1])


def extract_facts(model: ChatModel, date: datetime, user_turns: list[str]) -> list[str]:
    listing = "\n".join(f"- {t}" for t in user_turns)
    reply = model.chat(
        [
            {"role": "system", "content": EXTRACT_SYSTEM},
            {
                "role": "user",
                "content": f"Session date: {date:%Y-%m-%d}\nUser messages:\n{listing}",
            },
        ],
        json_mode=True,
    )
    facts = parse_json(reply).get("facts", [])
    return [f.strip() for f in facts if isinstance(f, str) and f.strip()][:30]


def resolve_with_llm(
    model: ChatModel, fact: str, date: datetime, candidates: list[dict[str, Any]]
) -> tuple[str, int | None]:
    listing = "\n".join(f"- id {c['id']} ({c['date']}): {c['fact']}" for c in candidates)
    reply = parse_json(
        model.chat(
            [
                {"role": "system", "content": RESOLVE_SYSTEM},
                {
                    "role": "user",
                    "content": f"New fact ({date:%Y-%m-%d}): {fact}\nCandidates:\n{listing}",
                },
            ],
            json_mode=True,
        )
    )
    decision = str(reply.get("decision", "new")).lower()
    target = reply.get("target_id")
    ids = {c["id"] for c in candidates}
    if decision not in {d.value for d in Decision}:
        return "new", None
    if decision in {"update", "contradiction"} and target not in ids:
        return "new", None  # invalid target: keep both rather than guess
    return decision, target if isinstance(target, int) else None


def answer_and_judge(
    model: ChatModel, question: dict[str, Any], memories: list[dict[str, Any]]
) -> tuple[str, bool]:
    listing = "\n".join(f"- ({m['date']}) {m['fact']}" for m in memories) or "(none)"
    answer = (
        model.chat(
            [
                {"role": "system", "content": ANSWER_SYSTEM},
                {
                    "role": "user",
                    "content": f"Today is {question['question_date']}.\nMemories:\n{listing}\n\n"
                    f"Question: {question['question']}",
                },
            ]
        ).get("content")
        or ""
    ).strip()
    verdict = parse_json(
        model.chat(
            [
                {"role": "system", "content": JUDGE_SYSTEM},
                {
                    "role": "user",
                    "content": f"Question: {question['question']}\n"
                    f"Correct answer: {question['answer']}\nResponse: {answer}",
                },
            ],
            json_mode=True,
        )
    )
    return answer, bool(verdict.get("correct"))


def run_question(
    question: dict[str, Any],
    facts_by_session: dict[str, list[str]],
    model: ChatModel,
    embedder: Embedder,
    *,
    conflicts: bool,
) -> dict[str, Any]:
    decisions: Counter[str] = Counter()
    stored = 0
    with tempfile.TemporaryDirectory() as tmp:
        store = SqliteStore(
            Path(tmp) / "m.db", embed_model=embedder.model_name, embed_dim=embedder.dim
        )
        now = {"t": datetime(2000, 1, 1, tzinfo=UTC)}
        service = MemoryService(store, embedder, clock=lambda: now["t"])
        for session_id, date, _turns in sessions_in_order(question):
            now["t"] = date
            for fact in facts_by_session[session_id]:
                stored += 1
                if not conflicts:
                    vector = embedder.embed_documents([fact])[0]
                    store.add(
                        content=fact,
                        scope=SCOPE,
                        source_app="eval",
                        status=Status.ACTIVE,
                        now=date,
                        vector=vector,
                    )
                    continue
                result = service.save(fact, SCOPE, "eval")
                decisions[result.status] += 1
                if result.status != "needs_resolution":
                    continue
                candidates = [
                    {"id": c.id, "fact": c.fact, "date": c.date} for c in result.candidates
                ]
                decision, target = resolve_with_llm(model, fact, date, candidates)
                decisions[f"resolved:{decision}"] += 1
                service.resolve(result.memory_id, decision, target, "eval")
        now["t"] = parse_date(question["question_date"])
        found = service.search(question["question"], SCOPE, limit=K).results
        store.close()
    memories = [{"fact": f.fact, "date": f.date} for f in found]
    answer, correct = answer_and_judge(model, question, memories)
    return {
        "question_id": question["question_id"],
        "correct": correct,
        "answer": answer,
        "gold": str(question["answer"]),
        "facts_stored": stored,
        "retrieved": memories,
        "decisions": dict(decisions),
    }


def evaluate(
    questions: list[dict[str, Any]], model: ChatModel, embedder: Embedder
) -> dict[str, Any]:
    extractions: list[dict[str, Any]] = []
    per_config: dict[str, list[dict[str, Any]]] = {"no_conflicts": [], "conflicts": []}
    for number, question in enumerate(questions, 1):
        facts_by_session = {}
        for session_id, date, turns in sessions_in_order(question):
            facts = extract_facts(model, date, turns)
            facts_by_session[session_id] = facts
            extractions.append(
                {
                    "question_id": question["question_id"],
                    "session_id": session_id,
                    "date": f"{date:%Y-%m-%d}",
                    "model": model.name,
                    "facts": facts,
                }
            )
        for name, conflicts in (("no_conflicts", False), ("conflicts", True)):
            per_config[name].append(
                run_question(question, facts_by_session, model, embedder, conflicts=conflicts)
            )
        print(f"[{number}/{len(questions)}] {question['question_id']}", file=sys.stderr)
    summary = {
        name: {
            "accuracy": sum(r["correct"] for r in rows) / len(rows) if rows else 0.0,
            "questions": len(rows),
            "decisions": dict(sum((Counter(r["decisions"]) for r in rows), Counter())),
        }
        for name, rows in per_config.items()
    }
    return {"summary": summary, "per_question": per_config, "extractions": extractions}


def _markdown(meta: dict[str, Any], summary: dict[str, Any]) -> str:
    rows = [
        "# ctxbook on LongMemEval (knowledge-update questions)",
        "",
        f"- {meta['questions']} questions from `longmemeval_oracle.json` (MIT, Wu et al. 2025)",
        f"- LLM for extraction, conflict decisions, answers and judging: `{meta['model']}` "
        f"(Groq); embeddings: {meta['embedding_model']}; ctxbook {meta['ctxbook']}",
        f"- Machine: {meta['machine']}; run {meta['date']}",
        "- Extraction uses user turns only (all evidence turns in this subset are user turns).",
        "- Answers come only from ctxbook's top-5 search results, judged by the same LLM.",
        "",
        "| Configuration | Accuracy |",
        "|---|---|",
        f"| Hybrid search, no conflict handling | "
        f"{summary['no_conflicts']['accuracy'] * 100:.1f}% |",
        f"| **Hybrid + conflict handling (LLM resolves)** | "
        f"**{summary['conflicts']['accuracy'] * 100:.1f}%** |",
        "",
        f"Save outcomes with conflict handling: `{summary['conflicts']['decisions']}`",
    ]
    return "\n".join(rows) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=None, help="first N questions only")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    args = parser.parse_args()
    try:
        load_api_key()  # fail fast with a clear message, before any work
    except MissingKeyError as exc:
        sys.exit(str(exc))

    from ctxbook.embeddings.fastembed_embedder import FastembedEmbedder

    questions = load_questions()[: args.limit]
    model = GroqChat(args.model)
    embedder = FastembedEmbedder(HERE / ".cache" / "models")
    embedder.load()
    result = evaluate(questions, model, embedder)
    meta = {
        "date": datetime.now(UTC).isoformat(timespec="seconds"),
        "ctxbook": __version__,
        "model": args.model,
        "embedding_model": embedder.model_name,
        "machine": f"{platform.system()} {platform.machine()}, Python {platform.python_version()}",
        "questions": len(questions),
        "api_calls_this_run": model.calls,
    }
    RESULTS.mkdir(exist_ok=True)
    EXTRACTIONS.write_text(
        "\n".join(json.dumps(e) for e in result["extractions"]) + "\n", encoding="utf-8"
    )
    payload = {"meta": meta, "summary": result["summary"], "per_question": result["per_question"]}
    (RESULTS / "longmemeval.json").write_text(json.dumps(payload, indent=2) + "\n")
    report = _markdown(meta, result["summary"])
    (RESULTS / "longmemeval.md").write_text(report)
    print(report)


if __name__ == "__main__":
    main()
