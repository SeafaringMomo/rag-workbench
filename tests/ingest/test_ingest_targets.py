"""Ingest targets, the storage profiles they map onto, and the engine pool.

The three checkboxes are independent, so every combination has a defined
outcome. The pool's job is to keep those outcomes apart: each storage
configuration gets its own engine and working directory, and LightRAG's
environment-driven database names are only in place while it constructs.
"""
from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from rag_ingest import ingest
from rag_ingest.strategies import engine_cache


# -------------------------------------------------------------------- plans
@pytest.mark.parametrize("minio,milvus,neo4j,profile", [
    (True, True, True, ingest.PROFILE_FULL),
    (True, True, False, ingest.PROFILE_VECTORS),
    (True, False, True, ingest.PROFILE_GRAPH),
    (True, False, False, ingest.PROFILE_ARCHIVE),
    (False, True, True, ingest.PROFILE_FULL),
    (False, True, False, ingest.PROFILE_VECTORS),
    (False, False, True, ingest.PROFILE_GRAPH),
])
def test_every_target_combination_has_a_profile(minio, milvus, neo4j, profile) -> None:
    result = ingest.plan(minio=minio, milvus=milvus, neo4j=neo4j)

    assert result.profile == profile
    assert result.targets.minio is minio
    assert result.targets.milvus is milvus
    assert result.targets.neo4j is neo4j


def test_nothing_selected_is_refused() -> None:
    with pytest.raises(ingest.IngestTargetError, match="至少选择一个"):
        ingest.plan(minio=False, milvus=False, neo4j=False)


def test_vectors_only_skips_extraction() -> None:
    assert ingest.plan(minio=False, milvus=True, neo4j=False).skip_kg is True


def test_a_graph_without_vectors_is_flagged_as_not_retrievable() -> None:
    result = ingest.plan(minio=False, milvus=False, neo4j=True)

    assert result.retrievable is False
    assert result.skip_kg is False
    assert any("重建" in warning for warning in result.warnings)


def test_archive_warns_that_no_index_is_built() -> None:
    result = ingest.plan(minio=True, milvus=False, neo4j=False)

    assert result.retrievable is False
    assert any("归档" in warning for warning in result.warnings)


def test_full_ingest_has_no_warnings() -> None:
    result = ingest.plan(minio=True, milvus=True, neo4j=True)

    assert result.warnings == []
    assert result.retrievable is True


def test_the_profile_table_and_the_planner_agree() -> None:
    """A profile with volumes must not accidentally be archive-only."""
    assert ingest.PROFILES[ingest.PROFILE_ARCHIVE][2] is False
    assert ingest.RETRIEVABLE[ingest.PROFILE_ARCHIVE] is False
    assert ingest.RETRIEVABLE[ingest.PROFILE_GRAPH] is False
    assert ingest.RETRIEVABLE[ingest.PROFILE_VECTORS] is True


# ------------------------------------------------------------- target names
def test_target_names_fall_back_to_the_configured_defaults(monkeypatch) -> None:
    secret = SimpleNamespace(
        lightrag_minio_bucket="lr-bucket", minio_bucket="base",
        milvus_database="db1", lightrag_workspace="ws")
    monkeypatch.setattr(ingest, "settings", secret)

    described = ingest.Targets().describe()

    assert described["bucket"] == "lr-bucket"
    assert described["milvus_database"] == "db1"
    assert described["milvus_workspace"] == "ws"


def test_explicit_names_win(monkeypatch) -> None:
    secret = SimpleNamespace(lightrag_minio_bucket="lr", minio_bucket="base",
                             milvus_database="db1", lightrag_workspace="ws")
    monkeypatch.setattr(ingest, "settings", secret)

    described = ingest.Targets(minio=True, bucket="other", milvus_database="db2",
                               milvus_workspace="ws2",
                               neo4j_database="neo4j").describe()

    assert described["bucket"] == "other"
    assert described["milvus_database"] == "db2"
    assert described["neo4j_database"] == "neo4j"


# --------------------------------------------------------------- environment
def test_the_database_names_are_only_set_while_constructing() -> None:
    before = {key: os.environ.get(key) for key in
              ("MILVUS_DB_NAME", "NEO4J_DATABASE", "MILVUS_WORKSPACE")}

    with engine_cache._environment("full", "db-x", "neo-x", "ws-x"):
        assert os.environ["MILVUS_DB_NAME"] == "db-x"
        assert os.environ["NEO4J_DATABASE"] == "neo-x"
        assert os.environ["MILVUS_WORKSPACE"] == "ws-x"

    after = {key: os.environ.get(key) for key in before}
    assert after == before


