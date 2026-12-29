"""The rag-store graph adapter speaks the /v1 graph surface.

Two contract details are invisible until they break a page:

- every read carries `?workspace=`, because the gateway's default namespace is
  its own (`base`) while the workbench writes `lightrag`, and an omitted
  parameter reads an empty graph that still answers `200`
  (docs/RAG-STORE-FEEDBACK.md S6);
- a node's canvas `label` is its entity name, not its Neo4j workspace label.
  Using `labels[0]` made every node read "lightrag" on the canvas.
"""
from __future__ import annotations

import json

import httpx
import pytest

from rag_storage.adapters.store.client import StoreClient
from rag_storage.adapters.store.graphs import StoreGraphAdapter


@pytest.fixture()
def calls():
    return []


@pytest.fixture()
def adapter(calls):
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path, dict(request.url.params)))
        path = request.url.path
        if path == "/v1/graph/health":
            return httpx.Response(200, json={
                "workspace": "lightrag", "node_count": 1, "edge_count": 0,
                "workspaces": ["base", "lightrag"]})
        if path == "/v1/graph/nodes":
            return httpx.Response(200, json={
                "workspace": "lightrag", "count": 1, "truncated": False,
                "nodes": [{"entity_id": "Milvus", "labels": ["lightrag"],
                           "entity_type": "artifact", "description": "a db"}]})
        if path == "/v1/graph/edges":
            return httpx.Response(200, json={
                "workspace": "lightrag", "count": 1, "truncated": False,
                "edges": [{"source": "Milvus", "target": "Neo4j",
                           "description": "with", "weight": 1.0}]})
        if path == "/v1/graph/node":
            return httpx.Response(200, json={"entity_id": "Docs/A.Md",
                                             "entity_type": "content"})
        return httpx.Response(200, json={})

    client = StoreClient("http://store.test", lambda: "t",
                         transport=httpx.MockTransport(handler))
    return StoreGraphAdapter(client, workspace="lightrag")


def test_every_read_carries_the_workspace(adapter, calls) -> None:
    """The namespace must never be left to the gateway's default."""
    adapter.popular(5)
    adapter.whole_graph(10)
    adapter.search("x", 5)
    adapter.get_node("Docs/A.Md")

    assert calls, "the adapter made no calls"
    for _method, _path, params in calls:
        assert params.get("workspace") == "lightrag", (
            f"a read omitted the workspace: {_method} {_path} {params}")


def test_a_node_label_is_the_entity_name_not_the_workspace(adapter) -> None:
    """`labels[0]` is the Neo4j workspace; drawing it makes every dot "lightrag"."""
    graph = adapter.whole_graph(10)

    assert graph["nodes"][0]["label"] == "Milvus"
    assert graph["nodes"][0]["id"] == "Milvus"


def test_whole_graph_assembles_nodes_and_edges(adapter) -> None:
    graph = adapter.whole_graph(10)

    assert len(graph["nodes"]) == 1 and len(graph["edges"]) == 1
    assert graph["edges"][0] == {"id": "Milvus|Neo4j", "source": "Milvus",
                                 "target": "Neo4j", "description": "with",
                                 "keywords": "", "weight": 1.0}
    assert graph["truncated"] is False


def test_with_workspace_returns_a_copy(adapter) -> None:
    """The runtime holds one adapter; a selector must not rebind it in place."""
    other = adapter.with_workspace("base")

    assert other is not adapter
    assert other._workspace == "base"
    assert adapter._workspace == "lightrag", "the original was mutated"


def test_the_gateway_listing_is_passed_through(adapter) -> None:
    assert adapter.workspaces()["workspaces"] == ["base", "lightrag"]
