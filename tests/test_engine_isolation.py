"""Engine isolation: a document belongs to exactly one engine's storage.

Choosing `lightrag` must not write the workbench Milvus collection or the
workbench bucket, and choosing `native` must not touch LightRAG at all. These
pin the mapping and the ingest branches; LightRAG itself is stubbed.
"""
from __future__ import annotations

import pytest

from types import SimpleNamespace

import pytest

from rag_workbench.services import documents, engines, lightrag_ingest


DOCUMENT = {"source": {"converter": "test"}, "metadata": {"page_count": 1},
            "pages": [{"page_idx": 0, "blocks": [{"type": "text", "text": "Body."}]}],
            "markdown": "Body."}


class RecordingConnection:
    """A `connection()` stand-in that records executed statements."""

    statements: list[tuple] = []

    def __enter__(self):
        def execute(sql, params=()):
            RecordingConnection.statements.append((sql, params))
            return SimpleNamespace(fetchone=lambda: None, fetchall=lambda: [])
        return SimpleNamespace(execute=execute)

    def __exit__(self, *exc):
        return False


@pytest.fixture()
def record_db(monkeypatch):
    RecordingConnection.statements = []
    monkeypatch.setattr(documents, "connection", lambda: RecordingConnection())
    return RecordingConnection.statements


@pytest.fixture()
def native_stubs(monkeypatch):
    """Stubs for the native Milvus/embedding path; record what was called."""
    calls: dict[str, list] = {"put_file": [], "insert_chunks": [], "embed": []}
    monkeypatch.setattr(documents, "put_file",
                        lambda *a, **k: calls["put_file"].append(a))
    monkeypatch.setattr(documents, "ensure_collection", lambda *a, **k: False)
    monkeypatch.setattr(documents, "insert_chunks", lambda *a, **k: calls["insert_chunks"].append(a) or 2)
    import rag_workbench.core.model_registry as registry_module
    monkeypatch.setattr(registry_module.registry, "embed",
                        lambda texts, model=None: calls["embed"].append(texts) or [[0.1, 0.2] for _ in texts])
    import rag_workbench.core.settings_store as store_module
    monkeypatch.setattr(store_module, "milvus_client",
                        lambda: SimpleNamespace(load_collection=lambda *a, **k: None))
    return calls


@pytest.fixture()
def lightrag_stubs(monkeypatch, tmp_path):
    """Stand in for `rag-ingest`, which owns the engine.

    The control plane no longer calls LightRAG: it stages the text and posts to
    the service. What a caller can verify here is the request it sends and the
    staging it leaves behind — the index write happens in the service, whose own
    suite pins it.
    """
    from rag_workbench.shared import staging

    class FakeSettings:
        staging_dir = str(tmp_path / "staging")

    monkeypatch.setattr(staging, "settings", FakeSettings)
    calls: list[dict] = []

    class FakeClient:
        def request(self, method, path, **kw):
            calls.append({"method": method, "path": path, **kw})
            if method == "POST" and path == "/v1/index/text":
                payload = kw.get("json") or {}
                return {"chunks": 3, "collection": "ws_chunks_m_3d",
                        "doc_id": payload.get("doc_id")}
            return {}

    monkeypatch.setattr(
        "rag_workbench.services.documents.ingest_client", lambda: FakeClient(),
        raising=False)
    import rag_workbench.proxy.client as proxy_client
    monkeypatch.setattr(proxy_client, "ingest_client", lambda: FakeClient())

    def boom(*_a, **_k):
        raise AssertionError("the control plane must not index LightRAG in-process")

    monkeypatch.setattr(lightrag_ingest, "index_document_lightrag", boom)
    return calls


