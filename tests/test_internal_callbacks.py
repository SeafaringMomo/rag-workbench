"""The services tell the control plane how a document ended up.

These callbacks only UPDATE. A document can be deleted while a split or ingest is
still finishing, and a callback that INSERTed would put the row back -- an entry
in the pick list for a document whose bytes are gone.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from rag_workbench.api.app import app
from rag_workbench.core import usage_store


@pytest.fixture()
def client(tmp_path, monkeypatch):
    ledger = SimpleNamespace(database_path=str(tmp_path / "ledger.sqlite3"),
                             service_token="")
    monkeypatch.setattr(usage_store, "settings", ledger)
    from rag_workbench.api.routes import internal
    monkeypatch.setattr(internal, "settings",
                        SimpleNamespace(service_token=""))
    usage_store.init_db()
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture()
def staged_doc(client):
    """A row the control plane created at upload time."""
    with usage_store.connection() as db:
        db.execute(
            "INSERT INTO documents(id,name,status,sha256,created_at,object_key)"
            " VALUES('d1','a.md','splitting','abc','2026-12-21', 'documents/d1/a.md')")
    return "d1"


def test_a_late_callback_does_not_resurrect_a_deleted_row(client) -> None:
    """The user may delete a document while a split is still finishing."""
    body = {"status": "chunked", "chunks": 12, "chunker": "fixed",
            "staged_at": "2026-12-21T08:00:00Z", "job_id": "sp_1"}

    response = client.post("/internal/documents/gone/state", json=body)

    assert response.status_code == 204
    with usage_store.connection() as db:
        assert db.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 0


def test_a_callback_updates_an_existing_row(client, staged_doc) -> None:
    client.post(f"/internal/documents/{staged_doc}/state",
                json={"status": "chunked", "chunks": 3,
                      "staged_at": "2026-12-21T08:00:00Z"})

    with usage_store.connection() as db:
        row = db.execute("SELECT status,chunks FROM documents WHERE id='d1'").fetchone()
    assert (row["status"], row["chunks"]) == ("chunked", 3)


def test_only_the_whitelisted_fields_are_written(client, staged_doc) -> None:
    """A service must not be able to rewrite `name`, `sha256` or `object_key`."""
    client.post(f"/internal/documents/{staged_doc}/state",
                json={"name": "evil.md", "sha256": "tampered", "status": "chunked"})

    with usage_store.connection() as db:
        row = db.execute("SELECT name,sha256,status FROM documents WHERE id='d1'").fetchone()
    assert row["name"] == "a.md"
    assert row["sha256"] == "abc"
    assert row["status"] == "chunked"


def test_the_token_is_checked_when_one_is_configured(client, staged_doc,
                                                     monkeypatch) -> None:
    from rag_workbench.api.routes import internal
    monkeypatch.setattr(internal, "settings",
                        SimpleNamespace(service_token="secret"))

    refused = client.post(f"/internal/documents/{staged_doc}/state",
                          json={"status": "chunked"})
    accepted = client.post(f"/internal/documents/{staged_doc}/state",
                           json={"status": "chunked"},
                           headers={"X-Service-Token": "secret"})

    assert refused.status_code == 401
    assert accepted.status_code == 200


def test_state_updated_at_is_recorded(client, staged_doc) -> None:
    """Reconciliation needs to know how old the last callback is."""
    client.post(f"/internal/documents/{staged_doc}/state", json={"status": "chunked"})

    with usage_store.connection() as db:
        row = db.execute(
            "SELECT state_updated_at FROM documents WHERE id='d1'").fetchone()
    assert row["state_updated_at"]


def test_an_empty_body_is_rejected(client, staged_doc) -> None:
    """A callback that changes nothing is a bug in the caller, not a no-op."""
    response = client.post(f"/internal/documents/{staged_doc}/state", json={})

    assert response.status_code == 422


def test_a_callback_may_record_which_engine_indexed_the_document(
        client, staged_doc) -> None:
    """Ingest knows the engine; the row is created without one.

    The split route inserts a staging document with no `engine`, so the column
    keeps its `'native'` default until ingest reports. Without this field a
    LightRAG-indexed document stays `native`, and reindex/delete branch on it.
    """
    client.post(f"/internal/documents/{staged_doc}/state",
                json={"status": "ready", "chunks": 7, "engine": "lightrag"})

    with usage_store.connection() as db:
        row = db.execute("SELECT engine,status FROM documents WHERE id='d1'").fetchone()
    assert (row["engine"], row["status"]) == ("lightrag", "ready")
