"""The new HTTP routes: split uploads, ingest planning, settings groups.

These are contract tests with the services stubbed. They pin what the two-page
UI relies on: an upload answers with a job id without blocking, the split
endpoints read the staging area rather than a database, ingest refuses an empty
target set, and a settings write is validated before it is stored.
"""
from __future__ import annotations

import json
import os
from types import SimpleNamespace

from fake_services import use_fake_services

import pytest
from fastapi.testclient import TestClient

from rag_workbench.api.app import app
from rag_workbench.api.routes import ingest as ingest_routes
from rag_workbench.api.routes import settings as settings_routes
from rag_workbench.api.routes import split as split_routes
from rag_workbench.split_plane import chunking
from rag_workbench.shared import staging


@pytest.fixture()
def services(monkeypatch):
    """A stand-in for both services: the control plane calls them for everything."""
    return use_fake_services(monkeypatch)


@pytest.fixture()
def client(tmp_path, monkeypatch, services):
    """A client whose ledger is a temp database, never `data/usage.sqlite3`.

    The routes write real job rows, so without this the test suite would leave
    fabricated jobs in the developer's ledger and the running app would show a
    document that was never uploaded.
    """
    from rag_workbench.core import usage_store
    ledger = SimpleNamespace(database_path=str(tmp_path / "ledger.sqlite3"))
    monkeypatch.setattr(usage_store, "settings", ledger)
    usage_store.init_db()
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture()
def staged_doc(tmp_path, monkeypatch):
    """A staged chunk set under a temporary staging root."""
    class FakeSettings:
        staging_dir = str(tmp_path / "staging")
        max_upload_mb = 10
        upload_dir = str(tmp_path / "uploads")
        qa_max_pairs_per_chunk = 10
        conversion_workers = 1
    import os
    os.makedirs(FakeSettings.upload_dir, exist_ok=True)
    FakeSettings.split_service_url = "http://127.0.0.1:8101"
    FakeSettings.service_call_timeout = 5
    FakeSettings.service_token = ""
    monkeypatch.setattr(staging, "settings", FakeSettings)
    monkeypatch.setattr(split_routes, "settings", FakeSettings)
    monkeypatch.setattr("rag_workbench.proxy.client.settings", FakeSettings)
    chunks = [chunking.Chunk(index=0, content="第一片", page=0, section="一"),
              chunking.Chunk(index=1, content="第二片", page=1)]
    staging.save_chunkset(doc_id="d1", chunks=chunks, text="第一片\n第二片",
                          manifest={"filename": "a.md", "chunker": "fixed"})
    return "d1"


# -------------------------------------------------------------------- split
def test_a_chunk_set_is_served_by_the_split_service(client, staged_doc, services) -> None:
    response = client.get(f"/api/split/documents/{staged_doc}/chunks?offset=0&limit=1")

    assert response.status_code == 200
    assert services.split.paths("GET") == [f"/v1/documents/{staged_doc}/chunks"]
    _, _, kwargs = services.split.calls[-1]
    assert kwargs["params"] == {"offset": 0, "limit": 1}


def test_the_slice_archive_names_the_document(client, staged_doc) -> None:
    """The zip's download name comes from the request, whatever the service says."""
    response = client.get(f"/api/split/documents/{staged_doc}/chunks.zip")

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    assert f"{staged_doc}-chunks.zip" in response.headers["content-disposition"]


def test_a_missing_chunk_set_is_404(client, staged_doc, services) -> None:
    """The service's 404 is the page's 404: a missing set is an answer, not an outage."""
    from rag_workbench.proxy.client import ServiceError

    services.split.overrides[("GET", f"/v1/documents/nope/chunks")] = ServiceError(
        "no chunk set", status=404, service="rag-split")

    assert client.get("/api/split/documents/nope/chunks").status_code == 404


def test_an_unknown_chunker_is_rejected_before_reading_the_file(client) -> None:
    response = client.post("/api/split/jobs",
                           files={"file": ("a.md", b"body", "text/markdown")},
                           data={"chunker": "magic"})

    assert response.status_code == 422


