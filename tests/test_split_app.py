"""`rag-split` runs the split plane and nothing else."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from rag_workbench.apps import split_app
from rag_workbench.core import ledger
from rag_workbench.split_plane import jobs as split_jobs


@pytest.fixture()
def client(tmp_path, monkeypatch):
    """The split app against a temp ledger and staging root."""
    from rag_workbench.shared import staging

    class FakeSettings:
        staging_dir = str(tmp_path / "staging")
        upload_dir = str(tmp_path / "uploads")
        max_upload_mb = 10
        conversion_workers = 1
        split_ledger_path = str(tmp_path / "split.sqlite3")

    import os
    os.makedirs(FakeSettings.upload_dir, exist_ok=True)
    from rag_workbench.split_plane import routes as split_routes

    monkeypatch.setattr(staging, "settings", FakeSettings)
    monkeypatch.setattr(split_routes, "settings", FakeSettings)
    # The lifespan calls `ledger.configure(settings.split_ledger_path)`; without
    # this the test would open the developer's real `data/split.sqlite3`.
    monkeypatch.setattr(split_app, "settings", FakeSettings)
    ledger.configure(FakeSettings.split_ledger_path)
    ledger.init_db()
    with TestClient(split_app.app) as test_client:
        yield test_client


def test_the_split_service_serves_its_health_probe_without_storage(
        client, monkeypatch) -> None:
    """Splitting must not touch Milvus, MinIO or Neo4j at all.

    Any construction of a storage runtime in this process would be a defect: the
    whole point is that a split works while every store is down.
    """
    import rag_workbench.runtime as storage_runtime

    def boom(*_a, **_k):
        raise AssertionError("the split service must not reach storage")

    monkeypatch.setattr(storage_runtime, "runtime", boom, raising=False)

    assert client.get("/v1/healthz").json() == {"status": "ok"}


def test_the_service_mounts_only_its_own_surface(client) -> None:
    """No WebUI, no document table, no ingest routes.

    Read from the OpenAPI document rather than the route objects: the routes are
    wrapped in an included router whose internals are not this app's contract,
    while the OpenAPI paths are what a client sees.
    """
    paths = set(client.get("/openapi.json").json()["paths"])

    assert {"/v1/healthz", "/v1/jobs", "/v1/documents/{doc_id}/chunks"} <= paths
    assert not {path for path in paths if path.startswith("/api/")}
    assert "/" not in paths
    assert not {path for path in paths if path.startswith("/v1/query")}


def test_a_restart_fails_orphaned_running_jobs(client) -> None:
    from rag_workbench.core.usage_store import create_job, get_job, update_job

    create_job("sp_orphan", "split", {"filename": "a.md"})
    update_job("sp_orphan", status="running")

    failed = split_app.recover_orphans()

    assert failed == ["sp_orphan"]
    assert get_job("sp_orphan")["status"] == "failed"


def test_a_job_id_carries_the_split_prefix(client, monkeypatch) -> None:
    """The prefix is what routes a detail request to this ledger."""
    created = client.post("/v1/jobs", files={"file": ("a.md", b"# title\nbody")},
                          data={"doc_id": "d1"})

    assert created.status_code == 200
    assert created.json()["job_id"].startswith("sp_")
