"""The ingest service owns its own settings: the `ingest` and `ingest-model` groups.

The ingest page edits two groups, and both live in this process's ledger
(`ingest.sqlite3`), not the control plane's. That is the point of the split: an
operator can pick the model and the engine that build the LightRAG collection
while the control plane is down -- and the ingest service is the process that
actually calls the embedder and decides the collection suffix
`<workspace>_chunks_<model>_<dim>d`, so only its own value can be the
authoritative one.

The `isolated_runtime_settings` fixture in `tests/conftest.py` stubs
`runtime_settings._stored` to `''`; the fixture below restores it to read *this
service's temp ledger*, as `tests/split/test_split_settings.py` does.
"""
from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

import rag_ingest.app as ingest_app
from rag_core import ledger, runtime_settings, usage_store


@pytest.fixture()
def client(tmp_path, monkeypatch):
    class FakeSettings:
        staging_dir = str(tmp_path / "staging")
        upload_dir = str(tmp_path / "uploads")
        ingest_ledger_path = str(tmp_path / "ingest.sqlite3")
        milvus_database = "db"
        lightrag_workspace = ""

    os.makedirs(FakeSettings.staging_dir, exist_ok=True)
    os.makedirs(FakeSettings.upload_dir, exist_ok=True)
    monkeypatch.setattr(ingest_app, "settings", FakeSettings)
    ledger.configure(FakeSettings.ingest_ledger_path)
    ledger.init_db()
    monkeypatch.setattr(
        runtime_settings, "_stored",
        lambda key: usage_store.get_setting(key, ""))
    runtime_settings.invalidate()
    with TestClient(ingest_app.app) as test_client:
        yield test_client


def test_the_ingest_service_owns_two_groups(client) -> None:
    groups = client.get("/v1/settings/groups").json()

    assert set(groups) == {"ingest", "ingest-model"}
    assert "milvus_database" in groups["ingest"]
    assert {"chat_model", "embedding_model", "engine"} <= set(groups["ingest-model"])


def test_a_saved_model_is_what_ingest_model_reads(client) -> None:
    from rag_ingest.settings import ingest_model

    response = client.put("/v1/settings/ingest-model",
                          json={"values": {"chat_model": "chat-x",
                                           "embedding_model": "embed-x"}})

    assert response.status_code == 200
    assert ingest_model() == ("chat-x", "embed-x")


def test_a_saved_group_is_read_back(client) -> None:
    client.put("/v1/settings/ingest", json={"values": {"milvus_database": "other"}})

    body = client.get("/v1/settings/ingest").json()

    assert body["values"]["milvus_database"] == "other"


def test_the_engine_follows_the_env_default_until_one_is_saved(client) -> None:
    from rag_core import engines
    from rag_core.config import settings
    from rag_ingest.settings import ingest_engine

    assert ingest_engine() == engines.normalize_engine(settings.default_engine)

    client.put("/v1/settings/ingest-model", json={"values": {"engine": "lightrag"}})

    assert ingest_engine() == "lightrag"


def test_an_unknown_engine_falls_back_to_the_default(client) -> None:
    """A stored junk value must not make the ingest service pick no strategy.

    The route's `_validate` refuses an unknown engine (see the test below), so a
    dirty value can only arrive from a stale row — seeded here through
    `set_settings`, which bypasses validation, exactly as one would.
    """
    from rag_core import engines, runtime_settings
    from rag_core.config import settings
    from rag_core.usage_store import set_settings
    from rag_ingest.settings import ingest_engine

    set_settings({"ingest.engine": "bogus"})
    runtime_settings.invalidate()

    assert ingest_engine() == engines.normalize_engine(settings.default_engine)


def test_saving_an_unknown_engine_is_refused(client) -> None:
    response = client.put("/v1/settings/ingest-model",
                          json={"values": {"engine": "nonsense"}})

    assert response.status_code == 422


def test_resetting_a_group_restores_the_env_default(client) -> None:
    from rag_core.config import settings

    client.put("/v1/settings/ingest-model", json={"values": {"chat_model": "chat-x"}})
    client.delete("/v1/settings/ingest-model")

    body = client.get("/v1/settings/ingest-model").json()
    assert body["values"]["chat_model"] == settings.chat_model


def test_the_lightrag_collection_is_named_from_the_saved_embedding_model(
        client, monkeypatch) -> None:
    """The collection suffix `<model>_<dim>d` is built from this service's model.

    This process calls the embedder and writes the collection, so its saved
    `embedding_model` — not the deployment's `.env` — must be the one named.
    """
    from rag_core import engines
    from rag_ingest.lightrag import ingest as lightrag_ingest

    seen: list[str | None] = []

    def fake_collection(namespace, *, model=None, dim=None):
        seen.append(model)
        return f"{namespace}_named_from_{model}"

    monkeypatch.setattr(engines, "lightrag_collection", fake_collection)
    client.put("/v1/settings/ingest-model",
               json={"values": {"embedding_model": "embed-saved"}})

    report = lightrag_ingest.engine_settings()

    assert set(seen) == {"embed-saved"}
    assert report["collections"]["chunks"] == "chunks_named_from_embed-saved"
