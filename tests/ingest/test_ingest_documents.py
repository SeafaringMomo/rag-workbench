"""The ingest service's pick list, its re-entry guard and its outage safety.

`/v1/documents` is what the ingest page offers: a document that is staged and
not written yet. Two things must never appear there -- a document this service
already indexed (`documents.status='ready'`) and one it is working on right now
(a `running`/`queued` job item) -- because the native strategy writes with
`insert_chunks(replace=False)`, so a second write of the same document
duplicates its chunks instead of replacing them. `POST /v1/jobs` refuses the
second submission with a 409 that names the id rather than silently queueing it.

The service's own ledger and staging root are temp directories here; the
control plane is not involved at all (the ingest page calls this service
directly).
"""
from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

from rag_core import ledger
from rag_core.shared import staging
from rag_core.shared.chunks import Chunk


@pytest.fixture()
def client(tmp_path, monkeypatch):
    """The ingest app against a temp ledger and a temp staging root."""

    class FakeSettings:
        staging_dir = str(tmp_path / "staging")
        upload_dir = str(tmp_path / "uploads")
        ingest_ledger_path = str(tmp_path / "ingest.sqlite3")
        milvus_database = "db"
        lightrag_workspace = ""
        lightrag_minio_bucket = ""
        embedding_dimension = 0

    os.makedirs(FakeSettings.staging_dir, exist_ok=True)
    os.makedirs(FakeSettings.upload_dir, exist_ok=True)

    import rag_ingest.app as ingest_app
    from rag_ingest import routes as ingest_routes

    monkeypatch.setattr(ingest_app, "settings", FakeSettings)
    monkeypatch.setattr(ingest_routes, "settings", FakeSettings, raising=False)
    # `staging` resolves its root from its module-level settings; without this
    # the test would read the developer's real `data/staging`.
    monkeypatch.setattr(staging, "settings", FakeSettings)
    ledger.configure(FakeSettings.ingest_ledger_path)
    ledger.init_db()
    with TestClient(ingest_app.app) as test_client:
        yield test_client


@pytest.fixture()
def staged(client):
    """A real staged chunk set under the temp staging root."""
    chunks = [Chunk(index=0, content="第一片"), Chunk(index=1, content="第二片")]
    manifest = {"filename": "a.md", "chunker": "fixed",
                "parse_engine": "local", "chunk_count": len(chunks),
                "created_at": "2026-01-01T00:00:00+00:00"}
    staging.save_chunkset(doc_id="d-staged", chunks=chunks,
                          text="第一片\n第二片", manifest=manifest)
    return {"id": "d-staged"}


def test_a_staged_document_is_listed(client, staged) -> None:
    body = client.get("/v1/documents").json()

    rows = {row["id"]: row for row in body["documents"]}
    assert staged["id"] in rows
    assert body["total"] == 1
    row = rows[staged["id"]]
    assert row["name"] == "a.md"
    assert row["chunks"] == 2
    assert row["staged"] is True
    assert row["chunker"] == "fixed"
    assert row["created_at"] == "2026-01-01T00:00:00+00:00"


def test_an_indexed_document_is_not_offered_again(client, staged) -> None:
    """The ingest ledger's own `ready` row is what marks it written."""
    from rag_core.usage_store import connection

    with connection() as db:
        db.execute("INSERT INTO documents(id,name,status,sha256,created_at)"
                   " VALUES(?,'a.md','ready','x','t')", (staged["id"],))

    body = client.get("/v1/documents").json()

    assert staged["id"] not in {row["id"] for row in body["documents"]}


def test_staged_documents_exclude_ones_in_flight(client, staged, monkeypatch) -> None:
    from rag_ingest import routes

    monkeypatch.setattr(routes, "_in_flight", lambda: {staged["id"]})

    body = client.get("/v1/documents").json()

    assert staged["id"] not in {row["id"] for row in body["documents"]}


def test_submitting_an_in_flight_document_is_409(client, staged, monkeypatch) -> None:
    from rag_ingest import routes

    monkeypatch.setattr(routes, "_in_flight", lambda: {staged["id"]})

    response = client.post("/v1/jobs", json={
        "doc_ids": [staged["id"]], "targets": {"milvus": True}})

    assert response.status_code == 409
    assert staged["id"] in response.json()["detail"]


def test_a_document_that_is_not_in_flight_may_be_submitted(
        client, staged, monkeypatch) -> None:
    """The guard must not refuse work it has never started."""
    from rag_ingest import jobs as ingest_jobs
    from rag_ingest import routes

    monkeypatch.setattr(routes, "_in_flight", lambda: set())
    monkeypatch.setattr(ingest_jobs, "run_ingest_job", lambda **kwargs: None)

    response = client.post("/v1/jobs", json={
        "doc_ids": [staged["id"]], "targets": {"milvus": True}})

    assert response.status_code == 200
    assert response.json()["job_id"].startswith("in_")


def test_in_flight_reads_this_services_running_job_items(client) -> None:
    from rag_core.usage_store import (add_job_item, create_job, update_job)
    from rag_ingest import routes

    create_job("in_running", "ingest", {})
    add_job_item("in_running", "d-running")
    update_job("in_running", status="running")
    create_job("in_done", "ingest", {})
    add_job_item("in_done", "d-done")
    update_job("in_done", status="completed")

    assert routes._in_flight() == {"d-running"}


