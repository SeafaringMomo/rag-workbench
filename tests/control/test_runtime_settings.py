"""The runtime settings resolver.

These pin the bug this layer exists to fix: a value saved on the settings page
must change the very next run. The resolver's cache is exercised too, because a
stale cache would make a save invisible until restart. The split service reads
these same knobs through the split service's own settings module; its inline
override forwarding is pinned in `tests/split/test_split_app.py`.
"""
from __future__ import annotations

import pytest

from rag_core.config import settings
from rag_core import runtime_settings, usage_store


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
    from rag_core.parsing import mineru_client

    usage_store.set_settings({runtime_settings.MINERU_BACKEND: "vlm",
                              runtime_settings.MINERU_PARSE_METHOD: "ocr"})

    params = mineru_client._params()

    assert params["backend"] == "vlm"
    assert params["parse_method"] == "ocr"


def test_a_per_request_override_beats_the_stored_setting(store) -> None:
    from rag_core.parsing import mineru_client

    usage_store.set_settings({runtime_settings.MINERU_BACKEND: "vlm"})

    params = mineru_client._params({"backend": "pipeline"})

    assert params["backend"] == "pipeline"
