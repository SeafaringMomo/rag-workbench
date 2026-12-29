"""Lifecycle tests for the LightRAG engine wrapper.

LightRAG itself is stubbed: what is under test is the synchronous facade — the
dedicated loop thread, idempotent start/stop, and the guard against driving it
from its own loop.
"""
from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from rag_core.config import settings
from rag_ingest.lightrag import engine as lightrag_engine


class FakeRAG:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.events: list[str] = []
        self.loop_threads: set[int] = set()

    async def initialize_storages(self):
        self.events.append("init")
        self.loop_threads.add(threading.get_ident())

    async def finalize_storages(self):
        self.events.append("finalize")

    async def ainsert(self, content, *, ids=None, file_paths=None):
        self.events.append("insert")
        await asyncio.sleep(0)
        return {"content": content, "ids": ids, "file_paths": file_paths}

    async def aquery(self, question, param=None):
        self.events.append("query")
        await asyncio.sleep(0)
        return f"answer to {question}"


@pytest.fixture()
def fake_lightrag(monkeypatch, tmp_path):
    from lightrag import QueryParam

    created: list[FakeRAG] = []

    class FakeLightRAG:
        def __init__(self, **kwargs):
            self._rag = FakeRAG(**kwargs)
            created.append(self._rag)
            self.__dict__.update(_rag=self._rag)

        def __getattr__(self, name):
            return getattr(self._rag, name)

    monkeypatch.setattr("lightrag.LightRAG", FakeLightRAG, raising=False)
    monkeypatch.setattr(lightrag_engine, "build_binding", lambda: _binding())
    return created, FakeLightRAG, QueryParam


def _binding():
    return SimpleNamespace(llm_model_func=lambda *a, **k: "x",
                           embedding_func=object(), chat_model="chat-x",
                           embedding_model="embed-x", embedding_dim=8)


def test_start_is_idempotent_and_stop_finalizes(fake_lightrag, tmp_path) -> None:
    created, _, _ = fake_lightrag
    engine = lightrag_engine.LightRAGEngine(working_dir=tmp_path)
    engine.start()
    engine.start()
    assert len(created) == 1
    assert created[0].events == ["init"]
    engine.stop()
    assert created[0].events == ["init", "finalize"]


def test_calls_run_on_the_dedicated_loop_not_the_caller(fake_lightrag, tmp_path) -> None:
    created, _, _ = fake_lightrag
    engine = lightrag_engine.LightRAGEngine(working_dir=tmp_path)
    try:
        result = engine.insert("doc", ids=["d1"], file_paths=["a.txt"])
        assert result["ids"] == ["d1"]
        init_thread = next(iter(created[0].loop_threads))
        assert init_thread != threading.get_ident()
        assert engine.query("q?") == "answer to q?"
        assert created[0].events == ["init", "insert", "query"]
    finally:
        engine.stop()


def test_query_disables_rerank_by_default(fake_lightrag, tmp_path, monkeypatch) -> None:
    """The workbench configures no rerank model, so the default must be off."""
    seen: list[object] = []
    _, FakeLightRAG, _ = fake_lightrag

    original_aquery = FakeRAG.aquery

    async def capture(self, question, param=None):
        seen.append(param)
        return await original_aquery(self, question, param)

    monkeypatch.setattr(FakeRAG, "aquery", capture)
    engine = lightrag_engine.LightRAGEngine(working_dir=tmp_path)
    try:
        engine.query("q?")
    finally:
        engine.stop()
    assert seen and seen[0].enable_rerank is False


def test_storage_choice_is_forwarded_to_lightrag(fake_lightrag, tmp_path) -> None:
    created, _, _ = fake_lightrag
    engine = lightrag_engine.LightRAGEngine(
        working_dir=tmp_path, vector_storage="MilvusVectorDBStorage",
        vector_storage_kwargs={"cosine_better_than_threshold": 0.3},
        graph_storage="Neo4JStorage",
        graph_storage_kwargs={"connection_timeout": 15})
    try:
        engine.start()
        kwargs = created[0].kwargs
        assert kwargs["vector_storage"] == "MilvusVectorDBStorage"
        assert kwargs["vector_db_storage_cls_kwargs"] == {"cosine_better_than_threshold": 0.3}
        assert kwargs["graph_storage"] == "Neo4JStorage"
        assert kwargs["graph_storage_cls_kwargs"] == {"connection_timeout": 15}
        assert engine.status()["graph_storage"] == "Neo4JStorage"
    finally:
        engine.stop()


