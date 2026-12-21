"""Chunk-only ingest and materialization, with storage faked.

These pin the two-step contract: chunk-only writes a manifest/slices/JSONL and
leaves the row `chunked` without touching a vector store; materialize reads the
stored slices back and indexes them, and never re-parses the original. Both are
stubbed — no Milvus, MinIO or LightRAG instance is involved.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from rag_workbench.services import documents, lightrag_ingest
from rag_workbench.split_plane import chunking, chunksets

DOCUMENT = {
    "source": {"converter": "test"},
    "metadata": {"page_count": 1},
    "pages": [{"page_idx": 0, "blocks": [
        {"type": "title", "text": "小节", "level": 1},
        {"type": "text", "text": "正文内容。" * 60}]}],
    "markdown": "# 小节\n\n" + "正文内容。" * 60,
}


class FakeConnection:
    """Records statements and answers the document lookup with `row`."""

    def __init__(self, row=None):
        self.statements: list[tuple[str, tuple]] = []
        self.row = row

    def __call__(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=()):
        self.statements.append((sql, params))
        row = self.row
        return SimpleNamespace(fetchone=lambda: row, fetchall=lambda: [])

    def updates(self) -> list[tuple[str, tuple]]:
        return [(sql, params) for sql, params in self.statements
                if sql.lstrip().upper().startswith("UPDATE")]


class _RowContext:
    """A context manager standing in for `usage_store.connection`."""

    def __init__(self, row):
        self.row = row

    def __call__(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=()):
        return SimpleNamespace(fetchone=lambda: self.row, fetchall=lambda: [])


@pytest.fixture()
def fake_store(monkeypatch):
    """In-memory object store, keyed by (bucket, key)."""
    objects: dict[tuple[str, str], bytes] = {}

    def put_bytes(data, key, content_type, bucket=None):
        objects[(bucket, key)] = data
        return key

    def get_bytes(key, bucket=None):
        return objects[(bucket, key)]

    def remove_file(key, bucket=None):
        objects.pop((bucket, key), None)

    monkeypatch.setattr(chunksets, "put_bytes", put_bytes)
    monkeypatch.setattr(chunksets, "get_bytes", get_bytes)
    monkeypatch.setattr(chunksets, "remove_file", remove_file)
    return objects


@pytest.fixture()
def fake_settings(monkeypatch):
    values = SimpleNamespace(
        default_engine="native", chunk_size=100, chunk_overlap=10,
        lightrag_chunk_token_size=120, lightrag_chunk_overlap_token_size=10,
        embedding_model="embed-x", embedding_dimension=0,
        minio_bucket="bucket1", minio_lightrag_bucket="bucket2",
        lightrag_minio_bucket="bucket2", lightrag_workspace="ws",
        collection="native_coll")
    monkeypatch.setattr(documents, "settings", values)

    from rag_workbench.services import engines
    monkeypatch.setattr(engines, "settings", values)
    return values


# --------------------------------------------------------------- chunk only
def test_chunk_only_stores_slices_and_leaves_the_row_chunked(
        monkeypatch, fake_store, fake_settings) -> None:
    db = FakeConnection()
    monkeypatch.setattr(documents, "connection", db)
    monkeypatch.setattr(documents, "put_file", lambda *a, **k: a[1])

    result = documents.build_chunk_set(
        doc_id="d1", filename="a.md", path="/tmp/a.md", raw=b"body",
        content_type="text/markdown", document=DOCUMENT,
        chunk_size=100, chunk_overlap=10, engine="native")

    assert result["status"] == "chunked"
    assert result["chunks"] == len(chunking.chunk_document("native", DOCUMENT, 100, 10))
    assert result["chunkset_key"] == "chunksets/d1/"
    # The three artifacts plus the exact chunker input are written.
    names = {key for bucket, key in fake_store if bucket == "bucket1"}
    assert {"chunksets/d1/chunks.jsonl", "chunksets/d1/chunks.md",
            "chunksets/d1/text.txt", "chunksets/d1/manifest.json"} <= names
    manifest = json.loads(fake_store[("bucket1", "chunksets/d1/manifest.json")])
    assert manifest["engine"] == "native"
    assert manifest["chunk_unit"] == "char"
    assert manifest["chunk_count"] == result["chunks"]
    # The row is marked chunked, and no vector column was written.
    update = db.updates()[-1]
    assert "status='chunked'" in update[0]
    assert "chunkset_key=?" in update[0]


def test_chunk_only_never_embeds(monkeypatch, fake_store, fake_settings) -> None:
    monkeypatch.setattr(documents, "connection", FakeConnection())
    monkeypatch.setattr(documents, "put_file", lambda *a, **k: a[1])
    monkeypatch.setattr(documents, "insert_chunks",
                        lambda *a, **k: pytest.fail("chunk-only must not insert vectors"))

    documents.build_chunk_set(doc_id="d1", filename="a.md", path="/tmp/a.md",
                              raw=b"body", content_type="text/markdown",
                              document=DOCUMENT, chunk_size=100, chunk_overlap=10,
                              engine="native")


def test_chunk_only_skips_the_vector_steps_in_the_task(
        monkeypatch, fake_store, fake_settings) -> None:
    monkeypatch.setattr(documents, "connection", FakeConnection())
    monkeypatch.setattr(documents, "put_file", lambda *a, **k: a[1])
    steps: list[tuple[str, str]] = []
    monkeypatch.setattr(documents, "update_ingest_task",
                        lambda task_id, key, status, message="", **kw:
                        steps.append((key, status)))

    documents.build_chunk_set(doc_id="d1", filename="a.md", path="/tmp/a.md",
                              raw=b"body", content_type="text/markdown",
                              document=DOCUMENT, chunk_size=100, chunk_overlap=10,
                              engine="native", task_id="t1")

    assert ("embedding", "skipped") in steps
    assert ("persist", "skipped") in steps
    assert ("split", "completed") in steps


def test_chunk_only_of_a_lightrag_document_uses_the_token_chunker(
        monkeypatch, fake_store, fake_settings) -> None:
    pytest.importorskip("lightrag")
    monkeypatch.setattr(documents, "connection", FakeConnection())
    monkeypatch.setattr(documents, "put_file", lambda *a, **k: a[1])

    result = documents.build_chunk_set(
        doc_id="d1", filename="a.md", path="/tmp/a.md", raw=b"body",
        content_type="text/markdown", document=DOCUMENT,
        chunk_size=100, chunk_overlap=10, engine="lightrag")

    manifest = json.loads(fake_store[("bucket2", "chunksets/d1/manifest.json")])
    assert manifest["chunk_unit"] == "token"
    assert result["chunk_unit"] == "token"
    assert result["bucket"] == "bucket2"


# --------------------------------------------------------------- materialize
def _chunked_row(**overrides):
    row = {"id": "d1", "name": "a.md", "object_key": "documents/d1/a.md",
           "status": "chunked", "chunks": 3, "chunk_size": 100,
           "chunk_overlap": 10, "embedding_model": "embed-x",
           "collection_name": "native_coll", "engine": "native",
           "bucket": "bucket1", "chunkset_key": "chunksets/d1/", "error": None}
    row.update(overrides)
    return row


def test_materialize_indexes_the_stored_slices(monkeypatch, fake_store, fake_settings) -> None:
    db = FakeConnection(_chunked_row())
    monkeypatch.setattr(documents, "connection", db)
    chunks = [chunking.Chunk(index=0, content="甲", page=0, section="S"),
              chunking.Chunk(index=1, content="乙", page=1)]
    chunksets.save_chunkset(doc_id="d1", chunks=chunks, bucket="bucket1",
                            text="甲乙", manifest={"engine": "native"})
    seen: dict = {}

    def fake_insert(doc_id, doc_name, texts, **kwargs):
        seen.update(doc_id=doc_id, texts=texts, kwargs=kwargs)
        return len(texts)

    from rag_workbench.services import embedding
    from rag_workbench.strategies import char_chunk
    monkeypatch.setattr(embedding, "insert_chunks", fake_insert)
    monkeypatch.setattr(embedding, "ensure_collection", lambda *a, **k: False)
    import rag_workbench.core.model_registry as registry_module
    monkeypatch.setattr(registry_module.registry, "embed",
                        lambda texts, model=None: [[0.1, 0.2] for _ in texts])
    import rag_workbench.core.settings_store as store_module
    monkeypatch.setattr(store_module, "milvus_client",
                        lambda: SimpleNamespace(load_collection=lambda *a, **k: None))

    result = documents.materialize_document(doc_id="d1")

    assert result["status"] == "ready"
    assert result["chunks"] == 2
    assert seen["texts"] == ["甲", "乙"]
    # Provenance travels with the slices, not guessed from a fresh parse.
    assert [item["section"] for item in seen["kwargs"]["provenance"]] == ["S", None]
    assert [item["page"] for item in seen["kwargs"]["provenance"]] == [0, 1]
    assert any("status='ready'" in sql for sql, _ in db.updates())


def test_materialize_does_not_reparse_the_original(monkeypatch, fake_store, fake_settings) -> None:
    monkeypatch.setattr(documents, "connection", FakeConnection(_chunked_row()))
    chunksets.save_chunkset(doc_id="d1", chunks=[chunking.Chunk(index=0, content="x")],
                            bucket="bucket1", text="x", manifest={})
    monkeypatch.setattr(documents, "parse_document",
                        lambda *a, **k: pytest.fail("materialize must not parse"))
    from rag_workbench.services import embedding
    monkeypatch.setattr(embedding, "insert_chunks", lambda *a, **k: 1)
    monkeypatch.setattr(embedding, "ensure_collection", lambda *a, **k: False)
    import rag_workbench.core.model_registry as registry_module
    monkeypatch.setattr(registry_module.registry, "embed",
                        lambda texts, model=None: [[0.1, 0.2] for _ in texts])
    import rag_workbench.core.settings_store as store_module
    monkeypatch.setattr(store_module, "milvus_client",
                        lambda: SimpleNamespace(load_collection=lambda *a, **k: None))

    documents.materialize_document(doc_id="d1")


def test_materialize_rejects_a_ready_or_unready_document(monkeypatch, fake_settings) -> None:
    monkeypatch.setattr(documents, "connection", FakeConnection(_chunked_row(status="ready")))
    with pytest.raises(ValueError, match="already indexed"):
        documents.materialize_document(doc_id="d1")

    monkeypatch.setattr(documents, "connection", FakeConnection(_chunked_row(status="processing")))
    with pytest.raises(ValueError, match="not chunked"):
        documents.materialize_document(doc_id="d1")


def test_materialize_requires_a_stored_chunk_set(monkeypatch, fake_settings) -> None:
    monkeypatch.setattr(documents, "connection",
                        FakeConnection(_chunked_row(chunkset_key="")))
    with pytest.raises(ValueError, match="no stored chunk set"):
        documents.materialize_document(doc_id="d1")


def test_materialize_returns_the_row_to_chunked_on_failure(
        monkeypatch, fake_store, fake_settings) -> None:
    db = FakeConnection(_chunked_row())
    monkeypatch.setattr(documents, "connection", db)
    chunksets.save_chunkset(doc_id="d1", chunks=[chunking.Chunk(index=0, content="x")],
                            bucket="bucket1", text="x", manifest={})
    import rag_workbench.core.model_registry as registry_module
    monkeypatch.setattr(registry_module.registry, "embed",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("embed down")))

    with pytest.raises(RuntimeError, match="embed down"):
        documents.materialize_document(doc_id="d1")

    final = db.updates()[-1]
    assert "status='chunked'" in final[0]
    assert "embed down" in final[1][0]


def test_lightrag_materialize_forwards_skip_kg(monkeypatch, fake_store, fake_settings) -> None:
    monkeypatch.setattr(documents, "connection",
                        FakeConnection(_chunked_row(engine="lightrag", bucket="bucket2",
                                                    collection_name="ws_chunks_m_3d",
                                                    chunk_size=120, chunk_overlap=10)))
    chunksets.save_chunkset(doc_id="d1", chunks=[chunking.Chunk(index=0, content="x")],
                            bucket="bucket2", text="x", manifest={})
    monkeypatch.setattr(lightrag_ingest, "require_lightrag", lambda: None)
    seen: dict = {}

    def fake_index(doc_id, filename, document, **kwargs):
        seen.update(doc_id=doc_id, filename=filename, document=document, kwargs=kwargs)
        return {"chunks": 1, "chunk_token_size": 120,
                "chunk_overlap_token_size": 10, "collection": "ws_chunks_m_3d"}

    monkeypatch.setattr(lightrag_ingest, "index_document_lightrag", fake_index)

    documents.materialize_document(doc_id="d1", skip_kg=True)

    assert seen["kwargs"]["skip_kg"] is True
    assert seen["kwargs"]["chunk_token_size"] == 120
    # The stored text is handed back, so the index matches the downloaded slices.
    assert seen["document"]["markdown"] == "x"


def test_the_materialize_route_maps_vectors_onto_skip_kg(monkeypatch) -> None:
    """`mode=vectors` must mean skip_kg=True, not the other way round.

    The route used to pass `mode == "graph"` as `skip_kg`, which inverted the
    choice and paid for a full graph extraction on the "fast" option.
    """
    from fastapi.testclient import TestClient

    from rag_workbench.api.app import app
    from rag_workbench.api.routes import documents as routes

    seen: list[tuple] = []
    monkeypatch.setattr(routes, "materialize_document",
                        lambda **kwargs: seen.append(kwargs) or {"chunks": 1})
    monkeypatch.setattr(routes, "connection", _RowContext(
        {"name": "a.md", "engine": "lightrag", "status": "chunked"}))
    with TestClient(app) as client:
        response = client.post("/api/documents/d1/materialize", json={"mode": "vectors"})

    assert response.status_code == 200
    assert seen and seen[0]["skip_kg"] is True


def test_the_materialize_route_maps_graph_onto_extraction(monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from rag_workbench.api.app import app
    from rag_workbench.api.routes import documents as routes

    seen: list[tuple] = []
    monkeypatch.setattr(routes, "materialize_document",
                        lambda **kwargs: seen.append(kwargs) or {"chunks": 1})
    monkeypatch.setattr(routes, "connection", _RowContext(
        {"name": "a.md", "engine": "lightrag", "status": "chunked"}))
    with TestClient(app) as client:
        response = client.post("/api/documents/d1/materialize", json={"mode": "graph"})

    assert response.status_code == 200
    assert seen and seen[0]["skip_kg"] is False


# ---------------------------------------------------------------- deletion
def test_deleting_a_chunked_document_removes_its_chunk_set(
        monkeypatch, fake_store, fake_settings) -> None:
    db = FakeConnection(_chunked_row())
    monkeypatch.setattr(documents, "connection", db)
    chunksets.save_chunkset(doc_id="d1", chunks=[chunking.Chunk(index=0, content="x")],
                            bucket="bucket1", text="x", manifest={})
    monkeypatch.setattr(documents, "remove_file", lambda *a, **k: None)
    monkeypatch.setattr(documents, "delete_document_vectors", lambda *a, **k: None)

    documents.delete_document("d1")

    assert not any(key.startswith("chunksets/d1/") for bucket, key in fake_store)


# -------------------------------------------------------------- ingest wiring
def test_ingest_in_chunk_mode_never_calls_ingest_document(
        monkeypatch, fake_store, fake_settings) -> None:
    monkeypatch.setattr(documents, "connection", FakeConnection())
    monkeypatch.setattr(documents, "put_file", lambda *a, **k: a[1])
    monkeypatch.setattr(documents, "ingest_document",
                        lambda **kw: pytest.fail("chunk mode must not index"))

    result = documents.ingest("/tmp/a.md", "a.md", b"body", "text/markdown",
                              chunk_size=100, chunk_overlap=10, engine="native",
                              chunk_only=True)

    assert result["status"] == "chunked"


def test_ingest_rejects_a_lightrag_token_limit_below_the_package_floor(
        monkeypatch, fake_settings) -> None:
    monkeypatch.setattr(documents, "connection", FakeConnection())
    with pytest.raises(ValueError, match="at least 64"):
        documents.ingest("/tmp/a.md", "a.md", b"body", "text/markdown",
                         chunk_size=32, chunk_overlap=0, engine="lightrag")


def test_materialize_writes_to_the_documents_collection(monkeypatch, fake_store, fake_settings) -> None:
    """The row's collection wins; the strategy must not fall back to the default.

    A document re-materialized into a named collection that silently went to
    `settings.collection` would be unfindable by the queries that expect it
    there.
    """
    from rag_workbench.services import embedding

    row = _chunked_row()
    row["collection_name"] = "custom_collection"
    db = FakeConnection(row)
    monkeypatch.setattr(documents, "connection", db)
    chunksets.save_chunkset(doc_id="d1", chunks=[chunking.Chunk(index=0, content="x")],
                            bucket="bucket1", text="x", manifest={})
    seen: dict = {}
    monkeypatch.setattr(embedding, "insert_chunks",
                        lambda *a, **k: seen.update(k) or 1)
    monkeypatch.setattr(embedding, "ensure_collection",
                        lambda *a, **k: seen.update(ensure=a) or False)
    import rag_workbench.core.model_registry as registry_module
    monkeypatch.setattr(registry_module.registry, "embed",
                        lambda texts, model=None: [[0.1, 0.2] for _ in texts])
    import rag_workbench.core.settings_store as store_module
    monkeypatch.setattr(store_module, "milvus_client",
                        lambda: SimpleNamespace(load_collection=lambda *a, **k: None))

    documents.materialize_document(doc_id="d1")

    assert seen["collection_name"] == "custom_collection"