def test_an_unsupported_extension_is_rejected(client) -> None:
    response = client.post("/api/split/jobs",
                           files={"file": ("a.exe", b"body", "application/octet-stream")},
                           data={"chunker": "fixed"})

    assert response.status_code == 415


def test_the_token_floor_is_enforced_at_the_boundary(client) -> None:
    response = client.post("/api/split/jobs",
                           files={"file": ("a.md", b"body", "text/markdown")},
                           data={"chunker": "fixed", "chunk_size": "32",
                                 "chunk_overlap": "0"})

    assert response.status_code == 422


def test_an_upload_is_forwarded_to_the_split_service(client, services) -> None:
    response = client.post("/api/split/jobs",
                           files={"file": ("a.md", b"body", "text/markdown")},
                           data={"chunker": "fixed", "chunk_size": "120",
                                 "chunk_overlap": "10"})

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "queued"
    assert body["job_id"].startswith("sp_")
    posted = [call for call in services.split.calls
              if call[0] == "POST" and call[1] == "/v1/jobs"]
    assert len(posted) == 1
    # The document id the control plane created travels with the upload, so the
    # service does not invent a second identity for the same file.
    assert posted[0][2]["data"]["doc_id"] == body["document_id"]


def test_qa_pairs_are_validated_against_the_ceiling(client) -> None:
    response = client.post("/api/split/jobs",
                           files={"file": ("a.md", b"body", "text/markdown")},
                           data={"chunker": "fixed", "chunk_size": "120",
                                 "chunk_overlap": "10", "qa_pairs": "99"})

    assert response.status_code == 422


def test_a_staged_document_is_deleted_through_the_service(client, staged_doc,
                                                         services) -> None:
    response = client.delete(f"/api/split/documents/{staged_doc}")

    assert response.status_code == 200
    assert f"/v1/documents/{staged_doc}" in services.split.paths("DELETE")


# ------------------------------------------------------------------- ingest
def test_the_pick_list_comes_from_staged_rows_not_the_job_history(
        client, staged_doc, monkeypatch) -> None:
    """The staged files are the source of truth, so a trimmed job list still shows them."""
    rows = [{"id": staged_doc, "name": "a.md", "status": "chunked", "chunks": 2,
             "chunker": "fixed", "parse_engine": "local", "qa_pairs": 0,
             "created_at": "2026-01-01T00:00:00+00:00"},
            {"id": "gone", "name": "b.md", "status": "chunked", "chunks": 1,
             "chunker": "fixed", "parse_engine": "local", "qa_pairs": 0,
             "created_at": "2026-01-01T00:00:00+00:00"}]
    monkeypatch.setattr(ingest_routes, "connection", _row_context_many(rows))

    body = client.get("/api/ingest/documents").json()

    # The row without files on disk is dropped, so the page never offers an
    # uningestable document.
    assert body["total"] == 1
    assert body["documents"][0]["id"] == staged_doc
    assert body["documents"][0]["staged"] is True
def test_ingest_refuses_an_empty_target_set(client, staged_doc) -> None:
    response = client.post("/api/ingest/jobs", json={
        "doc_ids": [staged_doc],
        "targets": {"minio": {"enabled": False}, "milvus": {"enabled": False},
                    "neo4j": {"enabled": False}}})

    assert response.status_code == 422
    assert "至少选择一个" in response.json()["detail"]


def test_ingest_refuses_a_document_without_a_chunk_set(client) -> None:
    response = client.post("/api/ingest/jobs", json={
        "doc_ids": ["missing"],
        "targets": {"milvus": {"enabled": True}}})

    assert response.status_code in {404, 409}


def test_ingest_answers_with_the_resolved_profile(client, staged_doc,
                                                  services, monkeypatch) -> None:
    monkeypatch.setattr(ingest_routes, "connection", _row_context(
        {"id": staged_doc, "name": "a.md", "status": "chunked"}))

    response = client.post("/api/ingest/jobs", json={
        "doc_ids": [staged_doc],
        "targets": {"milvus": {"enabled": True}, "neo4j": {"enabled": False}}})

    assert response.status_code == 200
    body = response.json()
    assert body["profile"] == "vectors"
    assert body["retrievable"] is True
    posted = [call for call in services.ingest.calls
              if call[0] == "POST" and call[1] == "/v1/jobs"]
    assert len(posted) == 1
    assert posted[0][2]["json"]["doc_ids"] == [staged_doc]


