"""Ingest task records must not silently drop a step they did not start with.

A task is created with the native six stages. An optional stage (LightRAG
indexing) arrives later, and its failure is exactly the thing a user needs to
see — so an update for an unknown step appends it instead of vanishing.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from rag_workbench.core import usage_store


@pytest.fixture()
def store(tmp_path, monkeypatch):
    """Point the ledger at a temp database and create the schema."""
    settings = SimpleNamespace(database_path=str(tmp_path / "usage.sqlite3"))
    monkeypatch.setattr(usage_store, "settings", settings)
    usage_store.init_db()
    return usage_store


def test_native_steps_are_created_pending(store) -> None:
    store.create_ingest_task("t1", "a.pdf")

    details = store.get_ingest_task("t1")["details"]

    keys = [item["key"] for item in details]
    assert keys == ["upload", "minio", "split", "embedding", "collection",
                    "persist", "lightrag"]
    assert all(item["status"] == "pending" for item in details)


def test_an_optional_step_is_recorded_even_though_it_starts_pending(store) -> None:
    store.create_ingest_task("t1", "a.pdf")

    store.update_ingest_task("t1", "lightrag", "completed", "图谱已写入")

    item = next(i for i in store.get_ingest_task("t1")["details"] if i["key"] == "lightrag")
    assert item["status"] == "completed"
    assert item["message"] == "图谱已写入"


def test_an_unknown_step_is_appended_not_dropped(store) -> None:
    """The regression: a stage absent from the created list still shows up."""
    store.create_ingest_task("t1", "a.pdf")

    store.update_ingest_task("t1", "graph_failure", "failed", "LLM down")

    details = store.get_ingest_task("t1")["details"]
    item = next(i for i in details if i["key"] == "graph_failure")
    assert item["status"] == "failed"
    assert item["message"] == "LLM down"


def test_updating_a_known_step_does_not_duplicate_it(store) -> None:
    store.create_ingest_task("t1", "a.pdf")

    store.update_ingest_task("t1", "persist", "completed", "已写入 3 条记录")
    store.update_ingest_task("t1", "persist", "completed", "已写入 3 条记录")

    items = [i for i in store.get_ingest_task("t1")["details"] if i["key"] == "persist"]
    assert len(items) == 1
    assert items[0]["message"] == "已写入 3 条记录"


def test_updating_a_task_that_does_not_exist_is_a_no_op(store) -> None:
    store.create_ingest_task("t1", "a.pdf")

    store.update_ingest_task("missing", "persist", "completed", "ignored")

    assert store.get_ingest_task("missing") is None