# ------------------------------------------------------------ name mapping
def test_native_engine_uses_the_workbench_stores(monkeypatch) -> None:
    monkeypatch.setattr(engines, "settings",
                        SimpleNamespace(minio_bucket="bucket1", collection="native_coll",
                                        lightrag_minio_bucket="bucket2",
                                        lightrag_workspace="ws", embedding_model="m",
                                        embedding_dimension=3))

    assert engines.minio_bucket("native") == "bucket1"
    assert engines.collection_name("native") == "native_coll"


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


def test_a_legacy_row_without_engine_is_native() -> None:
    assert engines.document_engine({"id": "d1"}) == "native"
    assert engines.document_engine({"engine": ""}) == "native"
    assert engines.document_engine({"engine": "lightrag"}) == "lightrag"


def test_a_bad_workspace_is_rejected(monkeypatch) -> None:
    monkeypatch.setattr(engines, "settings",
                        SimpleNamespace(lightrag_workspace="../escape"))
    with pytest.raises(engines.EngineError, match="path component"):
        engines.lightrag_workspace()


# ------------------------------------------------------------ native branch
def test_native_ingest_never_touches_lightrag(native_stubs, lightrag_stubs, record_db) -> None:
    result = documents.ingest_document(
        doc_id="doc1", filename="a.txt", path="/tmp/a.txt", raw=b"body",
        content_type="text/plain", document=DOCUMENT,
        chunk_size=200, chunk_overlap=0, engine="native")

    assert result["engine"] == "native"
    assert lightrag_stubs == []
    assert native_stubs["insert_chunks"], "native must write its own vectors"


# ---------------------------------------------------------- lightrag branch
def test_lightrag_ingest_writes_only_lightrag_stores(native_stubs, lightrag_stubs, record_db) -> None:
    result = documents.ingest_document(
        doc_id="doc1", filename="a.txt", path="/tmp/a.txt", raw=b"body",
        content_type="text/plain", document=DOCUMENT,
        chunk_size=200, chunk_overlap=0, engine="lightrag")

    assert result["engine"] == "lightrag"
    # The write went to `rag-ingest`, addressed by the document id.
    writes = [call for call in lightrag_stubs
              if call["method"] == "POST" and call["path"] == "/v1/index/text"]
    assert len(writes) == 1
    assert writes[0]["json"]["doc_id"] == "doc1"
    assert writes[0]["json"]["filename"] == "a.txt"
    # The chunk limits are token counts for this engine, not characters, and
    # they travel in the staged manifest the service reads them from.
    from rag_workbench.shared import staging
    manifest = staging.load_manifest("doc1")
    assert manifest["chunk_size"] == 200
    assert manifest["chunk_overlap"] == 0
    # No native embedding or chunk write happened: the engines are exclusive.
    assert native_stubs["embed"] == []
    assert native_stubs["insert_chunks"] == []
    # The original goes to the LightRAG bucket, not the native one.
    bucket = native_stubs["put_file"][0][3]
    assert bucket == engines.minio_bucket("lightrag")


def test_lightrag_ingest_records_engine_and_bucket(native_stubs, lightrag_stubs, record_db) -> None:
    documents.ingest_document(
        doc_id="doc1", filename="a.txt", path="/tmp/a.txt", raw=b"body",
        content_type="text/plain", document=DOCUMENT,
        chunk_size=200, chunk_overlap=0, engine="lightrag")

    update = next(sql for sql, _ in record_db if sql.startswith("UPDATE documents"))
    assert "engine=?" in update and "bucket=?" in update