def test_an_empty_database_clears_the_variable_inside_the_block() -> None:
    os.environ["MILVUS_DB_NAME"] = "existing"
    try:
        with engine_cache._environment("full", "", "", ""):
            assert "MILVUS_DB_NAME" not in os.environ
        assert os.environ["MILVUS_DB_NAME"] == "existing"
    finally:
        os.environ.pop("MILVUS_DB_NAME", None)


def test_the_environment_is_restored_when_the_body_raises() -> None:
    os.environ["NEO4J_DATABASE"] = "original"
    try:
        with pytest.raises(RuntimeError):
            with engine_cache._environment("full", "db", "other", ""):
                raise RuntimeError("boom")
        assert os.environ["NEO4J_DATABASE"] == "original"
    finally:
        os.environ.pop("NEO4J_DATABASE", None)


# -------------------------------------------------------------------- pool
class FakeEngine:
    def __init__(self, working_dir=""):
        self.working_dir = working_dir
        self._started = True
        self.stopped = False

    def start(self):
        self._started = True

    def stop(self):
        self.stopped = True
        self._started = False


def test_the_pool_reuses_an_engine_for_the_same_key(monkeypatch) -> None:
    built: list[tuple] = []
    pool = ingest.EnginePool(limit=6)

    def fake_build(key):
        built.append(key)
        return FakeEngine(str(key))

    monkeypatch.setattr(pool, "_build", fake_build)

    first = pool.acquire(profile="full", milvus_database="db", neo4j_database="n",
                         workspace="ws")
    second = pool.acquire(profile="full", milvus_database="db", neo4j_database="n",
                          workspace="ws")

    assert first is second
    assert len(built) == 1


def test_a_different_database_is_a_different_engine(monkeypatch) -> None:
    """The namespace is the key: two databases are two engines, and a second
    profile on the same one reuses the first (LightRAG allows one live copy)."""
    built: list[tuple] = []
    pool = ingest.EnginePool(limit=6)
    monkeypatch.setattr(pool, "_build", lambda key: built.append(key) or FakeEngine())

    pool.acquire(profile="full", milvus_database="db1")
    pool.acquire(profile="full", milvus_database="db2")
    pool.acquire(profile="vectors", milvus_database="db1")

    assert len(built) == 2


def test_the_pool_evicts_the_least_recently_used(monkeypatch) -> None:
    pool = ingest.EnginePool(limit=2)
    monkeypatch.setattr(pool, "_build", lambda key: FakeEngine(str(key)))

    pool.acquire(profile="full", milvus_database="a")
    pool.acquire(profile="full", milvus_database="b")
    # Touch "a" so "b" becomes the eviction candidate.
    pool.acquire(profile="full", milvus_database="a")
    pool.acquire(profile="full", milvus_database="c")

    keys = [entry["milvus_database"] for entry in pool.describe()]
    assert set(keys) == {"a", "c"}


def test_an_evicted_engine_is_stopped(monkeypatch) -> None:
    pool = ingest.EnginePool(limit=1)
    engines: list[FakeEngine] = []

    def build(key):
        engine = FakeEngine(str(key))
        engines.append(engine)
        return engine

    monkeypatch.setattr(pool, "_build", build)

    pool.acquire(profile="full", milvus_database="a")
    pool.acquire(profile="full", milvus_database="b")

    assert engines[0].stopped is True
    assert engines[1].stopped is False


def test_closing_the_pool_stops_every_engine(monkeypatch) -> None:
    pool = ingest.EnginePool(limit=6)
    engines: list[FakeEngine] = []

    def build(key):
        engine = FakeEngine(str(key))
        engines.append(engine)
        return engine

    monkeypatch.setattr(pool, "_build", build)
    pool.acquire(profile="full", milvus_database="a")
    pool.acquire(profile="vectors", milvus_database="b")

    pool.close()

    assert all(engine.stopped for engine in engines)
    assert pool.describe() == []


def test_profiles_on_one_workspace_share_a_working_directory() -> None:
    """LightRAG allows one live backing file per `workspace:namespace`.

    `vectors` and `full` write different storages but own the same document and
    chunk KV rows, so two directories would make the second engine refuse to
    start with `SharedNamespaceBackingConflictError`.
    """
    a = ingest._dir_name(("db1", "neo4j", "ws"))
    b = ingest._dir_name(("db1", "neo4j", "ws"))

    assert a == b
    assert "db1" in a and "ws" in a


