"""Storage operations are recorded identically for both backends."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from rag_workbench.audit import storage_ops
from rag_workbench.core import usage_store


@pytest.fixture()
def ledger(tmp_path, monkeypatch):
    fake = SimpleNamespace(database_path=str(tmp_path / "usage.sqlite3"))
    monkeypatch.setattr(usage_store, "settings", fake)
    usage_store.init_db()
    return fake


def test_a_record_carries_the_store_audit_fields(ledger) -> None:
    storage_ops.record_storage_op(backend="store", operation="vectors.upsert",
                                  target="c1", bytes_in=120, latency_ms=15,
                                  request_id="req-1")

    row = storage_ops.recent_storage_ops()[0]
    assert row["backend"] == "store"
    assert row["operation"] == "vectors.upsert"
    assert row["target"] == "c1"
    assert row["bytes_in"] == 120
    assert row["request_id"] == "req-1"
    assert row["status"] == "ok"


def test_both_backends_share_one_schema(ledger) -> None:
    storage_ops.record_storage_op(backend="store", operation="objects.put", target="b1")
    storage_ops.record_storage_op(backend="direct", operation="objects.put", target="b1")

    rows = storage_ops.recent_storage_ops()
    assert [r["backend"] for r in reversed(rows)] == ["store", "direct"]
    assert set(rows[0]) == set(rows[1])


def test_an_audit_failure_does_not_raise(ledger, monkeypatch) -> None:
    def boom():
        raise RuntimeError("disk full")

    monkeypatch.setattr(storage_ops, "_connection", boom)

    storage_ops.record_storage_op(backend="store", operation="x", target="y")

    assert storage_ops.recent_storage_ops() == []


def test_a_denied_operation_is_recorded(ledger) -> None:
    storage_ops.record_storage_op(backend="direct", operation="objects.put",
                                  target="../x", status="denied",
                                  error="illegal key")

    assert storage_ops.recent_storage_ops()[0]["status"] == "denied"


def test_the_newest_row_comes_first(ledger) -> None:
    for index in range(3):
        storage_ops.record_storage_op(backend="store", operation=f"op{index}",
                                      target="t")

    assert [r["operation"] for r in storage_ops.recent_storage_ops()] == [
        "op2", "op1", "op0"]


# ---------------------------------------------- the adapters write the rows
def test_a_direct_vector_write_is_audited(ledger) -> None:
    from rag_workbench.adapters.direct.vectors import DirectVectorAdapter
    from rag_workbench.ports.vectors import VectorRow

    class FakeMilvus:
        def has_collection(self, name): return True
        def describe_collection(self, name):
            return {"fields": [{"name": "vector", "params": {"dim": 8}}]}
        def load_collection(self, name): pass
        def upsert(self, collection_name, data): pass
        def delete(self, collection_name, filter): pass

    adapter = DirectVectorAdapter(collection_default="c1",
                                  client_factory=FakeMilvus)
    adapter.upsert("c1", "d1", [VectorRow(content="x", vector=[0.1] * 8)])

    row = storage_ops.recent_storage_ops()[0]
    assert (row["operation"], row["backend"], row["target"]) == (
        "vectors.upsert", "direct", "c1")


def test_a_failed_write_is_audited_with_an_error(ledger) -> None:
    from rag_workbench.adapters.direct.vectors import DirectVectorAdapter
    from rag_workbench.ports.vectors import VectorRow

    class BrokenMilvus:
        def has_collection(self, name): return True
        def describe_collection(self, name):
            return {"fields": [{"name": "vector", "params": {"dim": 8}}]}
        def upsert(self, collection_name, data):
            raise RuntimeError("milvus down")

    adapter = DirectVectorAdapter(collection_default="c1",
                                  client_factory=BrokenMilvus)

    with pytest.raises(RuntimeError):
        adapter.upsert("c1", "d1", [VectorRow(content="x", vector=[0.1] * 8)])

    row = storage_ops.recent_storage_ops()[0]
    assert row["status"] == "error"
    assert "milvus down" in row["error"]


def test_a_direct_object_write_is_audited(ledger) -> None:
    from rag_workbench.adapters.direct.objects import DirectObjectAdapter
    from rag_workbench.ports.objects import ObjectRef

    class FakeMinio:
        def bucket_exists(self, name): return True
        def put_object(self, bucket, key, data, length, content_type): pass

    adapter = DirectObjectAdapter(bucket_default="b1",
                                  client_factory=FakeMinio)
    adapter.put(ObjectRef("b1", "documents/d1/a.md"), b"body", "text/markdown")

    row = storage_ops.recent_storage_ops()[0]
    assert (row["operation"], row["backend"], row["target"]) == (
        "objects.put", "direct", "b1")
    assert row["bytes_in"] == 4
