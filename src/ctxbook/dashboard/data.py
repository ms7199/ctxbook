"""Read-only views of the memory database for the dashboard (no Streamlit here, so it is testable).

Only reading calls are used (list, get, events, keyword search, history): the dashboard never
changes a fact, never expires pending facts and never loads the embedding model.
"""

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass

from ctxbook.core.service import MemoryService
from ctxbook.models import HistoryResult, Memory, Status
from ctxbook.storage.sqlite_store import SqliteStore

STATUS_LABELS = {
    Status.ACTIVE: "active",
    Status.PENDING: "pending (needs resolution)",
    Status.SUPERSEDED: "replaced (in history)",
    Status.DELETED: "forgotten",
}


@dataclass(frozen=True)
class Overview:
    total: int
    by_status: dict[str, int]
    scopes: int
    apps: int


def overview(memories: Sequence[Memory]) -> Overview:
    by_status = Counter(m.status.value for m in memories)
    return Overview(
        total=len(memories),
        by_status={s.value: by_status.get(s.value, 0) for s in Status},
        scopes=len({m.scope for m in memories}),
        apps=len({m.source_app for m in memories}),
    )


def count_by(memories: Sequence[Memory], field: str) -> dict[str, int]:
    """Active facts counted by ``scope`` or ``source_app``, largest first."""
    counts = Counter(getattr(m, field) for m in memories if m.status is Status.ACTIVE)
    return dict(counts.most_common())


def activity_by_day(store: SqliteStore, memories: Sequence[Memory]) -> dict[str, int]:
    """Number of changes (saves, updates, resolutions, ...) per day, oldest first."""
    days: Counter[str] = Counter()
    for memory in memories:
        for event in store.events(memory.id):
            days[event.created_at.date().isoformat()] += 1
    return dict(sorted(days.items()))


def facts_table(
    store: SqliteStore,
    memories: Sequence[Memory],
    *,
    statuses: Sequence[str],
    scopes: Sequence[str],
    apps: Sequence[str],
    query: str = "",
) -> list[dict[str, object]]:
    """Rows for the fact table, filtered; a query keeps keyword matches in relevance order."""
    keep = [
        m
        for m in memories
        if m.status.value in statuses and m.scope in scopes and m.source_app in apps
    ]
    if query.strip():
        wanted = {m.id for m in keep}
        hits = store.keyword_search(
            query,
            k=max(len(wanted), 1),
            scopes=sorted({m.scope for m in keep}) or ["-"],
            statuses=[Status(s) for s in statuses] or [Status.ACTIVE],
        )
        by_id = {m.id: m for m in keep}
        keep = [by_id[i] for i, _ in hits if i in wanted]
    else:
        keep = sorted(keep, key=lambda m: m.updated_at, reverse=True)
    return [
        {
            "id": m.id,
            "fact": m.content,
            "scope": m.scope,
            "status": STATUS_LABELS[m.status],
            "saved by": m.source_app,
            "created": m.created_at.strftime("%Y-%m-%d %H:%M"),
            "updated": m.updated_at.strftime("%Y-%m-%d %H:%M"),
        }
        for m in keep
    ]


def history(store: SqliteStore, memory_id: int) -> HistoryResult:
    # history() only reads; no embedder is needed for it.
    return MemoryService(store, None).history(memory_id)