def test_a_different_workspace_gets_a_different_directory() -> None:
    a = ingest._dir_name(("db1", "neo4j", "ws1"))
    b = ingest._dir_name(("db1", "neo4j", "ws2"))

    assert a != b


def test_a_different_milvus_database_gets_a_different_directory() -> None:
    a = ingest._dir_name(("db1", "neo4j", "ws"))
    b = ingest._dir_name(("db2", "neo4j", "ws"))

    assert a != b


# ---------------------------------------------------------------- prechunk
def test_a_prechunked_insert_registers_its_slices_by_text_hash() -> None:
    from rag_ingest.lightrag import engine as lightrag_engine

    engine = lightrag_engine.LightRAGEngine.__new__(lightrag_engine.LightRAGEngine)
    engine._prechunk_lock = __import__("threading").Lock()
    engine._prechunked = {}

    text = "正文内容"
    key = lightrag_engine._slice_key(lightrag_engine._as_text(text))
    engine._prechunked[key] = [{"content": "甲", "tokens": 1, "chunk_order_index": 0}]

    rows = engine._make_chunking_func()(None, text, None, False, 10, 120)

    assert [row["content"] for row in rows] == ["甲"]


def test_a_different_text_falls_back_to_lightrags_chunker() -> None:
    import pytest as _pytest
    _pytest.importorskip("lightrag")
    from rag_ingest.lightrag import engine as lightrag_engine

    engine = lightrag_engine.LightRAGEngine.__new__(lightrag_engine.LightRAGEngine)
    engine._prechunk_lock = __import__("threading").Lock()
    engine._prechunked = {}

    from lightrag.utils import TiktokenTokenizer
    rows = engine._make_chunking_func()(TiktokenTokenizer(), "abcdef", None, False, 0, 120)

    assert rows and rows[0]["content"]


# ------------------------------------------------------------ job accounting
def _stub_document(monkeypatch, tmp_path):
    """A staged document whose archive write fails at the MinIO step."""
    from rag_core.shared import staging

    class FakeStaging:
        staging_dir = str(tmp_path / "staging")

        @staticmethod
        def load_chunks(doc_id):
            return [SimpleNamespace(index=0, content="正文")]

        @staticmethod
        def load_text(doc_id):
            return "正文"

        @staticmethod
        def load_manifest(doc_id):
            return {"filename": "报告.pdf", "chunker": "fixed"}

        @staticmethod
        def source_path(doc_id):
            return tmp_path / "source.pdf"

    (tmp_path / "source.pdf").write_bytes(b"%PDF")
    for name in ("load_chunks", "load_text", "load_manifest", "source_path"):
        monkeypatch.setattr(staging, name, getattr(FakeStaging, name))


def test_an_archive_failure_marks_the_item_failed(monkeypatch, tmp_path) -> None:
    """A failed write must not leave the item `running` under a `completed` job.

    `run_ingest_job` decides the job status by counting items with
    `status == "failed"`; if the failure only reached the step table, the job
    was reported as completed and the UI showed a spinner forever.
    """
    items: list[dict] = []
    monkeypatch.setattr(ingest, "update_job_item",
                        lambda job_id, doc_id, **kw: items.append(kw))
    monkeypatch.setattr(ingest, "record_job_step", lambda *a, **k: None)

    def explode(*_args, **_kwargs):
        raise RuntimeError("object key has invalid characters")

    monkeypatch.setattr(ingest, "put_bytes", explode)
    _stub_document(monkeypatch, tmp_path)
    plan = ingest.plan(minio=True, milvus=False, neo4j=False)

    with pytest.raises(RuntimeError):
        ingest.ingest_document(job_id="j1", doc_id="d1", targets=plan.targets, plan=plan)

    assert items[-1]["status"] == "failed"
    assert "invalid characters" in items[-1]["error"]