def test_a_lightrag_failure_marks_the_document_failed(native_stubs, monkeypatch,
                                                      record_db, tmp_path) -> None:
    """A service that fails must leave the row `error` with its reason.

    The index is written by `rag-ingest`; when it answers 502 the original is
    already durable in the LightRAG bucket, so the row records the failure
    instead of pretending the document is indexed.
    """
    from rag_workbench.proxy.client import ServiceError
    from rag_workbench.shared import staging

    class FakeSettings:
        staging_dir = str(tmp_path / "staging")

    monkeypatch.setattr(staging, "settings", FakeSettings)

    class Failing:
        def request(self, method, path, **kw):
            raise ServiceError("LLM down", status=502, service="rag-ingest")

    import rag_workbench.proxy.client as proxy_client
    monkeypatch.setattr(proxy_client, "ingest_client", lambda: Failing())

    with pytest.raises(ServiceError, match="LLM down"):
        documents.ingest_document(
            doc_id="doc1", filename="a.txt", path="/tmp/a.txt", raw=b"body",
            content_type="text/plain", document=DOCUMENT,
            chunk_size=200, chunk_overlap=0, engine="lightrag")

    error_update = next(params for sql, params in record_db
                        if sql.startswith("UPDATE documents") and "status='error'" in sql)
    assert "LLM down" in error_update[1]


def test_choosing_lightrag_without_the_package_fails_loudly(monkeypatch) -> None:
    monkeypatch.setattr(lightrag_ingest, "is_lightrag_available", lambda: False)
    with pytest.raises(lightrag_ingest.LightRAGIngestError, match="LightRAG is not available"):
        lightrag_ingest.require_lightrag()


# ---------------------------------------------------------- ingest defaults
def test_ingest_stores_the_engine_on_a_new_row(native_stubs, lightrag_stubs, record_db, monkeypatch) -> None:
    monkeypatch.setattr(documents, "ingest_document",
                        lambda **kwargs: {"id": kwargs["doc_id"], "engine": kwargs["engine"]})

    documents.ingest("/tmp/a.txt", "a.txt", b"body", "text/plain",
                     chunk_size=200, chunk_overlap=0, engine="lightrag")

    insert = next(params for sql, params in record_db if sql.startswith("INSERT INTO documents"))
    assert "lightrag" in insert
    assert engines.minio_bucket("lightrag") in insert


def test_lightrag_ingest_fills_unset_limits_with_token_defaults(
        native_stubs, lightrag_stubs, record_db, monkeypatch) -> None:
    """No chunk fields on a LightRAG upload means LightRAG's token defaults,
    never the workbench's character defaults."""
    monkeypatch.setattr(documents, "settings",
                        SimpleNamespace(default_engine="native",
                                        chunk_size=900, chunk_overlap=120,
                                        lightrag_chunk_token_size=1200,
                                        lightrag_chunk_overlap_token_size=100,
                                        embedding_model="m", embedding_dimension=0,
                                        minio_bucket="bucket1",
                                        lightrag_minio_bucket="bucket2",
                                        lightrag_workspace="ws", collection="native_coll",
                                        upload_dir="/tmp"))
    monkeypatch.setattr(documents, "ingest_document", lambda **kw: {"id": kw["doc_id"],
                                                                   "engine": kw["engine"]})
    monkeypatch.setattr(engines, "settings", documents.settings)

    documents.ingest("/tmp/a.txt", "a.txt", b"body", "text/plain", engine="lightrag")

    insert = next(params for sql, params in record_db if sql.startswith("INSERT INTO documents"))
    # INSERT order: id,name,object_key,sha256,status,created_at,chunk_size,chunk_overlap,...
    assert insert[6] == 1200 and insert[7] == 100


def test_a_ready_document_of_the_other_engine_is_not_a_duplicate(
        native_stubs, lightrag_stubs, record_db, monkeypatch) -> None:
    """Same file, different engine = a second index, not a skip."""
    class ExistingRow(RecordingConnection):
        def __enter__(self):
            def execute(sql, params=()):
                RecordingConnection.statements.append((sql, params))
                row = {"id": "old", "name": "a.txt", "status": "ready", "chunks": 1,
                       "chunk_size": 200, "chunk_overlap": 0, "object_key": "k",
                       "engine": "native", "bucket": "bucket1"}
                return SimpleNamespace(fetchone=lambda: row, fetchall=lambda: [])
            return SimpleNamespace(execute=execute)

    monkeypatch.setattr(documents, "connection", lambda: ExistingRow())
    monkeypatch.setattr(documents, "ingest_document",
                        lambda **kwargs: {"id": kwargs["doc_id"], "engine": kwargs["engine"]})

    result = documents.ingest("/tmp/a.txt", "a.txt", b"body", "text/plain",
                              chunk_size=200, chunk_overlap=0, engine="lightrag")

    assert "duplicate" not in result


