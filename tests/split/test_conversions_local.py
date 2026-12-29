"""A conversion's artifacts live on local disk unless MinIO is switched on.

`SPLIT_MINIO_ENABLED` is off by default, and the point of that default is that
the split service can convert a document with no storage gateway, no MinIO and
no Milvus at all: a process that leaves the switch alone must never import
`rag_storage`, let alone open a connection.

These tests prove it from the outside: the module is dropped from `sys.modules`
before `rag_split.artifacts` is used, each artifact is asserted on the local
filesystem, and the import of `rag_storage` is asserted *not* to have happened.
A second test drives the real routes end to end (upload -> preview -> download
-> delete) against a temp ledger and a temp artifact root, so "conversions work
with MinIO off" is pinned as behaviour, not just as an import graph.
"""
from __future__ import annotations

import sys
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

KEY = "conversions/x1/document.json"
PAYLOAD = b'{"markdown":"hi"}'


@pytest.fixture()
def no_storage(monkeypatch):
    """A process in which `rag_storage` was never imported to begin with.

    Another test in the session may already have imported it, so the modules are
    taken out of `sys.modules` for the duration -- and put back afterwards, so a
    later test sees the same module objects (and its monkeypatches) it had.
    Dropping them is what makes the `"rag_storage" not in sys.modules` assertion
    at the end meaningful rather than vacuous.
    """
    monkeypatch.setenv("SPLIT_MINIO_ENABLED", "false")
    saved = {name: module for name, module in sys.modules.items()
             if name == "rag_storage" or name.startswith("rag_storage.")}
    for name in saved:
        del sys.modules[name]
    yield
    sys.modules.update(saved)


def test_conversion_artifacts_are_local_when_minio_is_off(tmp_path, monkeypatch,
                                                          no_storage) -> None:
    from rag_split import artifacts

    # The root is a module constant; the function is patched so no test ever
    # writes into the developer's real `data/`.
    monkeypatch.setattr(artifacts, "local_root", lambda: tmp_path)

    assert artifacts.put_bytes(PAYLOAD, KEY, "application/json") == KEY
    assert (tmp_path / KEY).read_bytes() == PAYLOAD
    assert artifacts.get_bytes(KEY) == PAYLOAD

    assert "rag_storage" not in sys.modules


def test_local_artifacts_survive_a_missing_minio_without_touching_it(
        tmp_path, monkeypatch, no_storage) -> None:
    """`remove` and a cache-miss `get_bytes` stay local when the switch is off."""
    from rag_split import artifacts

    monkeypatch.setattr(artifacts, "local_root", lambda: tmp_path)
    artifacts.put_bytes(b"x", KEY, "application/json")

    artifacts.remove(KEY)
    assert not (tmp_path / KEY).exists()
    artifacts.remove(KEY)  # removing what is already gone is not an error

    with pytest.raises(FileNotFoundError):
        artifacts.get_bytes(KEY)
    assert "rag_storage" not in sys.modules


def test_the_switch_is_read_at_call_time(tmp_path, monkeypatch, no_storage) -> None:
    """A process started with the switch off can mirror once it is turned on.

    Reading the value at import time would make the deployment's `.env` the only
    thing that could ever decide it, and no test (or runtime toggle) could.
    """
    from rag_split import artifacts

    monkeypatch.setattr(artifacts, "local_root", lambda: tmp_path)
    stored: dict[str, bytes] = {}
    fake_object_store = SimpleNamespace(
        put_bytes=lambda payload, key, content_type: stored.__setitem__(key, payload),
        get_bytes=lambda key, bucket=None: stored[key],
        remove_file=lambda key, bucket=None: stored.pop(key, None))
    # `rag_storage` is imported lazily inside the enabled branch, so installing
    # a stand-in under that name is how the mirror is observed without MinIO.
    monkeypatch.setitem(sys.modules, "rag_storage", SimpleNamespace(
        object_store=fake_object_store))
    monkeypatch.setenv("SPLIT_MINIO_ENABLED", "true")

    artifacts.put_bytes(PAYLOAD, KEY, "application/json")

    assert stored[KEY] == PAYLOAD
    assert "rag_storage" in sys.modules


