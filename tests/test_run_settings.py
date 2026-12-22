"""A task's configuration is read once, at its start, and never again."""
from __future__ import annotations

import dataclasses

import pytest

from rag_workbench.core import runtime_settings
from rag_workbench.shared.settings import RunSettings, resolve

_KNOBS = {
    "chunk_token_size": 200, "chunk_overlap_token_size": 20,
    "ai_model": "", "ai_window_chars": 3000, "ai_max_chars": 1500,
    "ai_min_chars": 200, "ai_workers": 3, "ai_fallback_fixed": True,
    "qa_pairs_per_chunk": 3, "qa_max_pairs_per_chunk": 10,
    "qa_model": "", "qa_workers": 3,
    "mineru_backend": "pipeline", "mineru_parse_method": "auto",
    "mineru_lang": "ch", "mineru_formula_enable": True,
    "mineru_table_enable": True, "mineru_image_analysis": True,
    "mineru_timeout": 900, "mineru_fallback": True,
}


@pytest.fixture()
def knobs(monkeypatch):
    """Every getter backed by a dict, so a test can change one mid-run."""
    values = dict(_KNOBS)
    for name in _KNOBS:
        monkeypatch.setattr(runtime_settings, name, (lambda n: lambda: values[n])(name))
    return values


def test_a_snapshot_does_not_change_when_the_settings_page_saves(knobs) -> None:
    """The running task keeps its numbers; the next one picks up the new value."""
    run = RunSettings.snapshot()
    knobs["chunk_token_size"] = 900

    assert run.chunking.token_size == 200
    assert RunSettings.snapshot().chunking.token_size == 900


def test_a_snapshot_is_immutable(knobs) -> None:
    run = RunSettings.snapshot()

    with pytest.raises(dataclasses.FrozenInstanceError):
        run.chunking.token_size = 999  # type: ignore[misc]


def test_every_knob_is_carried(knobs) -> None:
    """A knob added to the settings page without a snapshot field would silently
    keep resolving live, defeating the point of the snapshot."""
    run = RunSettings.snapshot()
    carried = {
        "chunk_token_size": run.chunking.token_size,
        "chunk_overlap_token_size": run.chunking.overlap,
        "ai_model": run.ai_chunking.model,
        "ai_window_chars": run.ai_chunking.window_chars,
        "ai_max_chars": run.ai_chunking.max_chars,
        "ai_min_chars": run.ai_chunking.min_chars,
        "ai_workers": run.ai_chunking.workers,
        "ai_fallback_fixed": run.ai_chunking.fallback_fixed,
        "qa_pairs_per_chunk": run.qa.pairs_per_chunk,
        "qa_max_pairs_per_chunk": run.qa.max_pairs_per_chunk,
        "qa_model": run.qa.model,
        "qa_workers": run.qa.workers,
        "mineru_backend": run.mineru.backend,
        "mineru_parse_method": run.mineru.parse_method,
        "mineru_lang": run.mineru.lang,
        "mineru_formula_enable": run.mineru.formula_enable,
        "mineru_table_enable": run.mineru.table_enable,
        "mineru_image_analysis": run.mineru.image_analysis,
        "mineru_timeout": run.mineru.timeout,
        "mineru_fallback": run.mineru.fallback,
    }

    assert carried == knobs


def test_resolve_takes_a_snapshot_when_none_was_given(knobs) -> None:
    """An older caller passes no snapshot and must still get one."""
    knobs["qa_workers"] = 7

    assert resolve(None).qa.workers == 7


def test_resolve_keeps_the_snapshot_it_was_given(knobs) -> None:
    run = RunSettings.snapshot()
    knobs["qa_workers"] = 7

    assert resolve(run).qa.workers == 3


# ------------------------------------------------------ ingest chain snapshot
def test_changing_the_model_produces_a_new_engine(monkeypatch) -> None:
    """A document indexed with another model must not reuse the old engine.

    An engine's binding is fixed at construction, so a cached engine would keep
    embedding with the model that happened to be configured first.
    """
    from rag_workbench.strategies import engine_cache

    built: list[tuple] = []

    def fake_build(key, binding=None):
        built.append((key, binding))
        return object()

    cache = engine_cache.EngineCache(limit=4)
    monkeypatch.setattr(cache, "_build", fake_build)

    a = cache.acquire(profile="full", milvus_database="db", neo4j_database="neo4j",
                      workspace="ws", model_pair=("chat-a", "embed-a"))
    b = cache.acquire(profile="full", milvus_database="db", neo4j_database="neo4j",
                      workspace="ws", model_pair=("chat-b", "embed-b"))
    again = cache.acquire(profile="full", milvus_database="db",
                          neo4j_database="neo4j", workspace="ws",
                          model_pair=("chat-a", "embed-a"))

    assert a is not b
    assert a is again, "the same model pair must find the cached engine"
    assert len(built) == 2


def test_the_model_pair_is_not_part_of_the_working_directory() -> None:
    """One directory per namespace, or LightRAG refuses the second engine."""
    from rag_workbench.strategies import engine_cache

    a = engine_cache.EngineCache(limit=4).key(
        milvus_database="db", neo4j_database="neo4j", workspace="ws",
        model_pair=("chat-a", "embed-a"))
    b = engine_cache.EngineCache(limit=4).key(
        milvus_database="db", neo4j_database="neo4j", workspace="ws",
        model_pair=("chat-b", "embed-b"))

    assert a != b, "different models are different cache entries"
    assert engine_cache.dir_name(a) == engine_cache.dir_name(b)


def test_the_ingest_job_runner_freezes_a_snapshot(monkeypatch) -> None:
    """The runner must hand the same snapshot to every item.

    A runner that resolved the settings itself would let a settings save change
    the numbers between the first document and the last. The runner lives in
    `rag-ingest` now; the rule is the same.
    """
    from rag_workbench.ingest_plane import ingest
    from rag_workbench.ingest_plane import jobs as ingest_jobs
    from rag_workbench.shared.settings import RunSettings as Frozen

    frozen = Frozen.snapshot()
    seen: list = []

    def fake_ingest(**kwargs):
        seen.append(kwargs["snapshot"])
        return {"status": "ready", "chunks": 1, "profile": "full"}

    monkeypatch.setattr(ingest, "ingest_document", fake_ingest)
    monkeypatch.setattr(ingest_jobs, "update_job", lambda *a, **k: None)
    monkeypatch.setattr(ingest_jobs, "get_job", lambda *a, **k: {"items": []})
    monkeypatch.setattr(ingest_jobs, "report_state", lambda *a, **k: None)
    from tests.test_usage_scope_pools import _run_inline
    _run_inline(monkeypatch, ingest_jobs, "pool", function=True)
    plan = ingest.plan(minio=True, milvus=True, neo4j=True)

    ingest_jobs.run_ingest_job(job_id="j1", doc_ids=["d1", "d2"],
                               targets=plan.targets, plan=plan,
                               snapshot=frozen)

    assert seen == [frozen, frozen], "every item gets the same snapshot"
    assert seen[0] is frozen
