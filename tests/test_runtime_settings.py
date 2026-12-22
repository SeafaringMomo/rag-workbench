"""The runtime settings resolver and the split route's inline overrides.

These pin the bug this layer exists to fix: a value saved on the settings page
must change the very next run. The resolver's cache is exercised too, because a
stale cache would make a save invisible until restart.
"""
from __future__ import annotations

import pytest

from rag_workbench.config import settings
from rag_workbench.core import runtime_settings, usage_store


@pytest.fixture()
def store(tmp_path, monkeypatch):
    """A temp ledger that `runtime_settings` actually reads from."""
    ledger = type("L", (), {"database_path": str(tmp_path / "ledger.sqlite3")})
    monkeypatch.setattr(usage_store, "settings", ledger)
    usage_store.init_db()
    # The autouse fixture in conftest stubs `_stored`; drop that stub so this
    # module can test the real lookup against the temp ledger.
    monkeypatch.undo()
    monkeypatch.setattr(usage_store, "settings", ledger)
    usage_store.init_db()
    runtime_settings.invalidate()
    yield
    runtime_settings.invalidate()


def test_an_unset_knob_falls_back_to_the_env_default(store) -> None:
    assert runtime_settings.ai_workers() == settings.ai_chunk_workers
    assert runtime_settings.qa_pairs_per_chunk() == settings.qa_pairs_per_chunk


def test_a_saved_value_wins_and_is_visible_without_a_restart(store) -> None:
    assert runtime_settings.ai_workers() != 9

    usage_store.set_settings({runtime_settings.AI_WORKERS: "9"})

    assert runtime_settings.ai_workers() == 9


def test_deleting_a_group_restores_the_env_default(store) -> None:
    usage_store.set_settings({runtime_settings.AI_WORKERS: "9"})
    assert runtime_settings.ai_workers() == 9

    usage_store.delete_settings([runtime_settings.AI_WORKERS])

    assert runtime_settings.ai_workers() == settings.ai_chunk_workers


def test_a_false_boolean_is_not_folded_into_the_default(store) -> None:
    """`fallback_fixed=False` is a real choice, not "unset"."""
    usage_store.set_settings({runtime_settings.AI_FALLBACK_FIXED: "false"})

    assert runtime_settings.ai_fallback_fixed() is False


def test_mineru_values_saved_in_the_ui_reach_the_request_params(store) -> None:
    from rag_workbench.parsing import mineru_client

    usage_store.set_settings({runtime_settings.MINERU_BACKEND: "vlm",
                              runtime_settings.MINERU_PARSE_METHOD: "ocr"})

    params = mineru_client._params()

    assert params["backend"] == "vlm"
    assert params["parse_method"] == "ocr"


def test_a_per_request_override_beats_the_stored_setting(store) -> None:
    from rag_workbench.parsing import mineru_client

    usage_store.set_settings({runtime_settings.MINERU_BACKEND: "vlm"})

    params = mineru_client._params({"backend": "pipeline"})

    assert params["backend"] == "pipeline"


def test_the_split_route_forwards_inline_overrides(monkeypatch) -> None:
    """The form fields must reach `rag-split`, not be dropped at the route."""
    from fastapi.testclient import TestClient

    from rag_workbench.api.app import app
    from rag_workbench.api.routes import split as split_routes

    sent: dict = {}

    class FakeClient:
        def request(self, method, path, **kw):
            sent.update(kw)
            return {"job_id": "sp_1", "status": "queued"}

    monkeypatch.setattr(
        "rag_workbench.proxy.client.split_client", lambda: FakeClient()
    )
    monkeypatch.setattr(split_routes, "split_client", lambda: FakeClient(),
                        raising=False)

    response = TestClient(app).post("/api/split/jobs", files={
        "file": ("a.md", b"body", "text/markdown")}, data={
        "chunker": "ai", "use_mineru": "true", "ai_fallback_fixed": "false",
        "mineru_backend": "vlm", "mineru_fallback": "false"})

    assert response.status_code == 200
    form = sent.get("data") or {}
    assert form["ai_fallback_fixed"] == "false"
    assert form["mineru_backend"] == "vlm"
    assert form["mineru_fallback"] == "false"


class _InlinePool:
    """Run the submitted job on the calling thread instead of the real pool."""

    def submit(self, fn, *args, **kwargs):
        fn(*args, **kwargs)
