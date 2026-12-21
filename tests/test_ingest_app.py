"""`rag-ingest` owns the engines; it mounts only its own surface."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from rag_workbench.apps import ingest_app
from rag_workbench.core import ledger


@pytest.fixture()
def client(tmp_path, monkeypatch):
    class FakeSettings:
        staging_dir = str(tmp_path / "staging")
        upload_dir = str(tmp_path / "uploads")
        ingest_ledger_path = str(tmp_path / "ingest.sqlite3")

    import os
    os.makedirs(FakeSettings.upload_dir, exist_ok=True)
    from rag_workbench.ingest_plane import routes as ingest_routes
    monkeypatch.setattr(ingest_app, "settings", FakeSettings)
    monkeypatch.setattr(ingest_routes, "settings", FakeSettings, raising=False)
    ledger.configure(FakeSettings.ingest_ledger_path)
    ledger.init_db()
    with TestClient(ingest_app.app) as test_client:
        yield test_client


def test_the_service_serves_its_health_probe(client) -> None:
    assert client.get("/v1/healthz").json() == {"status": "ok"}


def test_the_service_mounts_only_its_own_surface(client) -> None:
    """No WebUI, no split routes, no document table."""
    paths = set(client.get("/openapi.json").json()["paths"])

    assert {"/v1/healthz", "/v1/jobs", "/v1/query"} <= paths
    assert not {path for path in paths if path.startswith("/api/")}
    assert not {path for path in paths if path.startswith("/v1/documents/{doc_id}/chunks")}
    assert "/" not in paths


def test_a_restart_fails_orphaned_running_jobs(client) -> None:
    from rag_workbench.core.usage_store import create_job, get_job, update_job

    create_job("in_orphan", "ingest", {"profile": "full"})
    update_job("in_orphan", status="running")

    failed = ingest_app.recover_orphans()

    assert failed == ["in_orphan"]
    assert get_job("in_orphan")["status"] == "failed"


def test_an_ingest_job_carries_the_ingest_prefix(client, monkeypatch) -> None:
    """The prefix is what routes a detail request here rather than to split."""
    from rag_workbench.ingest_plane import jobs as ingest_jobs

    monkeypatch.setattr(ingest_jobs, "run_ingest_job", lambda **kwargs: None)

    created = client.post("/v1/jobs", json={
        "doc_ids": ["d1"],
        "targets": {"minio": True, "milvus": True, "neo4j": False}})

    assert created.status_code == 200
    assert created.json()["job_id"].startswith("in_")
