"""Contract tests for the graph and LightRAG-chat routes.

`rag-ingest` owns the LightRAG engine, so the stub is the service client: what
is under test is the HTTP shape the Graph and chat pages consume — the
normalized graph payload, the sources/entities mapping, the history clean-up,
and the fact that these routes do not build an engine here.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from rag_workbench.api.app import app
from rag_workbench.api.routes import chat as chat_routes
from rag_workbench.api.routes import graph as graph_routes
from rag_workbench.services import lightrag_engine


ANSWER = {"answer": "answer",
          "sources": [{"doc_name": "a.txt", "content": "body"}],
          "entities": [{"name": "A", "type": "ORG", "description": "d"}]}

SUBGRAPH = {"label": "A", "truncated": True,
            "nodes": [{"id": "n1", "label": "A", "type": "ORG",
                       "properties": {"entity_type": "ORG", "description": "d"}}],
            "edges": [{"id": "e1", "source": "n1", "target": "n1",
                       "description": "rel", "keywords": "k", "weight": 2.0}]}


class FakeIngest:
    """The service's `/v1` answers, as the control plane receives them."""

    def __init__(self):
        self.calls: list[tuple[str, str, dict]] = []
        self.overrides: dict[tuple[str, str], object] = {}

    def request(self, method, path, **kw):
        self.calls.append((method, path, kw))
        if (method, path) in self.overrides:
            answer = self.overrides[(method, path)]
            if isinstance(answer, Exception):
                raise answer
            return answer
        if path == "/v1/graph/labels/popular":
            return {"labels": ["A", "B"]}
        if path == "/v1/graph/labels/search":
            return {"labels": ["A"]}
        if path == "/v1/graph/subgraph":
            return {**SUBGRAPH, "label": (kw.get("json") or {}).get("label", "*")}
        if path == "/v1/graph/status":
            return {"started": True, "chat_model": "m", "embedding_model": "e",
                    "embedding_dim": 8}
        return dict(ANSWER)


@pytest.fixture()
def ingest_service(monkeypatch):
    fake = FakeIngest()
    import rag_workbench.proxy.client as proxy_client
    monkeypatch.setattr(proxy_client, "ingest_client", lambda: fake)
    for module in (chat_routes, graph_routes):
        if hasattr(module, "ingest_client"):
            monkeypatch.setattr(module, "ingest_client", lambda: fake)
    return fake


@pytest.fixture()
def client(monkeypatch, ingest_service):
    monkeypatch.setattr(chat_routes, "validate_model_selection", lambda *a: None)
    # Neither route may build an engine here.
    def boom(*_a, **_k):
        raise AssertionError("the control plane must not build an engine to read")

    monkeypatch.setattr(lightrag_engine, "get_engine", boom)
    return TestClient(app)


def test_popular_labels_returns_a_plain_list(client) -> None:
    body = client.post("/api/graph/labels/popular?limit=5").json()
    assert body == {"labels": ["A", "B"]}


def test_label_search_forwards_the_query(client) -> None:
    body = client.post("/api/graph/labels/search", params={"q": "A", "limit": 5}).json()
    assert body == {"labels": ["A"]}


def test_subgraph_is_normalized_for_the_canvas(client) -> None:
    body = client.post("/api/graph/subgraph",
                       params={"label": "A", "max_depth": 2, "max_nodes": 50}).json()
    assert body["label"] == "A"
    assert body["truncated"] is True
    assert body["nodes"] == [{"id": "n1", "label": "A", "type": "ORG",
                              "properties": {"entity_type": "ORG", "description": "d"}}]
    assert body["edges"] == [{"id": "e1", "source": "n1", "target": "n1",
                              "description": "rel", "keywords": "k", "weight": 2.0}]


def test_graph_failure_is_a_502_not_a_500(client, ingest_service, monkeypatch) -> None:
    from rag_workbench.proxy.client import ServiceError

    ingest_service.overrides[("POST", "/v1/graph/labels/popular")] = ServiceError(
        "neo4j down", status=502, service="rag-ingest")
    response = client.post("/api/graph/labels/popular")
    assert response.status_code == 502
    assert "neo4j down" in response.json()["detail"]


def test_missing_lightrag_is_a_503(client, ingest_service) -> None:
    """The service says 503 when LightRAG is not installed; keep that meaning."""
    from rag_workbench.proxy.client import ServiceError

    ingest_service.overrides[("POST", "/v1/graph/labels/popular")] = ServiceError(
        "install the extra", status=503, service="rag-ingest")
    response = client.post("/api/graph/labels/popular")
    assert response.status_code == 503


def test_lightrag_chat_returns_sources_and_entities(client) -> None:
    body = client.post("/api/chat", json={"message": "q?", "engine": "lightrag",
                                          "lightrag_mode": "mix", "top_k": 5}).json()
    assert body["engine"] == "lightrag"
    assert body["answer"] == "answer"
    assert body["sources"][0]["doc_name"] == "a.txt"
    assert body["entities"][0]["name"] == "A"


def test_lightrag_chat_cleans_the_history(monkeypatch, ingest_service) -> None:
    monkeypatch.setattr(chat_routes, "validate_model_selection", lambda *a: None)
    TestClient(app).post("/api/chat", json={
        "message": "q?", "engine": "lightrag",
        "conversation_history": [
            {"role": "user", "content": " first "},
            {"role": "system", "content": "drop me"},
            {"role": "assistant", "content": "   "},
            {"role": "assistant", "content": "done"},
        ]})
    sent = next(kw for _m, path, kw in ingest_service.calls if path == "/v1/query")
    assert sent["json"]["conversation_history"] == [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "done"}]


def test_native_chat_forwards_history_to_the_rag_service(monkeypatch) -> None:
    """The Chat page sends history for both engines, so native must use it."""
    seen = {}

    def fake_answer(message, top_k, temperature, max_tokens, chat_model,
                    embedding_model, collection_name, conversation_history):
        seen.update(history=conversation_history, message=message)
        return {"answer": "ok", "sources": []}

    monkeypatch.setattr(chat_routes, "answer", fake_answer)
    monkeypatch.setattr(chat_routes, "validate_model_selection", lambda *a: None)
    response = TestClient(app).post("/api/chat", json={
        "message": "follow-up", "engine": "native", "use_rag": True,
        "conversation_history": [{"role": "user", "content": "first"},
                                 {"role": "assistant", "content": "answer"}]})
    assert response.status_code == 200
    assert seen["history"] == [{"role": "user", "content": "first"},
                               {"role": "assistant", "content": "answer"}]


def test_plain_chat_prepends_history_to_the_messages(monkeypatch) -> None:
    sent = {}

    class FakeRegistry:
        def chat(self, model, messages, **options):
            sent["messages"] = messages
            return SimpleNamespace(choices=[SimpleNamespace(
                message=SimpleNamespace(content="ok"))], usage=None)

    monkeypatch.setattr(chat_routes, "registry", FakeRegistry())
    monkeypatch.setattr(chat_routes, "settings", SimpleNamespace(
        models=[SimpleNamespace(name="m", category="chat")], chat_model="m"))
    response = TestClient(app).post("/api/chat", json={
        "message": "follow-up", "engine": "native", "use_rag": False,
        "chat_model": "m",
        "conversation_history": [{"role": "user", "content": "first"},
                                 {"role": "assistant", "content": "answer"}]})
    assert response.status_code == 200
    assert sent["messages"] == [{"role": "user", "content": "first"},
                               {"role": "assistant", "content": "answer"},
                               {"role": "user", "content": "follow-up"}]
