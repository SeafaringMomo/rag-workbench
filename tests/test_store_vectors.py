"""Store-side vector and graph adapters: request shape and back-compat."""
from __future__ import annotations

import base64
import json

import httpx
import pytest

from rag_workbench.adapters.store.client import StoreClient
from rag_workbench.adapters.store.graphs import StoreGraphAdapter
from rag_workbench.adapters.store.vectors import StoreVectorAdapter
from rag_workbench.ports.errors import UpstreamError, ValidationError
from rag_workbench.ports.graphs import GraphEdge, GraphNode
from rag_workbench.ports.vectors import VectorRow


def make_client(handler, bucket="c1"):
    return StoreClient(base_url="https://store.test:8765",
                       token_provider=lambda: "t",
                       transport=httpx.MockTransport(handler))


@pytest.fixture()
def calls():
    return []


@pytest.fixture()
def vector_adapter(calls):
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url), request.content))
        url = str(request.url)
        if url.endswith("/chunks") and request.method == "PUT":
            return httpx.Response(200, json={"written": 2, "dimension": 8})
        if url.endswith("/search"):
            return httpx.Response(200, json={"chunks": [{
                "chunk_id": "d1-0", "document_id": "d1", "content": "甲",
                "score": 0.91, "distance": 0.09, "title": "t", "url": "",
                "page": 0, "chunk_index": 0,
                "metadata": {"section": "一"}}], "total": 1})
        if request.method == "GET":
            return httpx.Response(404, json={"error": "not_found"})
        return httpx.Response(200, json={"dropped": True})

    return StoreVectorAdapter(client=make_client(handler), collection_default="c1")


ROWS = [VectorRow(content="甲", vector=[0.1] * 8, page=0, section="一",
                  title="t", doc_name="a.md", embedding_model="m"),
        VectorRow(content="乙", vector=[0.2] * 8, page=1)]


# ------------------------------------------------------------------ vectors
def test_upsert_sends_parallel_pages_and_sections(vector_adapter, calls) -> None:
    vector_adapter.upsert("c1", "d1", ROWS)

    body = json.loads(calls[0][2])
    assert body["chunks"] == ["甲", "乙"]
    assert body["pages"] == [0, 1]
    assert body["sections"] == ["一", None]


def test_upsert_sends_no_undeclared_field(vector_adapter, calls) -> None:
    vector_adapter.upsert("c1", "d1", ROWS)

    body = json.loads(calls[0][2])
    allowed = {"collection", "chunks", "vectors", "pages", "sections", "title",
               "url", "doc_name", "embedding_model", "replace"}
    assert set(body) <= allowed


def test_vectors_are_base64_float32(vector_adapter, calls) -> None:
    vector_adapter.upsert("c1", "d1", ROWS)

    body = json.loads(calls[0][2])
    raw = base64.b64decode(body["vectors"][0])
    assert len(raw) == 8 * 4          # eight float32 values


def test_upsert_rejects_an_illegal_document_id_before_the_call(vector_adapter,
                                                               calls) -> None:
    with pytest.raises(ValidationError, match="document id"):
        vector_adapter.upsert("c1", "has/slash", ROWS)

    assert calls == []


def test_upsert_rejects_a_mixed_dimension_write(vector_adapter, calls) -> None:
    with pytest.raises(UpstreamError, match="mixed dimensions"):
        vector_adapter.upsert("c1", "d1", [VectorRow(content="x", vector=[0.1] * 8),
                                           VectorRow(content="y", vector=[0.1] * 16)])

    assert calls == []


def test_search_maps_the_hit_including_distance(vector_adapter) -> None:
    hit = vector_adapter.search("c1", [0.1] * 8, top_k=5)[0]

    assert hit.score == 0.91
    assert hit.distance == 0.09
    assert hit.metadata["section"] == "一"


def test_search_clamps_top_k(vector_adapter, calls) -> None:
    vector_adapter.search("c1", [0.1] * 8, top_k=5000)

    assert json.loads(calls[0][2])["top_k"] == 200


def test_search_forwards_the_radius(vector_adapter, calls) -> None:
    vector_adapter.search("c1", [0.1] * 8, radius=0.7)

    assert json.loads(calls[0][2])["radius"] == 0.7


def test_search_on_a_missing_collection_returns_nothing() -> None:
    def handler(request):
        return httpx.Response(404, json={"error": "not_found"})

    adapter = StoreVectorAdapter(client=make_client(handler), collection_default="c1")

    assert adapter.search("c1", [0.1] * 8) == []


