"""The chat, embed, LightRAG-status and graph routes forward to `rag-ingest`.

`rag-ingest` owns the index and the engine, so `/api/chat`, `/api/lightrag/status`
and `/api/graph/*` are thin HTTP forwards. What is under test is the mapping the
chat page's contract depends on: `ChatRequest` → the service's `QueryRequest`,
the cleaned history, the status a service failure becomes, and that no engine is
built here.

`/api/embed` is the exception: embedding is a pure model call (no engine, no
storage), so it stays in this process against `rag_core.model_registry`.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fake_services import json_body, use_fake_services
from fastapi.testclient import TestClient

from rag_core.proxy.client import ServiceError
from rag_workbench.api.app import app
from rag_workbench.api.routes import chat as chat_routes


@pytest.fixture()
def services(monkeypatch):
    return use_fake_services(monkeypatch)


@pytest.fixture()
def client(services, monkeypatch):
    # A model the picker would offer; the guard itself is tested elsewhere.
    monkeypatch.setattr(chat_routes, "validate_model_selection", lambda *a: None)
    return TestClient(app)


def _query_call(services) -> tuple:
    calls = [call for call in services.ingest.calls if call[:2] == ("POST", "/v1/query")]
    assert calls, "the route must call the ingest service's /v1/query"
    return calls[-1]


# --------------------------------------------------------------------- chat
def test_chat_forwards_the_native_query(client, services) -> None:
    body = client.post("/api/chat", json={
        "message": "q?", "engine": "native", "use_rag": True, "top_k": 5,
        "temperature": 0.2, "max_tokens": 64,
        "chat_model": "cm", "embedding_model": "em",
        "collection_name": "coll"}).json()

    sent = json_body(_query_call(services))
    assert sent["message"] == "q?"
    assert sent["engine"] == "native"
    assert sent["top_k"] == 5
    assert sent["temperature"] == 0.2
    assert sent["max_tokens"] == 64
    assert sent["chat_model"] == "cm"
    assert sent["embedding_model"] == "em"
    assert sent["collection_name"] == "coll"
    # The service's own answer is passed through, model included.
    assert body["answer"] == "forwarded answer"


def test_lightrag_chat_maps_the_mode_and_widens_the_candidate_pool(client, services) -> None:
    body = client.post("/api/chat", json={
        "message": "q?", "engine": "lightrag", "lightrag_mode": "global",
        "top_k": 5}).json()

    sent = json_body(_query_call(services))
    assert sent["engine"] == "lightrag"
    assert sent["mode"] == "global"
    assert sent["chunk_top_k"] == 5
    # The graph retriever is asked for a wider candidate set than it returns.
    assert sent["top_k"] == 50
    assert body["engine"] == "lightrag"
    assert body["mode"] == "global"
    assert body["answer"] == "forwarded answer"
    assert body["sources"] == [{"doc_name": "a.txt"}]
    assert body["entities"] == [{"name": "A"}]


def test_the_history_is_cleaned_before_it_is_forwarded(client, services) -> None:
    client.post("/api/chat", json={
        "message": "q?", "engine": "lightrag",
        "conversation_history": [
            {"role": "user", "content": " first "},
            {"role": "system", "content": "drop me"},
            {"role": "assistant", "content": "   "},
            {"role": "assistant", "content": "done"},
        ]})

    assert json_body(_query_call(services))["conversation_history"] == [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "done"}]


def test_plain_chat_stays_in_this_process(client, services, monkeypatch) -> None:
    """`use_rag=false` is a model call, not a retrieval: no service round trip.

    The service has no plain-answer mode, and inventing one would make the chat
    page pay for a retrieval it asked to skip. The call is a pure registry call,
    the same reason `/api/embed` stays here.
    """
    sent: dict = {}

    class FakeRegistry:
        def chat(self, model, messages, **options):
            sent["model"] = model
            sent["messages"] = messages
            return SimpleNamespace(choices=[SimpleNamespace(
                message=SimpleNamespace(content="ok"))], usage=None)

    monkeypatch.setattr(chat_routes, "registry", FakeRegistry())
    monkeypatch.setattr(chat_routes, "settings", SimpleNamespace(
        models=[SimpleNamespace(name="m", category="chat")], chat_model="m"))

    body = client.post("/api/chat", json={
        "message": "follow-up", "engine": "native", "use_rag": False,
        "chat_model": "m",
        "conversation_history": [{"role": "user", "content": "first"},
                                 {"role": "assistant", "content": "answer"}]}).json()

    assert sent["messages"] == [{"role": "user", "content": "first"},
                                {"role": "assistant", "content": "answer"},
                                {"role": "user", "content": "follow-up"}]
    assert body == {"model": "m", "answer": "ok", "usage": None, "sources": []}
    assert services.ingest.paths() == []


def test_a_plain_chat_with_an_unknown_chat_model_is_422(client, services, monkeypatch) -> None:
    monkeypatch.setattr(chat_routes, "settings", SimpleNamespace(
        models=[SimpleNamespace(name="m", category="embedding")], chat_model="m"))

    response = client.post("/api/chat", json={
        "message": "hi", "engine": "native", "use_rag": False, "chat_model": "m"})

    assert response.status_code == 422


# --------------------------------------------------- saved model, not .env
def test_chat_uses_the_saved_model_not_the_env_default(client, services, tmp_path, monkeypatch) -> None:
    """A model saved on the settings page must reach chat, not the `.env` default.

    `PUT /api/settings/models` writes `chat_model`/`embedding_model` into this
    process's ledger; the chat route used to resolve with
    `get_setting("chat_model", settings.chat_model)`. After the move it read
    `settings.chat_model` (the `.env` value), so saving a model stopped taking
    effect — and the forward then put that `.env` value into the service payload,
    overriding the service's own `ingest-model` fallback too.
    """
    from rag_core import usage_store

    monkeypatch.setattr(usage_store, "settings",
                        SimpleNamespace(database_path=str(tmp_path / "chat.sqlite3")))
    usage_store.init_db()
    usage_store.set_settings({"chat_model": "saved-model",
                              "embedding_model": "saved-emb"})

    client.post("/api/chat", json={"message": "q?", "engine": "native", "use_rag": True})

    sent = json_body(_query_call(services))
    assert sent["chat_model"] == "saved-model"
    assert sent["embedding_model"] == "saved-emb"


def test_plain_chat_uses_the_saved_model(client, services, tmp_path, monkeypatch) -> None:
    from rag_core import usage_store

    monkeypatch.setattr(usage_store, "settings",
                        SimpleNamespace(database_path=str(tmp_path / "chat2.sqlite3")))
    usage_store.init_db()
    usage_store.set_settings({"chat_model": "saved-model"})
    seen: dict = {}

    class FakeRegistry:
        def chat(self, model, messages, **options):
            seen["model"] = model
            return SimpleNamespace(choices=[SimpleNamespace(
                message=SimpleNamespace(content="ok"))], usage=None)

    monkeypatch.setattr(chat_routes, "registry", FakeRegistry())
    # The guard reads `settings.models`; accept the saved name and keep the
    # `.env` defaults distinct from it so a fallback to them would be visible.
    monkeypatch.setattr(chat_routes, "settings", SimpleNamespace(
        models=[SimpleNamespace(name="saved-model", category="chat")],
        chat_model="env-default", embedding_model="env-emb"))

    response = client.post("/api/chat", json={
        "message": "hi", "engine": "native", "use_rag": False})

    assert response.status_code == 200
    assert seen["model"] == "saved-model"


def test_embed_uses_the_saved_embedding_model(client, services, tmp_path, monkeypatch) -> None:
    from rag_core import usage_store

    monkeypatch.setattr(usage_store, "settings",
                        SimpleNamespace(database_path=str(tmp_path / "chat3.sqlite3")))
    usage_store.init_db()
    usage_store.set_settings({"embedding_model": "saved-emb"})
    seen: dict = {}

    def fake_embed(texts, model=None):
        seen["model"] = model
        return [[0.1, 0.2]]

    monkeypatch.setattr(chat_routes, "registry", SimpleNamespace(embed=fake_embed))

    body = client.post("/api/embed", json={"text": "hello"}).json()

    assert seen["model"] == "saved-emb"
    assert body["model"] == "saved-emb"


# -------------------------------------------------------------- error mapping
def test_a_model_mismatch_is_carried_through_as_a_conflict(client, services) -> None:
    """The service refuses an unmatchable embedding model with a 409.

    It used to leave the ingest service as an unhandled `ValueError` → HTTP 500,
    which the chat page rendered as "接线错误" instead of the sentence that says
    which model the collection was built with.
    """
    services.ingest.overrides[("POST", "/v1/query")] = ServiceError(
        "rag-ingest answered 409: collection was built with bge-m3",
        status=409, service="rag-ingest",
        detail="collection was built with bge-m3")

    response = client.post("/api/chat", json={
        "message": "q?", "engine": "native", "use_rag": True})

    assert response.status_code == 409
    assert "bge-m3" in response.json()["detail"]


def test_a_service_failure_is_a_502_with_the_detail(client, services) -> None:
    services.ingest.overrides[("POST", "/v1/query")] = ServiceError(
        "rag-ingest answered 500: boom", status=500, service="rag-ingest",
        detail="boom")

    response = client.post("/api/chat", json={
        "message": "q?", "engine": "native", "use_rag": True})

    assert response.status_code == 502
    assert response.json()["detail"] == "boom"


def test_an_unreachable_service_is_a_502(client, services) -> None:
    services.ingest.overrides[("POST", "/v1/query")] = ServiceError(
        "rag-ingest unreachable", service="rag-ingest")

    response = client.post("/api/chat", json={
        "message": "q?", "engine": "lightrag"})

    assert response.status_code == 502


# --------------------------------------------------------------- status/embed
def test_lightrag_status_forwards_to_the_service(client, services) -> None:
    services.ingest.overrides[("GET", "/v1/graph/status")] = {
        "started": True, "chat_model": "m", "embedding_model": "e",
        "embedding_dim": 8}

    body = client.post("/api/lightrag/status").json()

    assert body["started"] is True
    assert "/v1/graph/status" in services.ingest.paths("GET")


def test_missing_lightrag_is_a_503(client, services) -> None:
    services.ingest.overrides[("GET", "/v1/graph/status")] = ServiceError(
        "LightRAG is unavailable", status=503, service="rag-ingest")

    assert client.post("/api/lightrag/status").status_code == 503


def test_embed_answer_a_vector_without_calling_a_service(client, services, monkeypatch) -> None:
    monkeypatch.setattr(chat_routes, "registry",
                        SimpleNamespace(embed=lambda texts, model=None: [[0.1, 0.2, 0.3]]))

    body = client.post("/api/embed", json={"text": "hello"}).json()

    assert body["dimensions"] == 3
    assert body["preview"] == [0.1, 0.2, 0.3]
    assert services.ingest.paths() == [] and services.split.paths() == []


# -------------------------------------------------------------------- graph
def test_popular_labels_forward_the_limit(client, services) -> None:
    services.ingest.overrides[("POST", "/v1/graph/labels/popular")] = {
        "labels": ["A", "B"]}

    body = client.post("/api/graph/labels/popular?limit=5").json()

    assert body == {"labels": ["A", "B"]}
    assert json_body(_last(services, "/v1/graph/labels/popular")) == {"limit": 5}


def test_label_search_forwards_the_query(client, services) -> None:
    services.ingest.overrides[("POST", "/v1/graph/labels/search")] = {"labels": ["A"]}

    body = client.post("/api/graph/labels/search", params={"q": "A", "limit": 5}).json()

    assert body == {"labels": ["A"]}
    assert json_body(_last(services, "/v1/graph/labels/search")) == {
        "query": "A", "limit": 5}


def test_subgraph_forwards_its_bounds(client, services) -> None:
    subgraph = {"label": "A", "truncated": True, "nodes": [], "edges": []}
    services.ingest.overrides[("POST", "/v1/graph/subgraph")] = subgraph

    body = client.post("/api/graph/subgraph",
                       params={"label": "A", "max_depth": 2, "max_nodes": 50}).json()

    assert body == subgraph
    assert json_body(_last(services, "/v1/graph/subgraph")) == {
        "label": "A", "max_depth": 2, "max_nodes": 50}


def test_graph_failure_is_a_502_not_a_500(client, services) -> None:
    services.ingest.overrides[("POST", "/v1/graph/labels/popular")] = ServiceError(
        "neo4j down", status=502, service="rag-ingest")

    response = client.post("/api/graph/labels/popular")

    assert response.status_code == 502
    assert "neo4j down" in response.json()["detail"]


def test_missing_lightrag_on_the_graph_is_a_503(client, services) -> None:
    """The service says 503 when LightRAG is not available; keep that meaning."""
    services.ingest.overrides[("POST", "/v1/graph/labels/popular")] = ServiceError(
        "install the extra", status=503, service="rag-ingest")

    assert client.post("/api/graph/labels/popular").status_code == 503


def test_a_bad_graph_request_is_carried_through(client, services) -> None:
    services.ingest.overrides[("POST", "/v1/graph/subgraph")] = ServiceError(
        "label must not be empty", status=422, service="rag-ingest",
        detail="label must not be empty")

    response = client.post("/api/graph/subgraph", params={"label": "A"})

    assert response.status_code == 422


def _last(services, path: str) -> tuple:
    calls = [call for call in services.ingest.calls if call[1] == path]
    assert calls, f"no call to {path}"
    return calls[-1]


def test_a_graph_read_outlives_a_cold_engine_start() -> None:
    """The graph ceiling must cover the first call after `rag-ingest` starts.

    That call also constructs the engine (LightRAG init, an embedding-dimension
    probe, Milvus/Neo4j connections), measured at ~30s here. With a 30s ceiling
    it returned 504 before the engine existed, so the graph page's first load
    never worked. This pins the budget above that cost and still bounded.
    """
    from rag_workbench.api.routes import graph as graph_routes

    assert graph_routes._GRAPH_TIMEOUT >= 90, (
        "a cold engine start took ~30s; the ceiling must leave room for it")
    assert graph_routes._GRAPH_TIMEOUT < 30 * 60, (
        "it must stay well below the ingest path's SERVICE_CALL_TIMEOUT")


def test_the_workspace_is_forwarded_only_when_named(client, services) -> None:
    """An empty workspace must not appear in the forwarded body at all.

    The ingest service treats a missing `workspace` as "the deployment's own",
    which is what an unset picker means. Sending `workspace: null` instead would
    make the service's own defaulting the only thing standing between a UI bug
    and a read of the wrong namespace.
    """
    services.ingest.overrides[("POST", "/v1/graph/subgraph")] = {
        "label": "A", "nodes": [], "edges": []}

    client.post("/api/graph/subgraph",
                params={"label": "A", "max_depth": 2, "max_nodes": 50})
    assert "workspace" not in json_body(_last(services, "/v1/graph/subgraph"))

    client.post("/api/graph/subgraph",
                params={"label": "A", "max_depth": 2, "max_nodes": 50,
                        "workspace": "lightrag"})
    assert json_body(_last(services, "/v1/graph/subgraph"))["workspace"] == "lightrag"


def test_the_workspaces_listing_is_forwarded(client, services) -> None:
    services.ingest.overrides[("GET", "/v1/graph/workspaces")] = {
        "workspaces": ["base", "lightrag"], "default": "base", "counts": {}}

    assert client.get("/api/graph/workspaces").json()["workspaces"] == [
        "base", "lightrag"]
    assert "/v1/graph/workspaces" in services.ingest.paths("GET")
