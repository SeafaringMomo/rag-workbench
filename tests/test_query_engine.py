"""Read and write must reach the same LightRAG instance.

The query path used to build its own `LightRAGEngine` under `data/lightrag/`,
while ingest built one under `data/lightrag/<profile>/<db>/<graph_db>/<ws>/`.
The two instances therefore had different working directories and different
`MILVUS_DB_NAME` / workspace values: a successfully ingested document read back
as "no-context". These tests pin the single-source rule.

The pool's `_build` is stubbed here — constructing a real LightRAG instance is
the live check's job, not the contract suite's.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from rag_workbench.services import lightrag_engine
from rag_workbench.ingest_plane import ingest
from rag_workbench.strategies import engine_cache


@pytest.fixture()
def recording_pool(monkeypatch):
    """An EnginePool whose construction records the key instead of starting."""
    pool = ingest.EnginePool()
    built: list[tuple] = []

    def fake_build(key):
        built.append(key)
        return SimpleNamespace(key=key)

    monkeypatch.setattr(pool, "_build", fake_build)
    monkeypatch.setattr(engine_cache, "_cache", pool)
    return built


def test_the_query_engine_comes_from_the_ingest_pool(recording_pool) -> None:
    engine = ingest.query_engine()

    assert recording_pool, "query_engine must construct through the pool"
    assert engine is not None


def test_the_query_key_uses_the_resolved_ingest_targets(recording_pool) -> None:
    """The key must carry the *resolved* database / workspace, not blanks.

    Ingest builds its engine with `targets.resolved_*`; a query key with empty
    values would land on `data/lightrag/full/default/default/base` and read an
    empty index.
    """
    from rag_workbench.config import settings

    ingest.query_engine()

    milvus_database, neo4j_database, workspace, _model = recording_pool[-1]
    targets = ingest.Targets()
    assert milvus_database == targets.resolved_milvus_database
    assert milvus_database, "an empty database would select `default`"
    assert workspace == targets.resolved_workspace
    assert workspace == settings.lightrag_workspace


def test_lightrag_get_engine_is_the_pool_engine(monkeypatch) -> None:
    """Callers of the old singleton-style accessor get the pooled engine."""
    sentinel = object()
    monkeypatch.setattr(ingest, "query_engine", lambda: sentinel)

    assert lightrag_engine.get_engine() is sentinel


def test_shutdown_engine_closes_the_pool(monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(ingest, "shutdown_pool", lambda: calls.append("closed"))

    lightrag_engine.shutdown_engine()

    assert calls == ["closed"]


def test_the_query_engine_uses_the_same_model_pair_as_the_write(recording_pool) -> None:
    """A different pair is a different cache entry, hence a different engine."""
    from rag_workbench.config import settings

    ingest.query_engine()

    _milvus, _neo4j, _workspace, model_pair = recording_pool[-1]
    assert model_pair == (settings.chat_model, settings.embedding_model)
