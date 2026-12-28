"""`rag-ingest` owns the engines; it mounts only its own surface."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import rag_ingest.app as ingest_app
from rag_core import ledger


@pytest.fixture()
def client(tmp_path, monkeypatch):
    class FakeSettings:
        staging_dir = str(tmp_path / "staging")
        upload_dir = str(tmp_path / "uploads")
        ingest_ledger_path = str(tmp_path / "ingest.sqlite3")

    import os
    os.makedirs(FakeSettings.upload_dir, exist_ok=True)
    from rag_ingest import routes as ingest_routes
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
    from rag_core.usage_store import create_job, get_job, update_job

    create_job("in_orphan", "ingest", {"profile": "full"})
    update_job("in_orphan", status="running")

    failed = ingest_app.recover_orphans()

    assert failed == ["in_orphan"]
    assert get_job("in_orphan")["status"] == "failed"


def test_an_ingest_job_carries_the_ingest_prefix(client, monkeypatch) -> None:
    """The prefix is what routes a detail request here rather than to split."""
    from rag_ingest import jobs as ingest_jobs

    monkeypatch.setattr(ingest_jobs, "run_ingest_job", lambda **kwargs: None)

    created = client.post("/v1/jobs", json={
        "doc_ids": ["d1"],
        "targets": {"minio": True, "milvus": True, "neo4j": False}})

    assert created.status_code == 200
    assert created.json()["job_id"].startswith("in_")


def test_the_service_binds_the_loopback_unless_told_otherwise(monkeypatch) -> None:
    """`HOST` must not move this service off the address the control plane dials.

    Same regression as the split service: `bind_host()` was `INGEST_HOST or
    HOST`, so `HOST=192.168.137.96` bound the process to the LAN while the
    control plane kept calling `INGEST_SERVICE_URL=http://127.0.0.1:8102`.
    Every probe answered "unreachable" for a running service.
    """
    monkeypatch.setenv("HOST", "192.168.137.96")
    monkeypatch.delenv("INGEST_HOST", raising=False)
    assert ingest_app.bind_host() == "127.0.0.1"

    monkeypatch.setenv("INGEST_HOST", "")
    assert ingest_app.bind_host() == "127.0.0.1", "an empty value means the default"

    monkeypatch.setenv("INGEST_HOST", "0.0.0.0")
    assert ingest_app.bind_host() == "0.0.0.0", "an explicit LAN bind still works"


def _fake_graph_port(**overrides):
    """A `GraphPort` stand-in: the routes must reach storage, not an engine."""
    from types import SimpleNamespace

    port = SimpleNamespace(
        popular=lambda limit: ["A"],
        search=lambda query, limit: ["A"],
        subgraph=lambda entity_id, depth, limit: {"nodes": [], "edges": [],
                                                  "truncated": False},
        whole_graph=lambda limit: {"nodes": [], "edges": [], "truncated": False},
        workspaces=lambda: {"workspaces": ["base", "lightrag"],
                            "counts": {"base": 2, "lightrag": 268},
                            "default": "base"},
    )
    for key, value in overrides.items():
        setattr(port, key, value)
    return port


def test_graph_reads_go_through_the_storage_port(client, monkeypatch) -> None:
    """The graph page reads storage directly, not the LightRAG engine.

    Reading through the engine could only ever see the deployment's own
    namespace and tied the page to LightRAG's Pydantic objects. The port is what
    knows the gateway's contract (workspace per read, query-param ids, degree
    ordering), and both backends answer the same canvas shape.
    """
    import rag_storage.runtime as storage_runtime
    from rag_ingest import routes as ingest_routes

    seen: list[str] = []

    def with_workspace(workspace):
        seen.append(workspace)
        return _fake_graph_port()

    port = _fake_graph_port()
    port.with_workspace = with_workspace
    monkeypatch.setattr(storage_runtime, "runtime",
                        lambda: SimpleNamespace(graphs=lambda: port))

    assert client.post("/v1/graph/labels/popular",
                       json={"workspace": "lightrag"}).status_code == 200
    assert client.post("/v1/graph/labels/search",
                       json={"query": "A", "workspace": "lightrag"}).status_code == 200
    assert client.post("/v1/graph/subgraph",
                       json={"label": "*", "workspace": "lightrag"}).status_code == 200

    assert seen == ["lightrag", "lightrag", "lightrag"]
    assert ingest_routes is not None


def test_a_named_workspace_derives_a_copy_not_a_rebind(client, monkeypatch) -> None:
    """Two requests naming different workspaces must not share one binding.

    The runtime holds a single port; rebinding it in place would let a request
    read whichever namespace the other one asked for last.
    """
    import rag_storage.runtime as storage_runtime
    from types import SimpleNamespace

    calls: list[str] = []

    def with_workspace(workspace):
        calls.append(workspace)
        return _fake_graph_port()

    port = _fake_graph_port()
    port.with_workspace = with_workspace
    monkeypatch.setattr(storage_runtime, "runtime",
                        lambda: SimpleNamespace(graphs=lambda: port))

    client.post("/v1/graph/labels/popular", json={"workspace": "base"})
    client.post("/v1/graph/labels/popular", json={"workspace": "lightrag"})

    assert calls == ["base", "lightrag"], "each request needs its own binding"


def test_the_workspaces_listing_puts_the_deployment_own_first(client, monkeypatch) -> None:
    """The picker must offer a valid default before anything is indexed.

    `LIGHTRAG_WORKSPACE` (`lightrag` here) is the namespace ingest writes to, so
    it has to lead the list even when the backend reports others first. A
    picker without its own workspace cannot express the default.
    """
    import rag_storage.runtime as storage_runtime
    from rag_core import engines
    from types import SimpleNamespace

    port = _fake_graph_port(workspaces=lambda: {
        "workspaces": ["base", "lightrag"], "counts": {"base": 2, "lightrag": 268},
        "default": "base"})
    monkeypatch.setattr(storage_runtime, "runtime",
                        lambda: SimpleNamespace(graphs=lambda: port))

    body = client.get("/v1/graph/workspaces").json()

    own = engines.lightrag_workspace() or "base"
    assert body["default"] == own
    assert body["workspaces"][0] == own, "the deployment's own workspace must lead"
    assert set(body["workspaces"]) == {"base", "lightrag"}


def test_a_graph_backend_outage_is_a_503_not_an_empty_picker(client, monkeypatch) -> None:
    """`no workspaces` and `cannot see them` must not look the same.

    A picker that silently renders empty on an outage invites an operator to
    conclude the graph has nothing in it. `503` says "cannot list", which is
    what the page shows as a notice.
    """
    import rag_storage.runtime as storage_runtime

    def boom():
        raise RuntimeError("connection refused")

    monkeypatch.setattr(storage_runtime, "runtime", boom)

    assert client.get("/v1/graph/workspaces").status_code == 503
