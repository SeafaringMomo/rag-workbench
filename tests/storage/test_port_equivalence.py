"""The same rows read back the same through either backend.

This is the whole reason the port layer exists. If the two runtimes disagree on
a field, on how far `top_k` clamps, or on the message a bad input produces, then
`STORAGE_BACKEND` stops being a deployment choice and becomes a behaviour
change.
"""
from __future__ import annotations

import json

import httpx
import pytest

from rag_workbench.adapters.direct.vectors import DirectVectorAdapter
from rag_workbench.adapters.store.client import StoreClient
from rag_workbench.adapters.store.vectors import StoreVectorAdapter
from rag_workbench.ports.errors import ValidationError
from rag_workbench.ports.vectors import VectorRow

ROWS = [VectorRow(content="甲", vector=[0.1] * 8, page=0, section="一",
                  title="t", url="minio://b/k", doc_name="a.md",
                  embedding_model="m")]


class FakeMilvus:
    """Same shape as the fake in tests/test_direct_vectors.py, copied."""

    def __init__(self):
        self.rows: list[dict] = []
        self.search_kwargs: list[dict] = []

    def has_collection(self, name): return True

    def describe_collection(self, name):
        return {"loaded": True,
                "fields": [{"name": "vector", "params": {"dim": 8}}]}

    def load_collection(self, name): pass

    def upsert(self, collection_name, data): self.rows.extend(data)

    def insert(self, collection_name, data): self.rows.extend(data)

    def delete(self, collection_name, filter): self.rows = []

    def query(self, collection_name, filter, output_fields): return list(self.rows)

    def search(self, **kwargs):
        self.search_kwargs.append(kwargs)
        return [[{**row, "distance": 0.9} for row in self.rows[:kwargs["limit"]]]]


@pytest.fixture()
def milvus():
    """One instance: the adapter calls the factory per operation, so a fresh
    client each time would write into one collection and read from another."""
    return FakeMilvus()


@pytest.fixture()
def direct(milvus):
    return DirectVectorAdapter(collection_default="c1",
                               client_factory=lambda: milvus)


@pytest.fixture()
def store():
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/search"):
            seen.append(json.loads(request.content))
            return httpx.Response(200, json={"chunks": [{
                "chunk_id": "d1-0", "document_id": "d1", "content": "甲",
                "score": 0.9, "distance": 0.1, "title": "t", "url": "minio://b/k",
                "page": 0, "chunk_index": 0,
                "metadata": {"section": "一"}}], "total": 1})
        if request.method == "PUT":
            seen.append(json.loads(request.content))
        return httpx.Response(200, json={"written": 1})

    client = StoreClient(base_url="https://store.test:8765",
                         token_provider=lambda: "t",
                         transport=httpx.MockTransport(handler))
    adapter = StoreVectorAdapter(client=client, collection_default="c1")
    adapter.seen = seen
    return adapter


def _shape(hit) -> tuple:
    return (hit.document_id, hit.content, hit.title, hit.url,
            hit.page, hit.chunk_index, hit.metadata.get("section"))


def test_both_backends_return_the_same_hit_fields(direct, store) -> None:
    direct.upsert("c1", "d1", ROWS)
    store.upsert("c1", "d1", ROWS)

    direct_hit = direct.search("c1", [0.1] * 8, top_k=1)[0]
    store_hit = store.search("c1", [0.1] * 8, top_k=1)[0]

    assert _shape(direct_hit) == _shape(store_hit)


def test_both_backends_report_a_distance(direct, store) -> None:
    direct.upsert("c1", "d1", ROWS)
    store.upsert("c1", "d1", ROWS)

    assert direct.search("c1", [0.1] * 8)[0].distance == pytest.approx(0.1)
    assert store.search("c1", [0.1] * 8)[0].distance == pytest.approx(0.1)


def test_both_backends_clamp_top_k_identically(direct, store) -> None:
    direct.upsert("c1", "d1", ROWS)
    store.upsert("c1", "d1", ROWS)

    direct.search("c1", [0.1] * 8, top_k=5000)
    store.search("c1", [0.1] * 8, top_k=5000)

    assert direct._client_factory().search_kwargs[-1]["limit"] == 200
    assert store.seen[-1]["top_k"] == 200


def test_both_backends_reject_top_k_zero_identically(direct, store) -> None:
    with pytest.raises(ValidationError) as direct_error:
        direct.search("c1", [0.1] * 8, top_k=0)
    with pytest.raises(ValidationError) as store_error:
        store.search("c1", [0.1] * 8, top_k=0)

    assert str(direct_error.value) == str(store_error.value)


def test_both_backends_reject_an_illegal_document_id_identically(direct, store) -> None:
    with pytest.raises(ValidationError) as direct_error:
        direct.upsert("c1", "has/slash", ROWS)
    with pytest.raises(ValidationError) as store_error:
        store.upsert("c1", "has/slash", ROWS)

    assert str(direct_error.value) == str(store_error.value)


def test_both_backends_reject_an_illegal_collection_identically(direct, store) -> None:
    with pytest.raises(ValidationError) as direct_error:
        direct.upsert("has-dash", "d1", ROWS)
    with pytest.raises(ValidationError) as store_error:
        store.upsert("has-dash", "d1", ROWS)

    assert str(direct_error.value) == str(store_error.value)


def test_both_backends_carry_page_and_section_into_the_write(direct, store) -> None:
    direct.upsert("c1", "d1", ROWS)
    store.upsert("c1", "d1", ROWS)

    direct_row = direct._client_factory().rows[0]
    store_row = store.seen[0]

    assert direct_row["page"] == 0
    assert direct_row["metadata"]["section"] == "一"
    assert store_row["pages"] == [0]
    assert store_row["sections"] == ["一"]