def test_the_target_report_names_the_resolved_collection(client, monkeypatch) -> None:
    monkeypatch.setattr(ingest_routes, "_milvus_client", lambda: None)
    from rag_workbench.services import engines
    monkeypatch.setattr(engines, "lightrag_workspace", lambda: "ws")
    monkeypatch.setattr(engines, "lightrag_collection", lambda *a, **k: "ws_chunks")

    body = client.get("/api/ingest/targets").json()

    assert body["milvus"]["workspace"] == "ws"
    assert body["milvus"]["collection"].startswith("ws_chunks")
    assert "profiles" in body


def test_the_target_report_surfaces_a_bucket_not_created_yet(client, monkeypatch) -> None:
    """A first write creates the bucket, so the report says so instead of failing."""
    from types import SimpleNamespace

    from rag_workbench import runtime as runtime_module
    from rag_workbench.ports.errors import UpstreamError

    monkeypatch.setattr(ingest_routes, "_milvus_client", lambda: None)

    class MissingBucket:
        def list(self, bucket, prefix="", limit=200):
            raise UpstreamError("not_found: no such bucket", status=404)

    monkeypatch.setattr(runtime_module, "runtime", lambda: SimpleNamespace(
        objects=lambda: MissingBucket(), vectors=lambda: None,
        graphs=lambda: None, kv=lambda: None))

    body = client.get("/api/ingest/targets").json()

    assert body["minio"]["available"] is True
    assert body["minio"]["bucket_ready"] is False


def test_the_target_report_marks_an_unreachable_backend(client, monkeypatch) -> None:
    """A backend that refuses the probe is unavailable, not merely unready."""
    from types import SimpleNamespace

    from rag_workbench import runtime as runtime_module

    monkeypatch.setattr(ingest_routes, "_milvus_client", lambda: None)

    class Down:
        def list(self, bucket, prefix="", limit=200):
            raise ConnectionError("connection refused")

    monkeypatch.setattr(runtime_module, "runtime", lambda: SimpleNamespace(
        objects=lambda: Down(), vectors=lambda: None,
        graphs=lambda: None, kv=lambda: None))

    body = client.get("/api/ingest/targets").json()

    assert body["minio"]["available"] is False
    assert "connection refused" in body["minio"]["error"]


# ----------------------------------------------------------------- settings
def test_settings_groups_are_listed_with_resolved_values(client, monkeypatch) -> None:
    monkeypatch.setattr(settings_routes, "get_setting",
                        lambda key, default: default)

    body = client.get("/api/settings/groups").json()

    assert set(body) == {"chunking", "ai-chunking", "qa", "mineru", "ingest"}
    assert "chunk_token_size" in body["chunking"]


def test_a_settings_write_is_stored_and_returned(client, monkeypatch) -> None:
    stored: dict[str, str] = {}
    monkeypatch.setattr(settings_routes, "set_settings", lambda values: stored.update(values))
    monkeypatch.setattr(settings_routes, "get_setting",
                        lambda key, default: stored.get(key, default))

    response = client.put("/api/settings/chunking",
                          json={"values": {"chunk_token_size": 900}})

    assert response.status_code == 200
    assert response.json()["values"]["chunk_token_size"] == 900
    assert stored["chunking.token_size"] == "900"


def test_an_unknown_setting_is_rejected(client) -> None:
    response = client.put("/api/settings/chunking",
                          json={"values": {"nope": 1}})

    assert response.status_code == 422


def test_an_out_of_range_value_is_rejected_before_storage(client, monkeypatch) -> None:
    stored: dict[str, str] = {}
    monkeypatch.setattr(settings_routes, "set_settings",
                        lambda values: stored.update(values))

    response = client.put("/api/settings/chunking",
                          json={"values": {"chunk_token_size": 10}})

    assert response.status_code == 422
    assert stored == {}