def test_a_state_callback_that_raises_does_not_fail_the_ingest(
        client, monkeypatch) -> None:
    """The control plane being down must not turn a finished write into a failure.

    `report_state` is best effort: the document is already written, and a
    callback that raises would mark a successful ingest failed (or, worse, abort
    the rest of the batch).
    """
    import rag_ingest.jobs as ingest_jobs

    class Down:
        def request(self, *_args, **_kwargs):
            raise RuntimeError("connection refused")

    monkeypatch.setattr(ingest_jobs, "control_client", lambda: Down())

    ingest_jobs.report_state("d1", job_id="j1", status="ready")  # must not raise


# ------------------------------------------------------ target availability
# Ported from the control plane's `/api/ingest/targets` tests: the probing moved
# into this service because it is the process that holds the storage connections.
def test_the_target_report_names_the_resolved_collection(client, monkeypatch) -> None:
    from rag_core import engines
    from rag_ingest import routes

    monkeypatch.setattr(routes, "_milvus_client", lambda: None)
    monkeypatch.setattr(engines, "lightrag_workspace", lambda: "ws")
    monkeypatch.setattr(engines, "lightrag_collection", lambda *a, **k: "ws_chunks")

    body = client.get("/v1/targets").json()

    assert body["milvus"]["workspace"] == "ws"
    assert body["milvus"]["collection"].startswith("ws_chunks")
    assert "profiles" in body


def test_the_target_report_surfaces_a_bucket_not_created_yet(
        client, monkeypatch) -> None:
    """A first write creates the bucket, so the report says so instead of failing."""
    from types import SimpleNamespace

    from rag_storage import runtime as runtime_module
    from rag_storage.ports.errors import UpstreamError
    from rag_ingest import routes

    monkeypatch.setattr(routes, "_milvus_client", lambda: None)

    class MissingBucket:
        def list(self, bucket, prefix="", limit=200):
            raise UpstreamError("not_found: no such bucket", status=404)

    monkeypatch.setattr(runtime_module, "runtime", lambda: SimpleNamespace(
        objects=lambda: MissingBucket(), vectors=lambda: None,
        graphs=lambda: None, kv=lambda: None))

    body = client.get("/v1/targets").json()

    assert body["minio"]["available"] is True
    assert body["minio"]["bucket_ready"] is False


def test_the_target_report_marks_an_unreachable_backend(client, monkeypatch) -> None:
    """A backend that refuses the probe is unavailable, not merely unready."""
    from types import SimpleNamespace

    from rag_storage import runtime as runtime_module
    from rag_ingest import routes

    monkeypatch.setattr(routes, "_milvus_client", lambda: None)

    class Down:
        def list(self, bucket, prefix="", limit=200):
            raise ConnectionError("connection refused")

    monkeypatch.setattr(runtime_module, "runtime", lambda: SimpleNamespace(
        objects=lambda: Down(), vectors=lambda: None,
        graphs=lambda: None, kv=lambda: None))

    body = client.get("/v1/targets").json()

    assert body["minio"]["available"] is False
    assert "connection refused" in body["minio"]["error"]


# ------------------------------------------------------------- target checks
def test_an_empty_target_set_is_refused(client) -> None:
    response = client.post("/v1/jobs", json={
        "doc_ids": ["d1"],
        "targets": {"minio": False, "milvus": False, "neo4j": False}})

    assert response.status_code == 422
    assert "至少选择一个" in response.json()["detail"]


# --------------------------------------------------- native query uses the setting
def test_native_query_honours_the_saved_chat_model(client, monkeypatch) -> None:
    """The native answer uses this service's `ingest-model`, not the .env default.

    `/v1/query`'s native branch ran `chat.answer` without naming a model, so the
    answer would use the deployment's `CHAT_MODEL` while the response reported
    the saved one. Both must be the saved value (D9).
    """
    from rag_ingest import chat

    client.put("/v1/settings/ingest-model",
               json={"values": {"chat_model": "m-native"}})
    seen: dict = {}
    monkeypatch.setattr(chat, "answer",
                        lambda message, **kw: seen.update(kw) or {
                            "answer": "ok", "sources": []})

    body = client.post("/v1/query", json={"message": "hi"}).json()

    assert body["model"] == "m-native"
    assert seen["chat_model"] == "m-native"


# ------------------------------------------------------- query error contract
def test_a_model_mismatch_is_a_409_not_an_unhandled_500(client, monkeypatch) -> None:
    """`chat.retrieve` refuses a collection built with another model.

    That refusal used to escape as an unhandled `ValueError` → HTTP 500, which
    the chat page rendered as a generic "server error". A 409 names the conflict
    so the control plane's `/api/chat` forward can carry the sentence through.
    """
    from rag_ingest import chat

    def mismatch(*_a, **_k):
        raise ValueError("collection was built with bge-m3")

    monkeypatch.setattr(chat, "answer", mismatch)

    response = client.post("/v1/query", json={"message": "hi"})

    assert response.status_code == 409
    assert "bge-m3" in response.json()["detail"]


def test_a_native_query_is_recorded_in_the_chat_domain(client, monkeypatch) -> None:
    """The chat process is the ingest service now, so its call is a chat cost.

    Without the scope the row would land in `other`, and the usage page's chat
    row would stay empty however much was asked.
    """
    from rag_core import usage_store
    from rag_ingest import chat

    def answer(message, **kw):
        # A model call inside the request; its domain must be `chat`.
        usage_store.record_usage("recorded-model", "rag_chat", input_tokens=1,
                                 output_tokens=1)
        return {"answer": "ok", "sources": []}

    monkeypatch.setattr(chat, "answer", answer)

    client.post("/v1/query", json={"message": "hi"})

    with usage_store.connection() as db:
        domains = {row["domain"] for row in db.execute(
            "SELECT DISTINCT domain FROM usage")}
    assert domains == {"chat"}
