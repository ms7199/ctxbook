"""The Streamlit page itself, rendered headlessly with Streamlit's AppTest."""

from pathlib import Path

import pytest

pytest.importorskip("streamlit", reason="dashboard extra not installed")

from streamlit.testing.v1 import AppTest

import ctxbook.dashboard.app as app_module
from ctxbook.core.service import MemoryService
from ctxbook.storage.sqlite_store import SqliteStore

APP = app_module.__file__


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "home"
    monkeypatch.setenv("CTXBOOK_HOME", str(folder))
    return folder


def test_empty_install_shows_a_hint(home: Path) -> None:
    page = AppTest.from_file(APP, default_timeout=30).run()

    assert not page.exception
    assert "No memories yet" in page.info[0].value


def test_dashboard_renders_real_data(home: Path) -> None:
    home.mkdir()
    store = SqliteStore(home / "memory.db", embed_model=None, embed_dim=None)
    service = MemoryService(store, None)
    old = service.save("The orders service uses Postgres", "shop", "claude-code").memory_id
    service.update(old, "The orders service uses MongoDB", "cursor")
    store.close()

    page = AppTest.from_file(APP, default_timeout=30).run()

    assert not page.exception
    metrics = {m.label: m.value for m in page.metric}
    assert metrics["Facts stored"] == "2"
    assert metrics["Active"] == "1"
    assert metrics["Replaced"] == "1"
    assert metrics["AI apps"] == "2"
    assert len(page.tabs) == 5
    facts = page.dataframe[0].value
    assert list(facts["fact"]) == ["The orders service uses MongoDB"]
