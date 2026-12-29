"""`rag-split` runs the split plane and nothing else."""
from __future__ import annotations

import pathlib
import tempfile
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import rag_split.app as split_app
from rag_core import ledger
from rag_split import jobs as split_jobs


@pytest.fixture()
def client(tmp_path, monkeypatch):
    """The split app against a temp ledger and staging root."""
    from rag_core.shared import staging

    class FakeSettings:
        staging_dir = str(tmp_path / "staging")
        upload_dir = str(tmp_path / "uploads")
        max_upload_mb = 10
        conversion_workers = 1
        split_ledger_path = str(tmp_path / "split.sqlite3")

    import os
    os.makedirs(FakeSettings.upload_dir, exist_ok=True)
    from rag_split import routes as split_routes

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
    import rag_storage.runtime as storage_runtime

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
    from rag_core.usage_store import create_job, get_job, update_job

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


def test_a_document_id_is_minted_when_the_caller_sends_none(client) -> None:
    """The split page calls this service directly, so it need not create an id."""
    created = client.post("/v1/jobs", files={"file": ("a.md", b"# title\nbody")})

    assert created.status_code == 200
    assert created.json()["document_id"]


def test_the_route_forwards_inline_overrides_into_the_job(
        client, monkeypatch) -> None:
    """The form fields must reach the pool body, not be dropped at the route."""
    captured: dict = {}

    def fake_run(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(split_jobs, "run_split_job", fake_run)

    response = client.post("/v1/jobs", files={"file": ("a.md", b"body", "text/markdown")},
                           data={"chunker": "ai", "use_mineru": "true",
                                 "ai_fallback_fixed": "false",
                                 "mineru_backend": "vlm",
                                 "mineru_fallback": "false"})

    assert response.status_code == 200
    assert captured["ai_options"]["fallback_fixed"] is False
    assert captured["mineru_options"]["backend"] == "vlm"
    assert captured["mineru_options"]["fallback"] is False
    assert captured["use_mineru"] is True


def settings_staging_dir() -> str:
    """The staging root `config.settings` names, read without importing a patch."""
    from rag_core.config import settings
    return settings.staging_dir


def test_the_service_binds_the_loopback_unless_told_otherwise(monkeypatch) -> None:
    """`HOST` must not move this service off the address the control plane dials.

    Regression: `bind_host()` used to be `SPLIT_HOST or HOST`, so a deployment
    with `HOST=192.168.137.96` bound the service to the LAN address while the
    control plane kept calling `SPLIT_SERVICE_URL=http://127.0.0.1:8101`. The
    process was running and every probe said "unreachable" -- the job list and
    the micro-app both went blank, and `/api/services` reported `stopped`.
    """
    monkeypatch.setenv("HOST", "192.168.137.96")
    monkeypatch.delenv("SPLIT_HOST", raising=False)
    assert split_app.bind_host() == "127.0.0.1"

    monkeypatch.setenv("SPLIT_HOST", "")
    assert split_app.bind_host() == "127.0.0.1", "an empty value means the default"

    monkeypatch.setenv("SPLIT_HOST", "0.0.0.0")
    assert split_app.bind_host() == "0.0.0.0", "an explicit LAN bind still works"


def test_a_submitted_job_writes_only_under_the_root_it_was_submitted_with() -> None:
    """A pool thread must not resolve the real staging root after the patch ends.

    `POST /v1/jobs` hands the work to the pool and returns. The test that
    submitted it ends, `monkeypatch` restores the deployment's
    `staging.settings`, and the thread is still working: resolving
    `staging_root()` at that moment writes into `data/staging`. That is how
    `data/staging/d1` appeared with a 3093-byte `chunks.jsonl` -- which the
    next run's `test_the_original_is_kept_for_download` read as its own
    original, hence the `UnicodeDecodeError`.

    The window is in *teardown*, so this test drives the app itself and checks
    after the patch has been undone.
    """
    import time

    import pytest as _pytest

    import rag_split.app as app_module
    from rag_core import ledger
    from rag_core.shared import staging

    holder = _pytest.MonkeyPatch()
    tmp = pathlib.Path(tempfile.mkdtemp())
    class FakeSettings:
        staging_dir = str(tmp / "staging")
        upload_dir = str(tmp / "uploads")
        max_upload_mb = 10
        conversion_workers = 1
        split_ledger_path = str(tmp / "split.sqlite3")

    (tmp / "uploads").mkdir(parents=True, exist_ok=True)
    from rag_split import routes as split_routes
    holder.setattr(staging, "settings", FakeSettings)
    holder.setattr(split_routes, "settings", FakeSettings)
    holder.setattr(app_module, "settings", FakeSettings)
    ledger.configure(FakeSettings.split_ledger_path)
    ledger.init_db()

    real_root = pathlib.Path(settings_staging_dir())
    probe = real_root / "leak-probe"

    try:
        with TestClient(app_module.app) as client:
            created = client.post("/v1/jobs",
                                  files={"file": ("a.md", b"# t\nbody")},
                                  data={"doc_id": "leak-probe"})
            assert created.status_code == 200
    finally:
        holder.undo()          # the thread may still be running from here on
    time.sleep(1.0)

    assert not probe.exists(), f"the job wrote into the real staging root {real_root}"