def test_describe_on_a_missing_collection_reports_empty() -> None:
    def handler(request):
        return httpx.Response(404, json={"error": "not_found"})

    adapter = StoreVectorAdapter(client=make_client(handler), collection_default="c1")

    assert adapter.describe("c1")["row_count"] == 0


# -------------------------------------------------------------------- graph
@pytest.fixture()
def graph_adapter(calls):
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url), request.content))
        url = str(request.url)
        if url.endswith("/nodes") and request.method == "POST":
            return httpx.Response(200, json={"nodes_written": 1})
        if url.endswith("/edges") and request.method == "POST":
            return httpx.Response(200, json={"edges_written": 1})
        if request.method == "DELETE" and "/edges" in url:
            return httpx.Response(200, json={"removed": 1})
        if request.method == "DELETE":
            return httpx.Response(200, json={"removed": 1})
        if "/search" in url and "/graph/" in url:
            return httpx.Response(200, json={"query": "A", "total": 2, "hits": [
                {"entity_id": "A", "score": 1.0, "entity_type": "t"},
                {"entity_id": "B", "score": 0.5, "entity_type": "t"}]})
        if "/neighbors" in url:
            return httpx.Response(200, json={"neighbors": [{
                "neighbor": "B", "direction": "both",
                "edge": {"source": "A", "target": "B", "description": "边",
                         "keywords": "k", "weight": 2.0, "source_id": "d1-0",
                         "extra": {}}}]})
        if "/subgraph" in url:
            return httpx.Response(200, json={"nodes": [], "edges": [],
                                             "truncated": False})
        if "/nodes/" in url:
            return httpx.Response(404, json={"error": "not_found"})
        return httpx.Response(404, json={"error": "not_found"})

    return StoreGraphAdapter(client=make_client(handler))


def test_upsert_nodes_sends_the_lightrag_fields(graph_adapter, calls) -> None:
    graph_adapter.upsert_nodes([GraphNode("A", entity_type="t", description="d",
                                           source_id="d1-0")])

    body = json.loads(calls[0][2])
    assert body["nodes"][0]["entity_id"] == "A"
    assert body["nodes"][0]["source_id"] == "d1-0"


def test_upsert_edges_sends_source_and_target(graph_adapter, calls) -> None:
    graph_adapter.upsert_edges([GraphEdge("A", "B", description="边", weight=2.0)])

    body = json.loads(calls[0][2])
    assert body["edges"][0] == {"source": "A", "target": "B", "description": "边",
                                "keywords": "", "weight": 2.0, "source_id": ""}


def test_neighbors_returns_the_edge_and_direction(graph_adapter) -> None:
    edges = graph_adapter.neighbors("A")

    assert edges[0][0].weight == 2.0
    assert edges[0][1] == "both"


def test_get_node_returns_none_on_404(graph_adapter) -> None:
    assert graph_adapter.get_node("missing") is None


def test_delete_edge_calls_the_undirected_route(graph_adapter, calls) -> None:
    assert graph_adapter.delete_edge("B", "A") is True

    method, url, _ = calls[0]
    assert method == "DELETE"
    assert "source=B" in url and "target=A" in url


def test_delete_edge_is_idempotent() -> None:
    def handler(request):
        return httpx.Response(200, json={"removed": 0})

    adapter = StoreGraphAdapter(client=make_client(handler))

    assert adapter.delete_edge("A", "B") is False


def test_delete_node_reports_whether_it_existed(graph_adapter) -> None:
    assert graph_adapter.delete_node("A") is True


def test_search_returns_entity_ids_from_the_hits_list(graph_adapter) -> None:
    """The gateway answers `hits[]`, not a bare `entities` list."""
    assert graph_adapter.search("A") == ["A", "B"]


def test_search_page_carries_the_truncated_flag() -> None:
    """`total` equals `len(hits)`, so only `truncated` says there are more."""
    def handler(request):
        return httpx.Response(200, json={
            "workspace": "base", "query": "A", "total": 1, "truncated": True,
            "hits": [{"entity_id": "A", "score": 1.0, "entity_type": "t"}]})

    adapter = StoreGraphAdapter(client=make_client(handler))

    page = adapter.search_page("A", limit=1)

    assert page.hits == ["A"]
    assert page.truncated is True


def test_search_page_reports_a_complete_answer() -> None:
    def handler(request):
        return httpx.Response(200, json={
            "workspace": "base", "query": "A", "total": 2, "truncated": False,
            "hits": [{"entity_id": "A", "score": 1.0}, {"entity_id": "B", "score": 0.5}]})

    page = StoreGraphAdapter(client=make_client(handler)).search_page("A")

    assert page.hits == ["A", "B"]
    assert page.truncated is False