def test_graph_storage_defaults_to_lightrag_choice(fake_lightrag, tmp_path, monkeypatch) -> None:
    """An unset graph backend must be left out entirely, not passed as empty."""
    created, _, _ = fake_lightrag
    # `Settings` is a frozen dataclass, so swap the whole object.
    monkeypatch.setattr(lightrag_engine, "settings",
                        SimpleNamespace(lightrag_vector_storage="",
                                        lightrag_graph_storage="",
                                        lightrag_workspace="",
                                        lightrag_chunk_token_size=1200,
                                        lightrag_chunk_overlap_token_size=100))
    engine = lightrag_engine.LightRAGEngine(working_dir=tmp_path)
    try:
        engine.start()
        assert "graph_storage" not in created[0].kwargs
        assert engine.status()["graph_storage"] == "default"
    finally:
        engine.stop()


def test_driving_from_the_loop_thread_is_refused(fake_lightrag, tmp_path) -> None:
    """Re-entering would deadlock on future.result(); fail fast instead."""
    engine = lightrag_engine.LightRAGEngine(working_dir=tmp_path)
    try:
        engine.start()
        loop, thread = engine._loop, engine._thread
        assert loop is not None and thread is not None

        done = threading.Event()
        errors: list[BaseException] = []

        def drive_from_loop() -> None:
            try:
                engine.query("q?")
            except BaseException as exc:  # noqa: BLE001 - the point is to capture it
                errors.append(exc)
            finally:
                done.set()

        loop.call_soon_threadsafe(drive_from_loop)
        assert done.wait(timeout=5), "the loop never ran the submitted call"
        assert errors and isinstance(errors[0], RuntimeError)
        assert "own loop thread" in str(errors[0])
    finally:
        # The engine owns the loop thread's shutdown; do not join it here.
        engine.stop()


def test_status_reports_configuration(fake_lightrag, tmp_path) -> None:
    engine = lightrag_engine.LightRAGEngine(working_dir=tmp_path, workspace="ws1")
    try:
        engine.start()
        status = engine.status()
        assert status["started"] is True
        assert status["embedding_dim"] == 8
        assert status["workspace"] == "ws1"
        # The engine reports the configuration it was given; with nothing
        # passed it mirrors `.env`, and `default` only when that is empty too.
        assert status["vector_storage"] == (settings.lightrag_vector_storage or "default")
    finally:
        engine.stop()


# --------------------------------------------------------------------- graph
def test_popular_labels_and_search_run_on_the_engine_loop(fake_lightrag, tmp_path,
                                                          monkeypatch) -> None:
    created, _, _ = fake_lightrag
    storage = SimpleNamespace(
        get_popular_labels=lambda limit: _coro(["A", "B"]),
        search_labels=lambda query, limit: _coro(["A"]))
    engine = lightrag_engine.LightRAGEngine(working_dir=tmp_path)
    monkeypatch.setattr(FakeRAG, "chunk_entity_relation_graph", storage, raising=False)
    try:
        assert engine.popular_labels(5) == ["A", "B"]
        assert engine.search_labels("A", 5) == ["A"]
    finally:
        engine.stop()


async def _coro(value):
    return value


def test_graph_returns_the_storage_result(fake_lightrag, tmp_path, monkeypatch) -> None:
    sentinel = SimpleNamespace(nodes=[], edges=[], is_truncated=False)
    seen: list[tuple] = []

    async def get_knowledge_graph(self, node_label, max_depth=3, max_nodes=None):
        seen.append((node_label, max_depth, max_nodes))
        return sentinel

    engine = lightrag_engine.LightRAGEngine(working_dir=tmp_path)
    monkeypatch.setattr(FakeRAG, "get_knowledge_graph", get_knowledge_graph, raising=False)
    try:
        assert engine.graph("E", 2, 50) is sentinel
    finally:
        engine.stop()
    assert seen == [("E", 2, 50)]


def test_answer_with_sources_maps_chunks_and_entities(fake_lightrag, tmp_path,
                                                      monkeypatch) -> None:
    payload = {
        "status": "success",
        "data": {
            "chunks": [{"content": "body", "file_path": "a.txt", "chunk_id": "c1",
                        "reference_id": "1"}],
            "references": [{"reference_id": "1", "file_path": "a.txt"}],
            "entities": [{"entity_name": "E", "entity_type": "ORG",
                          "description": "d", "file_path": "a.txt"}],
        },
        "llm_response": {"content": "the answer", "is_streaming": False},
    }

    async def aquery_llm(self, question, param=None, system_prompt=None, progress_callback=None):
        return payload

    engine = lightrag_engine.LightRAGEngine(working_dir=tmp_path)
    monkeypatch.setattr(FakeRAG, "aquery_llm", aquery_llm, raising=False)
    try:
        result = engine.answer_with_sources("q?", conversation_history=[{"role": "user", "content": "hi"}])
    finally:
        engine.stop()
    assert result["answer"] == "the answer"
    assert result["sources"] == [{"doc_name": "a.txt", "content": "body", "chunk_id": "c1",
                                  "reference_id": "1", "score": None}]
    assert result["entities"][0]["name"] == "E"