def test_an_unknown_group_is_404(client) -> None:
    assert client.get("/api/settings/nope").status_code == 404


def test_a_group_can_be_reset_to_its_defaults(client, monkeypatch) -> None:
    deleted: list[list[str]] = []
    monkeypatch.setattr(settings_routes, "delete_settings",
                        lambda keys: deleted.append(list(keys)))
    monkeypatch.setattr(settings_routes, "get_setting",
                        lambda key, default: default)

    response = client.delete("/api/settings/qa")

    assert response.status_code == 200
    assert deleted and "qa.pairs_per_chunk" in deleted[0]


# ------------------------------------------------------------------- helpers
def _row_context(row):
    class Context:
        def __call__(self):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=()):
            return SimpleNamespace(fetchone=lambda: row, fetchall=lambda: [])
    return Context()


def _row_context_many(rows):
    """A `connection()` stand-in that answers every query with `rows`."""
    import contextlib

    class Context:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=()):
            return SimpleNamespace(fetchone=lambda: rows[0] if rows else None,
                                   fetchall=lambda: list(rows))
    return lambda: contextlib.nullcontext(Context())


# ------------------------------------------------------------ usage by domain
def test_usage_can_be_read_per_domain(client) -> None:
    """The split and ingest pages show their own cost, not the whole ledger."""
    from rag_workbench.core import usage_scope, usage_store

    with usage_scope.scoped("split"):
        usage_store.record_usage("m1", "chunking", input_tokens=10, output_tokens=5)
    with usage_scope.scoped("ingest"):
        usage_store.record_usage("m1", "lightrag", input_tokens=100, output_tokens=50)

    body = client.get("/api/usage?domain=split").json()

    assert body["totals"]["total_tokens"] == 15
    assert body["totals"]["calls"] == 1
    assert body["domain"] == "split"


def test_usage_rejects_an_unknown_domain(client) -> None:
    assert client.get("/api/usage?domain=nonsense").status_code == 422


def test_overall_usage_reports_every_domain(client) -> None:
    from rag_workbench.core import usage_scope, usage_store

    with usage_scope.scoped("chat"):
        usage_store.record_usage("m1", "chat", input_tokens=1, output_tokens=1)

    body = client.get("/api/usage").json()

    assert body["domains"]["chat"]["calls"] == 1
    assert "split" not in body["domains"] or body["domains"]["split"]["calls"] == 0


def test_a_jobs_usage_is_reported_by_job_id(client) -> None:
    from rag_workbench.core import usage_scope, usage_store

    with usage_scope.scoped("split", "job-42"):
        usage_store.record_usage("m1", "qa", input_tokens=7, output_tokens=3)

    body = client.get("/api/usage/jobs/job-42").json()

    assert body["total_tokens"] == 10
    assert body["job_id"] == "job-42"


def test_jobs_carry_usage_so_the_list_shows_this_runs_cost(client) -> None:
    """One grouped query, not one per row: the list already renders a table."""
    from rag_workbench.core import usage_scope, usage_store

    usage_store.create_job("job-u1", "split", {"chunker": "fixed"})
    usage_store.create_job("job-u2", "split", {"chunker": "fixed"})
    with usage_scope.scoped("split", "job-u1"):
        usage_store.record_usage("m1", "chunking", input_tokens=10, output_tokens=5)

    jobs = {job["id"]: job for job in client.get("/api/jobs?kind=split").json()}

    assert jobs["job-u1"]["usage"] == {"calls": 1, "total_tokens": 15}
    assert jobs["job-u2"]["usage"] == {"calls": 0, "total_tokens": 0}


def test_a_job_detail_reports_the_same_usage_as_the_list(client) -> None:
    from rag_workbench.core import usage_scope, usage_store

    usage_store.create_job("job-u3", "split", {})
    with usage_scope.scoped("split", "job-u3"):
        usage_store.record_usage("m1", "qa", input_tokens=4, output_tokens=6)

    detail = client.get("/api/jobs/job-u3").json()

    assert detail["usage"] == {"calls": 1, "total_tokens": 10}


