import hashlib
from datetime import timedelta
from pathlib import Path

import pytest

from ctxbook.core.service import MemoryService
from ctxbook.dashboard import data
from ctxbook.storage.sqlite_store import SqliteStore
from tests.conftest import T0

STATUSES = ["active", "pending", "superseded", "deleted"]


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "memory.db"
    store = SqliteStore(path, embed_model=None, embed_dim=None)
    start = T0 - timedelta(days=30)  # old enough that pending facts would expire if touched
    clock = {"t": start}
    service = MemoryService(store, None, clock=lambda: clock["t"])
    old = service.save("The orders service uses Postgres", "shop", "claude-code").memory_id
    clock["t"] = start + timedelta(days=1)
    service.update(old, "The orders service uses MongoDB", "cursor")
    service.save("User prefers short answers", "global", "claude-desktop")
    gone = service.save("Temporary note", "shop", "cursor").memory_id
    service.forget(gone, "cursor")
    clock["t"] = start + timedelta(days=2)
    service.save("The billing service uses Postgres", "shop", "cursor")  # unrelated: active
    service.save("The orders service uses MongoDB Atlas", "shop", "claude-code")  # flagged: pending
    store.close()
    return path


def _open(db: Path) -> SqliteStore:
    return SqliteStore(db, embed_model=None, embed_dim=None)


def test_overview_counts(db: Path) -> None:
    store = _open(db)
    summary = data.overview(store.list_memories())

    assert summary.total == 6
    assert summary.by_status["superseded"] == 1
    assert summary.by_status["deleted"] == 1
    assert summary.by_status["pending"] == 1
    assert summary.scopes == 2
    assert summary.apps == 3
    store.close()


def test_counts_by_app_and_scope_use_active_facts(db: Path) -> None:
    store = _open(db)
    memories = store.list_memories()

    assert sum(data.count_by(memories, "source_app").values()) == 3
    assert data.count_by(memories, "scope") == {"shop": 2, "global": 1}
    store.close()


def test_activity_per_day(db: Path) -> None:
    store = _open(db)

    days = data.activity_by_day(store, store.list_memories())

    assert list(days) == sorted(days)
    assert sum(days.values()) > 6  # creations plus supersede / delete events
    store.close()


def test_facts_table_filters_sorts_and_searches(db: Path) -> None:
    store = _open(db)
    memories = store.list_memories()
    everything = {"scopes": ["shop", "global"], "apps": ["claude-code", "cursor", "claude-desktop"]}

    active = data.facts_table(store, memories, statuses=["active"], **everything)
    only_cursor = data.facts_table(
        store, memories, statuses=STATUSES, scopes=["shop", "global"], apps=["cursor"]
    )
    searched = data.facts_table(store, memories, statuses=STATUSES, query="mongodb", **everything)

    assert {r["status"] for r in active} == {"active"}
    assert active == sorted(active, key=lambda r: r["updated"], reverse=True)
    assert {r["saved by"] for r in only_cursor} == {"cursor"}
    assert searched and all("MongoDB" in str(r["fact"]) for r in searched)
    assert data.facts_table(store, memories, statuses=[], **everything) == []
    store.close()


def test_history_shows_both_versions(db: Path) -> None:
    store = _open(db)

    result = data.history(store, 1)

    assert [v.fact for v in result.versions] == [
        "The orders service uses Postgres",
        "The orders service uses MongoDB",
    ]
    store.close()


def test_dashboard_reads_never_change_the_database(db: Path) -> None:
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    store = _open(db)
    memories = store.list_memories()
    data.overview(memories)
    data.activity_by_day(store, memories)
    data.facts_table(
        store, memories, statuses=STATUSES, scopes=["shop"], apps=["cursor"], query="orders"
    )
    data.history(store, 1)
    store.close()

    # The pending fact is 28 days old: the service would auto-accept it (D5);
    # merely looking at it in the dashboard must not.
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before
