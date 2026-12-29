"""Engine isolation: a document belongs to exactly one engine's storage.

Choosing `lightrag` must not write the workbench Milvus collection or the
workbench bucket, and choosing `native` must not touch LightRAG at all. These
pin the engine-name mapping (`rag_core.engines`), the one-shot chunker override
on the engine and the object-store facade.

The document-ingest branch tests this file once held (`services/documents.py`)
are gone with the legacy upload path (D3): a document is now written by
`rag_ingest.ingest_document`, whose own suite (`tests/ingest/`) pins the same
exclusivity against a registered strategy.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from rag_core import engines


# ------------------------------------------------------------ name mapping
def test_the_retired_native_engine_maps_onto_lightrag(monkeypatch) -> None:
    """`native` no longer has stores of its own.

    The workbench's character chunker and `MILVUS_COLLECTION` were retired, so a
    caller still sending `native` — an old client, a stored setting — must land
    on LightRAG rather than be refused or reach a collection nothing writes.
    """
    monkeypatch.setattr(engines, "settings",
                        SimpleNamespace(minio_bucket="bucket1", collection="native_coll",
                                        lightrag_minio_bucket="bucket2",
                                        lightrag_workspace="ws", embedding_model="m",
                                        embedding_dimension=3))

    assert engines.normalize_engine("native") == "lightrag"
    assert engines.minio_bucket("native") == "bucket2"
    assert engines.collection_name("native") == "ws_chunks_m_3d"


def test_lightrag_engine_uses_its_own_bucket_and_collection(monkeypatch) -> None:
    monkeypatch.setattr(engines, "settings",
                        SimpleNamespace(minio_bucket="bucket1", collection="native_coll",
                                        lightrag_minio_bucket="bucket2",
                                        lightrag_workspace="ws", embedding_model="m",
                                        embedding_dimension=3))

    assert engines.minio_bucket("lightrag") == "bucket2"
    assert engines.collection_name("lightrag") == "ws_chunks_m_3d"


def test_lightrag_bucket_defaults_to_a_derived_name(monkeypatch) -> None:
    monkeypatch.setattr(engines, "settings",
                        SimpleNamespace(minio_bucket="bucket1", lightrag_minio_bucket=""))
    assert engines.lightrag_bucket() == "bucket1-lightrag"


def test_unknown_engine_is_rejected() -> None:
    with pytest.raises(engines.EngineError):
        engines.normalize_engine("neo4j")


def test_every_document_row_answers_lightrag() -> None:
    """A legacy row saying `native` described a collection that is gone."""
    assert engines.document_engine({"id": "d1"}) == "lightrag"
    assert engines.document_engine({"engine": ""}) == "lightrag"
    assert engines.document_engine({"engine": "native"}) == "lightrag"
    assert engines.document_engine({"engine": "lightrag"}) == "lightrag"


def test_a_bad_workspace_is_rejected(monkeypatch) -> None:
    monkeypatch.setattr(engines, "settings",
                        SimpleNamespace(lightrag_workspace="../escape"))
    with pytest.raises(engines.EngineError, match="path component"):
        engines.lightrag_workspace()


# ------------------------------------------------- LightRAG chunker override
def test_lightrag_chunker_override_is_scoped_and_restored() -> None:
    """A rebuild changes the chunker for one insert, then puts the old one back."""
    from rag_ingest.lightrag.engine import LightRAGEngine

    engine = object.__new__(LightRAGEngine)
    engine._rag = SimpleNamespace(addon_params={
        "chunker": {"chunk_token_size": 1200,
                    "fixed_token": {"chunk_overlap_token_size": 100}}})

    with engine.chunk_limits(300, 30):
        assert engine._rag.addon_params["chunker"]["chunk_token_size"] == 300
        assert engine._rag.addon_params["chunker"]["fixed_token"]["chunk_overlap_token_size"] == 30

    assert engine._rag.addon_params["chunker"]["chunk_token_size"] == 1200
    assert engine._rag.addon_params["chunker"]["fixed_token"]["chunk_overlap_token_size"] == 100


def test_lightrag_chunker_override_is_restored_after_a_failure() -> None:
    from rag_ingest.lightrag.engine import LightRAGEngine

    engine = object.__new__(LightRAGEngine)
    engine._rag = SimpleNamespace(addon_params={
        "chunker": {"chunk_token_size": 1200,
                    "fixed_token": {"chunk_overlap_token_size": 100}}})

    with pytest.raises(RuntimeError):
        with engine.chunk_limits(300, 30):
            raise RuntimeError("boom")

    assert engine._rag.addon_params["chunker"]["chunk_token_size"] == 1200


# ------------------------------------------------------------- object store
def test_object_facade_forwards_the_bucket(monkeypatch) -> None:
    """The bucket argument must reach the port, not be dropped on the floor."""
    import rag_storage.object_store as facade
    from rag_storage import runtime

    seen: dict[str, object] = {}

    class Recorder:
        def put(self, ref, data, content_type):
            seen.update(bucket=ref.bucket, key=ref.key)

        def get(self, ref):
            seen.update(bucket=ref.bucket)
            return b""

        def remove(self, ref):
            seen.update(bucket=ref.bucket)

        def ensure_bucket(self, bucket):
            seen.update(bucket=bucket)

    monkeypatch.setattr(runtime, "runtime",
                        lambda: SimpleNamespace(objects=lambda: Recorder()))

    facade.put_bytes(b"x", "k", "text/plain", "bucket2")
    assert (seen["bucket"], seen["key"]) == ("bucket2", "k")

    facade.remove_file("k", "bucket2")
    assert seen["bucket"] == "bucket2"


def test_the_object_facade_defaults_to_the_configured_bucket(monkeypatch) -> None:
    """A caller that omits the bucket writes to MINIO_BUCKET, not nowhere."""
    import rag_storage.object_store as facade
    from rag_storage import runtime
    from rag_core.config import settings

    seen: dict[str, object] = {}

    class Recorder:
        def put(self, ref, data, content_type):
            seen["bucket"] = ref.bucket

    monkeypatch.setattr(runtime, "runtime",
                        lambda: SimpleNamespace(objects=lambda: Recorder()))

    facade.put_bytes(b"x", "k", "text/plain")

    assert seen["bucket"] == settings.minio_bucket


def test_the_control_plane_builds_no_lightrag_engine(monkeypatch) -> None:
    """After the migration only `rag-ingest` owns an engine.

    Building one here would mean this process holds a working directory and a
    set of storage connections that the service also believes it owns -- the
    split that `SharedNamespaceBackingConflictError` turns into a failed ingest.
    """
    from rag_ingest.lightrag.engine import LightRAGEngine

    def boom(*_a, **_k):
        raise AssertionError("the control plane must not construct an engine")

    monkeypatch.setattr(LightRAGEngine, "__init__", boom)

    from rag_workbench.api import runtime
    runtime.shutdown()  # this process owns no engine; `rag-ingest` holds them
