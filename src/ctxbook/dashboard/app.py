"""ctxbook dashboard (Streamlit). Start it with `ctxbook dashboard`; it is read-only."""

import streamlit as st

from ctxbook import __version__
from ctxbook.cli.doctor import run_checks
from ctxbook.dashboard import data
from ctxbook.errors import CtxbookError
from ctxbook.models import Status
from ctxbook.paths import resolve_paths
from ctxbook.storage.sqlite_store import SqliteStore

st.set_page_config(page_title="ctxbook", page_icon="📓", layout="wide")
st.title("📓 ctxbook")
st.caption(f"Your shared AI memory · read-only view · ctxbook {__version__}")

paths = resolve_paths()
if not paths.db_path.exists():
    st.info(
        f"No memories yet ({paths.db_path} does not exist). Run `ctxbook init`, then tell one "
        "of your AI apps a fact."
    )
    st.stop()

try:
    store = SqliteStore(paths.db_path, embed_model=None, embed_dim=None)
except CtxbookError as exc:
    st.error(str(exc))
    st.stop()

memories = store.list_memories()
summary = data.overview(memories)

cols = st.columns(6)
cols[0].metric("Facts stored", summary.total)
cols[1].metric("Active", summary.by_status["active"])
cols[2].metric("Pending", summary.by_status["pending"])
cols[3].metric("Replaced", summary.by_status["superseded"])
cols[4].metric("Forgotten", summary.by_status["deleted"])
cols[5].metric("AI apps", summary.apps)

facts_tab, history_tab, charts_tab, pending_tab, health_tab = st.tabs(
    ["Facts", "History", "Charts", "Needs resolution", "Health"]
)

with facts_tab:
    scopes = sorted({m.scope for m in memories})
    apps = sorted({m.source_app for m in memories})
    left, middle, right = st.columns(3)
    statuses = left.multiselect(
        "Status", [s.value for s in Status], default=[Status.ACTIVE.value, Status.PENDING.value]
    )
    chosen_scopes = middle.multiselect("Project (scope)", scopes, default=scopes)
    chosen_apps = right.multiselect("Saved by", apps, default=apps)
    query = st.text_input("Search (keywords)", placeholder="e.g. database, deploy, pytest")
    rows = data.facts_table(
        store,
        memories,
        statuses=statuses,
        scopes=chosen_scopes,
        apps=chosen_apps,
        query=query,
    )
    st.caption(f"{len(rows)} facts")
    st.dataframe(rows, use_container_width=True, hide_index=True)

with history_tab:
    if memories:
        memory_id = st.number_input(
            "Fact id (from the Facts table)", min_value=1, value=memories[-1].id, step=1
        )
        try:
            result = data.history(store, int(memory_id))
        except CtxbookError as exc:
            st.warning(str(exc))
        else:
            st.subheader("Versions (oldest first)")
            st.dataframe(
                [
                    {
                        "id": v.id,
                        "fact": v.fact,
                        "status": v.status.value,
                        "saved by": v.saved_by,
                        "date": v.date,
                        "current": v.id == result.current_id,
                    }
                    for v in result.versions
                ],
                use_container_width=True,
                hide_index=True,
            )
            st.subheader("Changes")
            st.dataframe(
                [
                    {
                        "when": e.at.strftime("%Y-%m-%d %H:%M"),
                        "fact id": e.memory_id,
                        "action": e.action.value,
                        "by": e.by,
                        "from": e.old,
                        "to": e.new,
                    }
                    for e in result.events
                ],
                use_container_width=True,
                hide_index=True,
            )

with charts_tab:
    left, right = st.columns(2)
    left.subheader("Active facts per AI app")
    left.bar_chart(data.count_by(memories, "source_app"), horizontal=True)
    right.subheader("Active facts per project")
    right.bar_chart(data.count_by(memories, "scope"), horizontal=True)
    st.subheader("Changes per day")
    st.line_chart(data.activity_by_day(store, memories))

with pending_tab:
    pending = [m for m in memories if m.status is Status.PENDING]
    if not pending:
        st.success("Nothing waiting: every flagged conflict has been resolved.")
    else:
        st.write(
            "These facts may conflict with existing ones and are hidden from search until your "
            "AI resolves them (or 7 days pass, then they are accepted automatically)."
        )
        st.dataframe(
            [
                {
                    "id": m.id,
                    "fact": m.content,
                    "scope": m.scope,
                    "saved by": m.source_app,
                    "since": m.updated_at.strftime("%Y-%m-%d %H:%M"),
                }
                for m in pending
            ],
            use_container_width=True,
            hide_index=True,
        )

with health_tab:
    marks = {"ok": "✅", "warn": "⚠️", "info": "💡"}
    for check in run_checks(paths):
        st.write(f"{marks[check.level]} **{check.name}**: {check.detail}")

store.close()
