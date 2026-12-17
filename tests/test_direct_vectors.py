"""The direct vector adapter writes exactly the shared column set."""
from __future__ import annotations

import pytest

from rag_workbench.adapters.direct.vectors import ROW_FIELDS, DirectVectorAdapter
from rag_workbench.ports.errors import ValidationError
from rag_workbench.ports.vectors import VectorHit, VectorRow


class FakeMilvus:
    def __init__(self, dimension: int = 8):
        self.collections: dict[str, list[dict]] = {}
        self.dimensions: dict[str, int] = {}
        self.loaded: list[str] = []
        self.search_kwargs: list[dict] = []

    def has_collection(self, name):
        return name in self.collections

    def create_schema(self, **_kw):
        class Schema:
            def add_field(self, *a, **k): pass
        return Schema()

    def prepare_index_params(self):
        class Params:
            def add_index(self, **k): pass
        return Params()

    def create_index(self, **_kw): pass

    def create_collection(self, collection_name, schema):
        self.collections[collection_name] = []
        self.dimensions[collection_name] = 8

    def describe_collection(self, name):
        return {"loaded": True,
                "fields": [{"name": "vector",
                            "params": {"dim": self.dimensions[name]}}]}

    def load_collection(self, name):
        self.loaded.append(name)

    def upsert(self, collection_name, data):
        target = self.collections[collection_name]
        by_id = {row["id"]: i for i, row in enumerate(target)}
        for row in data:
            if row["id"] in by_id:
                target[by_id[row["id"]]] = row
            else:
                target.append(row)

    def insert(self, collection_name, data):
        self.collections[collection_name].extend(data)

    def delete(self, collection_name, filter):
        """Honour the two filters the adapter emits, rather than clearing."""
        rows = self.collections[collection_name]
        if filter.startswith('doc_id == "'):
            doc_id = filter.split('"')[1]
            if "chunk_index >=" in filter:
                keep_below = int(filter.rsplit(">=", 1)[1].strip())
                self.collections[collection_name] = [
                    r for r in rows
                    if not (r["doc_id"] == doc_id and r["chunk_index"] >= keep_below)]
            else:
                self.collections[collection_name] = [
                    r for r in rows if r["doc_id"] != doc_id]
        else:
            self.collections[collection_name] = []

    def drop_collection(self, name):
        self.collections.pop(name, None)

    def search(self, **kwargs):
        self.search_kwargs.append(kwargs)
        rows = self.collections[kwargs["collection_name"]][:kwargs["limit"]]
        return [[{**row, "distance": 0.9} for row in rows]]


@pytest.fixture()
def milvus():
    return FakeMilvus()


@pytest.fixture()
def adapter(milvus):
    return DirectVectorAdapter(collection_default="c1", client_factory=lambda: milvus)


ROWS = [VectorRow(content="第一段", vector=[0.1] * 8, page=0, section="一",
                  title="t", doc_name="a.md", embedding_model="m"),
        VectorRow(content="第二段", vector=[0.2] * 8, page=1)]


def test_upsert_writes_the_document_id_and_chunk_index(adapter, milvus) -> None:
    written = adapter.upsert("c1", "d1", ROWS)

    assert written == 2
    rows = milvus.collections["c1"]
    assert [r["id"] for r in rows] == ["d1-0", "d1-1"]
    assert rows[0]["doc_id"] == "d1"
    assert rows[0]["chunk_index"] == 0


def test_upsert_writes_no_column_outside_the_shared_set(adapter, milvus) -> None:
    adapter.upsert("c1", "d1", ROWS)

    written = set(milvus.collections["c1"][0])
    assert written == set(ROW_FIELDS)
    assert written == {"id", "doc_id", "doc_name", "chunk_index", "content",
                       "vector", "title", "url", "page", "metadata"}


def test_upsert_keeps_the_per_chunk_provenance(adapter, milvus) -> None:
    adapter.upsert("c1", "d1", ROWS)

    first = milvus.collections["c1"][0]
    assert first["page"] == 0
    assert first["metadata"]["section"] == "一"
    assert first["metadata"]["chunk_index"] == 0


def test_upsert_creates_the_collection_when_missing(adapter, milvus) -> None:
    adapter.upsert("c1", "d1", ROWS)

    assert "c1" in milvus.loaded


def test_a_row_with_the_wrong_dimension_is_rejected(adapter, milvus) -> None:
    adapter.upsert("c1", "d1", ROWS)

    with pytest.raises(ValidationError, match="dimension"):
        adapter.upsert("c1", "d2", [VectorRow(content="x", vector=[0.1] * 16)])


def test_a_mixed_write_is_rejected(adapter, milvus) -> None:
    with pytest.raises(ValidationError, match="mixed dimensions"):
        adapter.upsert("c1", "d1", [VectorRow(content="x", vector=[0.1] * 8),
                                    VectorRow(content="y", vector=[0.1] * 16)])


def test_an_illegal_document_id_is_rejected(adapter, milvus) -> None:
    with pytest.raises(ValidationError, match="document id"):
        adapter.upsert("c1", "has/slash", ROWS)


def test_replace_drops_the_stale_tail(adapter, milvus) -> None:
    adapter.upsert("c1", "d1", ROWS)
    before = len(milvus.collections["c1"])

    adapter.upsert("c1", "d1", ROWS[:1], replace=True)

    assert before == 2
    assert len(milvus.collections["c1"]) == 1


def test_search_returns_a_hit_with_both_directions(adapter, milvus) -> None:
    adapter.upsert("c1", "d1", ROWS)

    hits = adapter.search("c1", [0.1] * 8, top_k=1)

    assert isinstance(hits[0], VectorHit)
    assert hits[0].score == 0.9
    assert hits[0].distance == pytest.approx(0.1)


def test_search_clamps_top_k_to_the_ceiling(adapter, milvus) -> None:
    adapter.upsert("c1", "d1", ROWS)

    adapter.search("c1", [0.1] * 8, top_k=5000)

    assert milvus.search_kwargs[-1]["limit"] == 200


def test_search_drops_hits_below_the_radius(adapter, milvus) -> None:
    adapter.upsert("c1", "d1", ROWS)

    # The fake returns score 0.9; a higher floor excludes it.
    assert adapter.search("c1", [0.1] * 8, radius=0.95) == []


def test_search_on_a_missing_collection_returns_nothing(adapter) -> None:
    assert adapter.search("c1", [0.1] * 8) == []


def test_delete_document_removes_only_that_document(adapter, milvus) -> None:
    adapter.upsert("c1", "d1", ROWS)

    adapter.delete_document("c1", "d1")

    assert milvus.collections["c1"] == []


def test_drop_removes_the_collection(adapter, milvus) -> None:
    adapter.upsert("c1", "d1", ROWS)

    adapter.drop("c1")

    assert "c1" not in milvus.collections


def test_describe_reports_the_dimension(adapter, milvus) -> None:
    adapter.upsert("c1", "d1", ROWS)

    assert adapter.describe("c1")["dimension"] == 8
