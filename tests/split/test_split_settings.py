"""The split service owns the split page's settings.

`/api/settings/*` used to be the control plane's. The split page is served by
`rag-split` now, so the four groups its gear icons address (plus the split
service's own chat model) belong to this process's ledger, and a value saved
through it is the value the very next `RunSettings.snapshot()` reads.

The `isolated_runtime_settings` fixture in `tests/conftest.py` stubs
`runtime_settings._stored` to `''` so no test depends on the developer's
ledger. The fixture below restores it to read *this service's temp ledger* --
the isolation contract is "not the developer's ledger", not "never read one".
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import rag_split.app as split_app
from rag_core import ledger, runtime_settings, usage_store


@pytest.fixture()
def client(tmp_path, monkeypatch):
    """The split app against a temp ledger that its settings reads resolve from."""

    class FakeSettings:
        split_ledger_path = str(tmp_path / "split.sqlite3")
        upload_dir = str(tmp_path / "uploads")
        staging_dir = str(tmp_path / "staging")
        max_upload_mb = 10
        conversion_workers = 1
        mineru_url = ""

    import os
    os.makedirs(FakeSettings.upload_dir, exist_ok=True)
    monkeypatch.setattr(split_app, "settings", FakeSettings)
    ledger.configure(FakeSettings.split_ledger_path)
    ledger.init_db()
    # Runs after the autouse stub, so this is the read `runtime_settings` uses.
    monkeypatch.setattr(
        runtime_settings, "_stored",
        lambda key: usage_store.get_setting(key, ""))
    runtime_settings.invalidate()
    with TestClient(split_app.app) as test_client:
        yield test_client


def test_the_split_service_owns_the_five_groups(client) -> None:
    groups = client.get("/v1/settings/groups").json()

    assert set(groups) == {"chunking", "ai-chunking", "qa", "mineru", "split-model"}
    assert "chunk_token_size" in groups["chunking"]


def test_a_saved_value_is_what_the_next_snapshot_reads(client) -> None:
    response = client.put("/v1/settings/qa", json={"values": {"workers": 3}})

    assert response.status_code == 200
    from rag_core.shared.settings import RunSettings
    assert RunSettings.snapshot().qa.workers == 3


def test_the_split_chat_model_is_the_models_group(client) -> None:
    from rag_split.settings import split_chat_model

    client.put("/v1/settings/split-model", json={"values": {"chat_model": "m-x"}})

    assert split_chat_model() == "m-x"


def test_an_empty_saved_chat_model_falls_back_to_the_env_default(client) -> None:
    """A stored empty string is 'unset', not a model named ''.

    `current("split-model")` already treats `""` as unset; the fallback an AI
    split / QA run uses must agree, or a blank save would silently send an empty
    model name to the provider.
    """
    from rag_core.config import settings
    from rag_split.settings import split_chat_model

    client.put("/v1/settings/split-model", json={"values": {"chat_model": ""}})

    assert split_chat_model() == settings.chat_model