def test_a_failed_lightrag_write_marks_the_lightrag_step_failed(
        monkeypatch, tmp_path) -> None:
    """The in-flight step is `lightrag`, not `milvus`.

    A LightRAG failure used to be recorded on `milvus`, leaving `lightrag` at
    `processing` — which the UI renders as a spinner on a failed job. The step
    that was actually running is the one that must carry the error.
    """
    steps: list[tuple] = []
    monkeypatch.setattr(ingest, "update_job_item", lambda *a, **k: None)
    monkeypatch.setattr(ingest, "record_job_step",
                        lambda job_id, key, status, message="", doc_id="":
                        steps.append((key, status)))
    _stub_document(monkeypatch, tmp_path)

    def explode(*_args, **_kwargs):
        raise RuntimeError("LightRAG indexing failed: boom")

    class FakePool:
        def acquire(self, **_kwargs):
            return object()

    from rag_ingest.strategies import lightrag_graph
    monkeypatch.setattr(lightrag_graph, "engine_cache", lambda: FakePool())

    monkeypatch.setattr(ingest, "put_bytes", lambda *a, **k: "k")
    from rag_ingest.lightrag import ingest as lightrag_ingest
    monkeypatch.setattr(lightrag_ingest, "require_lightrag", lambda: None)
    monkeypatch.setattr(lightrag_ingest, "index_document_lightrag", explode)

    plan = ingest.plan(minio=True, milvus=True, neo4j=True)
    with pytest.raises(RuntimeError):
        ingest.ingest_document(job_id="j1", doc_id="d1", targets=plan.targets, plan=plan)

    assert ("lightrag", "failed") in steps
    assert ("milvus", "failed") not in steps


def test_a_successful_lightrag_write_completes_every_step(
        monkeypatch, tmp_path) -> None:
    """No step may stay at `processing` once the document is indexed."""
    steps: list[tuple] = []
    monkeypatch.setattr(ingest, "update_job_item", lambda *a, **k: None)
    monkeypatch.setattr(ingest, "record_job_step",
                        lambda job_id, key, status, message="", doc_id="":
                        steps.append((key, status)))
    _stub_document(monkeypatch, tmp_path)

    class FakePool:
        def acquire(self, **_kwargs):
            return object()

    from rag_ingest.strategies import lightrag_graph
    monkeypatch.setattr(lightrag_graph, "engine_cache", lambda: FakePool())

    def fake_index(_doc_id, _name, _doc, **kwargs):
        kwargs["progress"]("lightrag", "正在通过 LightRAG 抽取实体与关系")
        return {"chunks": 1}

    monkeypatch.setattr(ingest, "put_bytes", lambda *a, **k: "k")
    monkeypatch.setattr(ingest, "_mark_ready", lambda *a, **k: None)
    from rag_ingest.lightrag import ingest as lightrag_ingest
    monkeypatch.setattr(lightrag_ingest, "require_lightrag", lambda: None)
    monkeypatch.setattr(lightrag_ingest, "index_document_lightrag", fake_index)

    plan = ingest.plan(minio=True, milvus=True, neo4j=True)
    ingest.ingest_document(job_id="j1", doc_id="d1", targets=plan.targets, plan=plan)

    final = {}
    for key, status in steps:
        final[key] = status
    assert final == {"staging": "completed", "minio": "completed",
                     "milvus": "completed", "neo4j": "completed",
                     "lightrag": "completed"}


def test_the_chunker_callback_is_not_a_bound_method() -> None:
    """LightRAG deep-copies every constructor field via `asdict(self)`.

    A bound method carries its `self` — an engine holding `threading.Lock`s —
    so passing one as `chunking_func` crashed construction with
    "cannot pickle '_thread.lock' object". The callback must be a closure.
    """
    import copy
    from rag_ingest.lightrag import engine as lightrag_engine

    engine = lightrag_engine.LightRAGEngine.__new__(lightrag_engine.LightRAGEngine)
    engine._prechunk_lock = __import__("threading").Lock()
    engine._prechunked = {}

    callback = engine._make_chunking_func()

    assert getattr(callback, "__self__", None) is None
    copy.deepcopy(callback)  # must not raise


def test_an_illegal_milvus_database_is_sanitised_before_use() -> None:
    """`apptest-database` is rejected by Milvus; both engines must sanitise it."""
    targets = ingest.Targets(minio=False, milvus=True, neo4j=False,
                             milvus_database="apptest-database")

    assert targets.milvus_database == "apptest_database"
    assert targets.describe()["milvus_database"] == "apptest_database"


def test_the_pool_key_uses_the_sanitised_database() -> None:
    """`app-test-db` is rejected by Milvus; the key must carry the sanitised name."""
    targets = ingest.Targets(milvus_database="app-test-db")
    cache = ingest.EngineCache(limit=1)

    assert cache.key(milvus_database=targets.milvus_database)[0] == "app_test_db"