# ------------------------------------------------------- remote dispatch (P9)
def test_a_down_split_service_answers_502_not_a_timeout(client, monkeypatch) -> None:
    """A refused upload must say which service, not hang the request."""
    from rag_workbench.api.routes import split as split_routes
    from rag_workbench.proxy.client import ServiceError

    class Down:
        def request(self, *_a, **_k):
            raise ServiceError("rag-split unreachable", service="rag-split")

    monkeypatch.setattr(split_routes, "split_client", lambda: Down())

    response = client.post("/api/split/jobs", files={"file": ("a.md", b"x")})

    assert response.status_code == 502
    assert "rag-split" in response.json()["detail"]


def test_a_remote_split_creates_the_row_before_the_bytes_leave(client, monkeypatch) -> None:
    """The control plane owns `documents`; the service must not have to create it."""
    from rag_workbench.api.routes import split as split_routes
    from rag_workbench.core.usage_store import connection

    seen: dict = {}

    class Up:
        def request(self, method, path, **kw):
            # The row exists while the service is being called.
            with connection() as db:
                seen["row"] = db.execute(
                    "SELECT status FROM documents").fetchone()
            return {"job_id": "sp_1"}

    monkeypatch.setattr(split_routes, "split_client", lambda: Up())

    response = client.post("/api/split/jobs", files={"file": ("a.md", b"# t")})

    assert response.status_code == 200
    assert seen["row"]["status"] == "splitting"
    assert response.json()["job_id"] == "sp_1"


def test_a_remote_ingest_marks_ingesting_and_rolls_back_on_failure(client, monkeypatch) -> None:
    from rag_workbench.api.routes import ingest as ingest_routes
    from rag_workbench.core.usage_store import connection
    from rag_workbench.proxy.client import ServiceError

    monkeypatch.setattr(ingest_routes.staging, "has_chunkset", lambda doc_id: True)
    with connection() as db:
        db.execute("INSERT INTO documents(id,name,status,sha256,created_at)"
                   " VALUES('d1','a.md','chunked','x','t')")

    class Down:
        def request(self, *_a, **_k):
            raise ServiceError("rag-ingest unreachable", service="rag-ingest")

    monkeypatch.setattr("rag_workbench.proxy.client.ingest_client", lambda: Down())

    response = client.post("/api/ingest/jobs",
                           json={"doc_ids": ["d1"],
                                 "targets": {"milvus": {"enabled": True}}})

    assert response.status_code == 502
    with connection() as db:
        assert db.execute("SELECT status FROM documents WHERE id='d1'").fetchone()[0] == "chunked"


def test_the_callback_url_follows_the_bind_address(monkeypatch) -> None:
    """A workbench bound to a LAN address is not reachable on the loopback.

    The default `CONTROL_SERVICE_URL` used to be a hardcoded 127.0.0.1, so a
    deployment with `HOST=192.168.137.96` had every split report back to a port
    nothing listened on, and the document stayed `splitting` with no error
    anywhere the user could see.
    """
    from rag_workbench import config

    monkeypatch.delenv("CONTROL_SERVICE_URL", raising=False)
    monkeypatch.setenv("HOST", "192.168.137.96")
    monkeypatch.setenv("PORT", "1579")
    assert config._control_url() == "http://192.168.137.96:1579"

    monkeypatch.setenv("HOST", "0.0.0.0")
    assert config._control_url() == "http://127.0.0.1:1579"



def test_the_env_template_does_not_pin_the_callback_to_the_loopback() -> None:
    """`cp .env.example .env` must not reproduce the callback bug.

    The template sets HOST to a LAN address; an explicit 127.0.0.1 callback
    there is unreachable, so a fresh install would leave documents at
    `splitting`. The key must be present (documented) but empty (derived).
    """
    from pathlib import Path

    template = (Path(__file__).resolve().parents[2] / ".env.example").read_text()
    lines = [line.strip() for line in template.splitlines()
             if line.strip().startswith("CONTROL_SERVICE_URL")]
    assert lines == ["CONTROL_SERVICE_URL="], lines