# ------------------------------------------------- LightRAG chunker override
def test_lightrag_chunker_override_is_scoped_and_restored() -> None:
    """A rebuild changes the chunker for one insert, then puts the old one back."""
    from rag_workbench.services.lightrag_engine import LightRAGEngine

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
    from rag_workbench.services.lightrag_engine import LightRAGEngine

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
    import rag_workbench.core.object_store as facade
    from rag_workbench import runtime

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
    import rag_workbench.core.object_store as facade
    from rag_workbench import runtime
    from rag_workbench.config import settings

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
    from rag_workbench.services import lightrag_engine

    def boom(*_a, **_k):
        raise AssertionError("the control plane must not construct an engine")

    monkeypatch.setattr(lightrag_engine.LightRAGEngine, "__init__", boom)

    from rag_workbench.api import runtime
    runtime.shutdown()  # this process owns no engine; `rag-ingest` holds them


def test_reads_reach_the_engine_through_rag_ingest(monkeypatch) -> None:
    """`rag-ingest` owns the engine; this process must not build one to read.

    Chat and the graph page used to call `lightrag_engine.get_engine()` here,
    which builds a second instance with its own working directory and storage
    connections — the very split the engine cache exists to prevent. They now
    proxy to the service that owns it.
    """
    from rag_workbench.api.routes import chat as chat_routes
    from rag_workbench.api.routes import graph as graph_routes
    from rag_workbench.proxy import client as proxy_client
    from rag_workbench.services import lightrag_engine

    def boom(*_a, **_k):
        raise AssertionError("the control plane must not build an engine to read")

    monkeypatch.setattr(lightrag_engine, "get_engine", boom)
    monkeypatch.setattr(lightrag_engine.LightRAGEngine, "__init__", boom)

    seen: list[tuple[str, str]] = []

    class Fake:
        def request(self, method, path, **kw):
            seen.append((method, path))
            if path.endswith("/graph/labels/popular"):
                return {"labels": ["A"]}
            if path.endswith("/graph/subgraph"):
                return {"label": "*", "nodes": [], "edges": [], "truncated": False}
            if path.endswith("/graph/status"):
                return {"started": False, "chat_model": "m", "embedding_model": "e",
                        "embedding_dim": 8, "vector_storage": "default",
                        "graph_storage": "default", "collections": {}}
            return {"answer": "ok", "sources": [], "entities": [],
                    "model": "m", "engine": "lightrag"}

    for module in (chat_routes, graph_routes):
        if hasattr(module, "ingest_client"):
            monkeypatch.setattr(module, "ingest_client", lambda: Fake())
    monkeypatch.setattr(proxy_client, "ingest_client", lambda: Fake())
    monkeypatch.setattr(chat_routes, "validate_model_selection", lambda *a: None)

    from fastapi.testclient import TestClient
    from rag_workbench.api.app import app

    client = TestClient(app)
    assert client.post("/api/graph/labels/popular").json() == {"labels": ["A"]}
    assert client.post("/api/graph/subgraph", params={"label": "*"}).status_code == 200
    assert client.post("/api/chat", json={"message": "hi", "engine": "lightrag"}
                       ).status_code == 200
    assert client.post("/api/lightrag/status").status_code == 200

    assert ("POST", "/v1/graph/labels/popular") in seen
    assert any(path == "/v1/graph/subgraph" for _m, path in seen)
    assert any(path == "/v1/query" for _m, path in seen)