# ------------------------------------------------- engine cache on one workspace
def test_two_profiles_on_one_workspace_share_one_engine(monkeypatch) -> None:
    """A second engine on the same namespace would be refused by LightRAG.

    `vectors` and `full` write different storages but own the same document and
    chunk KV rows; LightRAG allows one live backing file per
    `workspace:namespace`, so both must find the same cached instance.
    """
    built: list[tuple] = []

    def fake_build(key):
        built.append(key)
        return SimpleNamespace(key=key)

    cache = engine_cache.EngineCache(limit=4)
    monkeypatch.setattr(cache, "_build", fake_build)

    full = cache.acquire(profile="full", milvus_database="db",
                         neo4j_database="neo4j", workspace="ws")
    vectors = cache.acquire(profile="vectors", milvus_database="db",
                            neo4j_database="neo4j", workspace="ws")

    assert full is vectors
    assert len(built) == 1


def test_the_cache_key_is_the_namespace_and_the_model_pair() -> None:
    """The profile is not part of the key: it is not part of the namespace.

    The model pair is, because an engine's binding is fixed at construction.
    """
    cache = engine_cache.EngineCache(limit=4)

    assert cache.key(milvus_database="db", neo4j_database="neo4j",
                     workspace="ws", model_pair=("chat", "embed")) \
        == ("db", "neo4j", "ws", ("chat", "embed"))


# ------------------------------------------------------ strategy dispatch
def test_the_dispatcher_runs_a_registered_strategy_without_changes(
        monkeypatch, tmp_path) -> None:
    """Registering a strategy is the whole extension mechanism.

    The dispatcher must not know the name `probe`: it looks the strategy up,
    hands it one request, and records what came back.
    """
    from rag_ingest import strategies
    from rag_ingest.strategies.base import IndexResult

    _stub_document(monkeypatch, tmp_path)
    # This test proves dispatch; the archive write is storage, not dispatch, and
    # stubbing it keeps the suite off a live gateway (AGENTS.md: contract tests
    # with fakes, not live services).
    monkeypatch.setattr(ingest, "_archive", lambda *a, **k: None)
    items: list[dict] = []
    monkeypatch.setattr(ingest, "update_job_item",
                        lambda job_id, doc_id, **kw: items.append(kw))
    monkeypatch.setattr(ingest, "record_job_step", lambda *a, **k: None)

    seen: dict = {}

    class Probe:
        name = "probe"
        engine = "native"

        def index(self, request, progress=None):
            seen["request"] = request
            return IndexResult(doc_id=request.doc_id, indexed=True, chunks=1,
                               profile="archive")

    strategies.register(Probe())
    try:
        # A non-archive profile: `archive` writes no index and therefore runs no
        # strategy, so it could not prove dispatch.
        plan = ingest.plan(minio=True, milvus=True, neo4j=False)
        result = ingest.ingest_document(job_id="j1", doc_id="d1",
                                        targets=plan.targets, plan=plan,
                                        strategy="probe")
    finally:
        strategies.unregister("probe")

    assert seen["request"].doc_id == "d1"
    assert seen["request"].chunks == ["正文"]
    assert result["indexed"] is True
    assert result["chunks"] == 1
    assert items[-1]["status"] == "completed"


def test_an_unknown_strategy_name_is_refused(monkeypatch, tmp_path) -> None:
    """A typo must fail the item, not silently index by profile."""
    _stub_document(monkeypatch, tmp_path)
    monkeypatch.setattr(ingest, "update_job_item", lambda *a, **k: None)
    monkeypatch.setattr(ingest, "record_job_step", lambda *a, **k: None)
    plan = ingest.plan(minio=True, milvus=True, neo4j=False)

    with pytest.raises(KeyError, match="no such strategy"):
        ingest.ingest_document(job_id="j1", doc_id="d1", targets=plan.targets,
                               plan=plan, strategy="typo")


def test_the_default_strategy_is_chosen_from_the_profile() -> None:
    """Without a name, the profile picks the strategy that owns it."""
    assert ingest.strategy_for(ingest.PROFILE_ARCHIVE) == "none"
    assert ingest.strategy_for(ingest.PROFILE_FULL) == "lightrag-graph"
    assert ingest.strategy_for(ingest.PROFILE_VECTORS) == "lightrag-graph"
    assert ingest.strategy_for(ingest.PROFILE_GRAPH) == "lightrag-graph"