# --------------------------------------------------------------- the surface
def test_the_split_service_serves_the_conversions_routes() -> None:
    """The nine routes moved from `/api/conversions` to `/v1/conversions`."""
    from rag_split.app import app as split_app

    paths = set(split_app.openapi()["paths"])

    assert {
        "/v1/conversions",
        "/v1/conversions/{conversion_id}",
        "/v1/conversions/{conversion_id}/preview",
        "/v1/conversions/{conversion_id}/retry",
        "/v1/conversions/{conversion_id}/download",
        "/v1/conversions/download",
    } <= paths
    # `index_conversion` was retired (D5): the split service converts, it does
    # not write vectors.
    assert "/v1/conversions/{conversion_id}/index" not in paths
    assert not {path for path in paths if path.startswith("/api/")}


def _wait_for_status(client: TestClient, conversion_id: str,
                     statuses: set[str], timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    row = {}
    while time.monotonic() < deadline:
        row = client.get(f"/v1/conversions/{conversion_id}").json()
        if row.get("status") in statuses:
            return row
        time.sleep(0.02)
    raise AssertionError(f"conversion stayed {row.get('status')!r}: {row}")


@pytest.fixture()
def conversion_client(tmp_path, monkeypatch):
    """The split app with a temp ledger and a temp artifact root, MinIO off.

    Nothing here may reach a store: the split service has no storage client and
    this test would fail with a connection error if the conversion path ever
    called one.
    """
    import os

    import rag_split.app as split_app
    from rag_core import ledger
    from rag_split import artifacts, conversions
    from rag_split import conversions_routes as conversion_routes

    class FakeSettings:
        staging_dir = str(tmp_path / "staging")
        upload_dir = str(tmp_path / "uploads")
        max_upload_mb = 10
        conversion_workers = 1
        split_ledger_path = str(tmp_path / "split.sqlite3")
        mineru_url = ""
        mineru_async = False

    os.makedirs(FakeSettings.upload_dir, exist_ok=True)
    monkeypatch.setenv("SPLIT_MINIO_ENABLED", "false")
    monkeypatch.setattr(artifacts, "local_root", lambda: tmp_path / "store")
    monkeypatch.setattr(conversions, "settings", FakeSettings)
    monkeypatch.setattr(conversion_routes, "settings", FakeSettings)
    monkeypatch.setattr(split_app, "settings", FakeSettings)
    ledger.configure(FakeSettings.split_ledger_path)
    ledger.init_db()
    with TestClient(split_app.app) as client:
        yield client


def test_a_conversion_round_trips_on_local_disk(conversion_client, tmp_path) -> None:
    """Upload -> parse -> preview -> download -> delete, all without MinIO."""
    client = conversion_client
    uploaded = client.post(
        "/v1/conversions",
        files=[("files", ("note.md", b"# Title\n\nhello world\n", "text/markdown"))])

    assert uploaded.status_code == 200, uploaded.text
    body = uploaded.json()
    assert [item["filename"] for item in body["items"]] == ["note.md"]
    conversion_id = body["items"][0]["id"]

    row = _wait_for_status(client, conversion_id, {"converted"})
    local = tmp_path / "store" / row["json_key"]
    assert row["json_key"].startswith(f"conversions/{conversion_id}/")
    assert local.is_file()

    preview = client.get(f"/v1/conversions/{conversion_id}/preview").json()
    assert "hello world" in preview["markdown"]

    download = client.get(f"/v1/conversions/{conversion_id}/download")
    assert download.status_code == 200
    assert download.headers["content-type"] == "application/zip"
    assert download.content[:2] == b"PK"

    deleted = client.delete(f"/v1/conversions/{conversion_id}")
    assert deleted.status_code == 200
    assert not local.exists()
    assert client.get(f"/v1/conversions/{conversion_id}").status_code == 404
    assert "rag_storage" not in sys.modules
