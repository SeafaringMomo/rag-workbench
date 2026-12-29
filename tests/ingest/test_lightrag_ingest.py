"""LightRAG ingest: engine selection, opt-in by env, and failure containment.

The graph engine is an alternative to the native pipeline, not a second pass
over every upload. These pin the LightRAG-specific wiring; the engine
exclusivity itself is covered by `test_engine_isolation.py`.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from rag_ingest.lightrag import ingest as lightrag_ingest


@pytest.fixture()
def stub_index(monkeypatch) -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []

    def fake_index(doc_id, filename, document, *, progress=None):
        calls.append((doc_id, filename))
        if progress:
            progress("lightrag", "stubbed")
        return {"id": doc_id, "name": filename, "engine": "lightrag", "status": "ready",
                "chunks": 1, "collection": "ws_chunks_m_1d"}

    monkeypatch.setattr(lightrag_ingest, "index_document_lightrag", fake_index)
    monkeypatch.setattr(lightrag_ingest, "is_lightrag_available", lambda: True)
    return calls


@pytest.fixture()
def fixed_chunker():
    """A no-op stand-in for the engine's chunker override context manager."""
    from contextlib import contextmanager

    @contextmanager
    def chunk_limits(_token_size, _overlap):
        yield

    return chunk_limits


def test_missing_package_is_an_error_when_the_engine_is_chosen(monkeypatch) -> None:
    monkeypatch.setattr(lightrag_ingest, "is_lightrag_available", lambda: False)

    with pytest.raises(lightrag_ingest.LightRAGIngestError, match="LightRAG is not available"):
        lightrag_ingest.require_lightrag()


def test_index_reports_lightrag_chunk_count_and_collection(monkeypatch, fixed_chunker) -> None:
    seen: list[dict] = []
    engine = SimpleNamespace(
        insert=lambda text, ids=None, file_paths=None, skip_kg=False,
        prechunked=None: seen.append({"ids": ids, "skip_kg": skip_kg}),
        document_status=lambda doc_id: {"chunks_count": 4},
        collection_names=lambda: {"chunks": "ws_chunks_m_3d",
                                  "entities": "ws_entities_m_3d",
                                  "relationships": "ws_relationships_m_3d"},
        chunk_limits=fixed_chunker,
        binding=SimpleNamespace(embedding_model="m"),
        vector_storage="MilvusVectorDBStorage", workspace="ws")
    monkeypatch.setattr(lightrag_ingest.lightrag_engine, "get_engine", lambda: engine)

    result = lightrag_ingest.index_document_lightrag("doc1", "a.pdf", {"markdown": "x"})

    assert result["engine"] == "lightrag"
    assert result["chunks"] == 4
    assert result["collection"] == "ws_chunks_m_3d"
    assert result["workspace"] == "ws"
    # A plain index builds the graph unless the caller opted out.
    assert seen == [{"ids": ["doc1"], "skip_kg": False}]


def test_skip_kg_is_forwarded_to_the_engine(monkeypatch, fixed_chunker) -> None:
    """Vectors-only materialization must not pay for entity extraction."""
    seen: list[bool] = []
    engine = SimpleNamespace(
        insert=lambda text, ids=None, file_paths=None, skip_kg=False,
        prechunked=None: seen.append(skip_kg),
        document_status=lambda doc_id: {"chunks_count": 2},
        collection_names=lambda: {},
        chunk_limits=fixed_chunker,
        binding=SimpleNamespace(embedding_model="m"), vector_storage="", workspace="")
    monkeypatch.setattr(lightrag_ingest.lightrag_engine, "get_engine", lambda: engine)

    lightrag_ingest.index_document_lightrag("doc1", "a.pdf", {"markdown": "x"},
                                            skip_kg=True)

    assert seen == [True]


def test_a_graph_failure_is_raised_for_the_caller_to_record(monkeypatch, fixed_chunker) -> None:
    engine = SimpleNamespace(
        insert=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("LLM down")),
        chunk_limits=fixed_chunker,
        binding=SimpleNamespace(embedding_model="m"), vector_storage="", workspace="")
    monkeypatch.setattr(lightrag_ingest.lightrag_engine, "get_engine", lambda: engine)

    with pytest.raises(lightrag_ingest.LightRAGIngestError, match="LLM down"):
        lightrag_ingest.index_document_lightrag("doc1", "a.pdf", {"markdown": "x"})


def test_deletion_goes_through_the_engine(monkeypatch) -> None:
    seen: list[str] = []
    engine = SimpleNamespace(delete_document=lambda doc_id: seen.append(doc_id) or {"status": "success"})
    monkeypatch.setattr(lightrag_ingest.lightrag_engine, "get_engine", lambda: engine)

    assert lightrag_ingest.delete_document("doc1")["status"] == "success"
    assert seen == ["doc1"]


def test_a_deletion_failure_is_reported(monkeypatch) -> None:
    engine = SimpleNamespace(
        delete_document=lambda doc_id: (_ for _ in ()).throw(RuntimeError("graph busy")))
    monkeypatch.setattr(lightrag_ingest.lightrag_engine, "get_engine", lambda: engine)

    with pytest.raises(lightrag_ingest.LightRAGIngestError, match="graph busy"):
        lightrag_ingest.delete_document("doc1")