def test_a_non_archive_profile_without_a_strategy_is_refused(monkeypatch, tmp_path) -> None:
    """Returning None would report a half-done ingest as success.

    `ingest_document` always resolves a strategy, so this guards the helper
    itself: archived but unindexed must never look like a completed write.
    """
    _stub_document(monkeypatch, tmp_path)
    monkeypatch.setattr(ingest, "_archive", lambda *a, **k: None)
    monkeypatch.setattr(ingest, "update_job_item", lambda *a, **k: None)
    monkeypatch.setattr(ingest, "record_job_step", lambda *a, **k: None)
    plan = ingest.plan(minio=True, milvus=True, neo4j=False)

    with pytest.raises(RuntimeError, match="needs a strategy"):
        ingest._write_targets("j1", "d1", [SimpleNamespace(index=0, content="x")],
                              "x", {"filename": "a.md"}, plan.targets, plan,
                              lambda *a, **k: None)


def test_marking_a_document_ready_records_which_engine_wrote_it(monkeypatch) -> None:
    """The row must name the engine that indexed it.

    A staging document's row is created by the split route without an `engine`,
    so the column holds its `'native'` default. Nothing updated it afterwards,
    which left a LightRAG-indexed document claiming to be native: reindex and
    delete both branch on that column and would reach for the wrong stores.
    """
    writes: dict = {}

    class Capture:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params):
            writes["sql"] = sql
            writes["params"] = params

    monkeypatch.setattr(ingest, "connection", lambda: Capture())
    plan = ingest.plan(minio=True, milvus=True, neo4j=True)

    ingest._mark_ready("doc1", plan, plan.targets, [1, 2, 3], {"filename": "a.md"},
                       indexed=True, collection="lightrag_chunks_x_1024d",
                       engine="lightrag")

    # An upsert: the row is inserted when absent and updated on conflict, so the
    # column list (values) and the SET list must both carry the engine.
    assert "engine" in writes["sql"]
    assert "lightrag" in writes["params"], writes["params"]


def test_the_selected_engine_picks_the_strategy() -> None:
    """`native` writes the workbench collection; `lightrag` writes the graph.

    Regression: `strategy_for` returned `lightrag-graph` for every profile, so
    `char-chunk` — the only writer of `MILVUS_COLLECTION` — was never selected.
    The chat page's native branch then read an empty collection and answered
    「知识库中还没有可用的相关内容」 however many documents had been ingested.
    """
    assert ingest.strategy_for(ingest.PROFILE_FULL, "native") == "char-chunk"
    assert ingest.strategy_for(ingest.PROFILE_FULL, "lightrag") == "lightrag-graph"
    # Spelling and case must not matter; the setting is user-editable.
    assert ingest.strategy_for(ingest.PROFILE_FULL, "  NATIVE ") == "char-chunk"
    # An archive writes no index whichever engine is selected.
    assert ingest.strategy_for(ingest.PROFILE_ARCHIVE, "native") == "none"
    # `None` keeps the LightRAG default, so an older caller is unchanged.
    assert ingest.strategy_for(ingest.PROFILE_FULL) == "lightrag-graph"


def test_ingest_document_passes_the_engine_to_the_strategy(monkeypatch, tmp_path) -> None:
    """The engine must reach the dispatcher, not stop at the job row.

    It is threaded route → job runner → `ingest_document`; a break anywhere in
    that chain silently sends a `native` job to the LightRAG graph.
    """
    from rag_ingest import strategies

    seen: dict = {}

    class Probe:
        name = "probe"
        engine = "native"

        def index(self, request, progress=None):
            seen["engine"] = self.engine
            from rag_ingest.strategies.base import IndexResult
            return IndexResult(doc_id=request.doc_id, indexed=True, chunks=1,
                               profile=request.profile)

    strategies.register(Probe())
    monkeypatch.setattr(ingest, "strategy_for",
                        lambda profile, engine=None: (seen.update(engine=engine),
                                                      "probe")[1])

    plan = ingest.plan(minio=True, milvus=True, neo4j=False)
    try:
        ingest.ingest_document(job_id="j1", doc_id="d-missing", targets=plan.targets,
                               plan=plan, engine="native")
    except Exception:
        # The staging read fails for a doc that was never split; what matters is
        # that the engine reached `strategy_for` before that.
        pass

    assert seen.get("engine") == "native"
