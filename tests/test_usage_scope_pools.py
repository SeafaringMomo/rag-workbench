"""Nested worker pools must inherit the caller's usage scope.

The chunk and QA pools are created *inside* a scoped task, and
`ThreadPoolExecutor.submit()` does not copy context variables. Without an
explicit copy the AI-chunking and QA model calls -- the bulk of the split
domain's usage -- are recorded as `other`, which makes the per-domain totals
wrong in exactly the place they matter.

A single `Context` object cannot be entered by two threads at once
(`RuntimeError: cannot enter context`), so each submission takes its own
snapshot.
"""
from __future__ import annotations

import contextvars
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from rag_workbench.core import usage_scope


def test_submit_without_a_copy_loses_the_scope() -> None:
    """The behaviour this module exists to compensate for."""
    seen: list[str] = []

    def probe() -> None:
        seen.append(usage_scope.current_domain())

    with usage_scope.scoped("split", "sp_1"):
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(probe).result()

    assert seen == ["other"]


def test_a_shared_context_cannot_be_entered_concurrently() -> None:
    """Why each submission needs its own snapshot rather than one shared."""
    import time

    with usage_scope.scoped("split", "sp_1"):
        ctx = contextvars.copy_context()

    def slow() -> str:
        time.sleep(0.01)
        return usage_scope.current_domain()

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(ctx.run, slow) for _ in range(8)]

    with pytest.raises(RuntimeError, match="already entered"):
        [f.result() for f in futures]


def test_a_per_submission_copy_carries_the_scope() -> None:
    def slow() -> str:
        return usage_scope.current_domain()

    with usage_scope.scoped("split", "sp_1"):
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(contextvars.copy_context().run, slow)
                       for _ in range(8)]
        seen = [f.result() for f in futures]

    assert set(seen) == {"split"}


# ------------------------------------------------------------------ the pools
@pytest.fixture()
def fake_registry(monkeypatch):
    """A registry whose chat call records the domain it ran under."""
    seen: list[str] = []

    class FakeRegistry:
        def chat(self, model, messages, task=None, **options):
            seen.append(usage_scope.current_domain())
            return SimpleNamespace(choices=[SimpleNamespace(
                message=SimpleNamespace(content='{"pairs":[]}'))])

    import rag_workbench.core.model_registry as registry_module
    monkeypatch.setattr(registry_module, "registry", FakeRegistry())
    return seen


@pytest.fixture()
def qa_env(tmp_path, monkeypatch):
    from rag_workbench.split_plane import qa
    from rag_workbench.shared import staging

    class FakeSettings:
        staging_dir = str(tmp_path / "staging")
        qa_pairs_per_chunk = 3
        qa_max_pairs_per_chunk = 10
        qa_workers = 2
        qa_model = ""
        chat_model = "chat-x"

    monkeypatch.setattr(staging, "settings", FakeSettings)
    monkeypatch.setattr(qa, "settings", FakeSettings)
    monkeypatch.setattr(qa, "_write", lambda *a, **k: None)
    return qa


def test_qa_generation_records_the_split_domain(qa_env, fake_registry) -> None:
    from rag_workbench.split_plane.chunking import Chunk

    chunks = [Chunk(index=i, content=f"内容{i}" * 60) for i in range(4)]

    with usage_scope.scoped("split", "sp_2"):
        qa_env.generate_for_document("d1", pairs_per_chunk=1, chunks=chunks,
                                     workers=2, filename="a.md")

    assert fake_registry and set(fake_registry) == {"split"}


def test_ai_chunking_records_the_split_domain(monkeypatch, fake_registry) -> None:
    """The window pool inside the semantic splitter, same requirement."""
    from rag_workbench.split_plane import ai_chunking

    document = {
        "source": {"converter": "test"},
        "metadata": {},
        "pages": [{"page_idx": 0, "blocks": [
            {"type": "text", "text": "正文内容。" * 400}]}],
        "markdown": "正文内容。" * 400,
    }
    # The model returns no anchors: the splitter then falls back, but the call
    # still happens and is what this test is about.
    monkeypatch.setattr(ai_chunking, "_locate",
                        lambda *a, **k: ([], []))
    monkeypatch.setattr(ai_chunking, "_apply_boundaries",
                        lambda offsets, text: [], raising=False)

    with usage_scope.scoped("split", "sp_3"):
        try:
            ai_chunking.split_semantic(
                document, text=document["markdown"],
                options={"workers": 2, "window_chars": 600,
                         "max_chars": 400, "min_chars": 50,
                         "fallback_fixed": False})
        except Exception:
            # A fallback failure is fine; the model call already happened.
            pass

    assert fake_registry and set(fake_registry) == {"split"}


# ------------------------------------------------- the job runners open a scope
def _run_inline(monkeypatch, module, name: str):
    """Swap a module's pool for an inline executor and run the submitted body.

    The runners submit to a `ThreadPoolExecutor`, whose `submit()` does not copy
    contextvars -- the point of the test is that the *body* opens the scope
    itself rather than inheriting one.
    """
    from concurrent.futures import ThreadPoolExecutor as _Pool

    class Inline:
        def submit(self, fn, *args, **kwargs):
            return _Pool(max_workers=1).submit(fn, *args, **kwargs)

    monkeypatch.setattr(module, name, Inline())


def test_a_split_job_records_the_split_domain(monkeypatch) -> None:
    """Without this the split page's token card would always read zero."""
    from rag_workbench.api.routes import split as split_routes
    from rag_workbench.core import usage_store

    seen: list[tuple[str, str]] = []
    monkeypatch.setattr(split_routes, "split_service",
                        SimpleNamespace(split_document=lambda **kw: seen.append(
                            (usage_scope.current_domain(),
                             usage_scope.current_job_id()))))
    monkeypatch.setattr(split_routes, "update_job", lambda *a, **k: None)
    monkeypatch.setattr(split_routes, "_close_job", lambda *a, **k: None)
    monkeypatch.setattr(usage_store, "update_job", lambda *a, **k: None)
    _run_inline(monkeypatch, split_routes, "split_pool")

    split_routes.run_split_job(
        job_id="j1", doc_id="d1", path="/nonexistent", filename="a.md",
        payload=b"", content_type="text/markdown", chunker="fixed", size=100,
        overlap=0, ai_options=None, use_mineru=False, qa_pairs=0, qa_model=None)

    assert seen == [("split", "j1")]


def test_an_ingest_job_records_the_ingest_domain(monkeypatch) -> None:
    from rag_workbench.api.routes import ingest as ingest_routes
    from rag_workbench.core import usage_store

    seen: list[tuple[str, str]] = []

    def fake_ingest(**kw):
        seen.append((usage_scope.current_domain(), usage_scope.current_job_id()))

    monkeypatch.setattr(ingest_routes.ingest, "ingest_document", fake_ingest)
    monkeypatch.setattr(ingest_routes, "get_job", lambda job_id: {"items": []})
    monkeypatch.setattr(usage_store, "get_job", lambda job_id: {"items": []})
    monkeypatch.setattr(ingest_routes, "update_job", lambda *a, **k: None)

    ingest_routes.run_ingest_job("j2", ["d1", "d2"], SimpleNamespace(), SimpleNamespace())

    assert seen == [("ingest", "j2"), ("ingest", "j2")]


def test_the_job_usage_rows_name_their_job() -> None:
    """`usage_for_job` is what the page reads; the rows must carry the id."""
    from rag_workbench.core import usage_store
    import tempfile, pathlib

    with tempfile.TemporaryDirectory() as tmp:
        settings = SimpleNamespace(database_path=str(pathlib.Path(tmp) / "l.sqlite3"))
        original = usage_store.settings
        usage_store.settings = settings
        try:
            usage_store.init_db()
            with usage_scope.scoped("split", "j9"):
                usage_store.record_usage("m1", "chunking", input_tokens=5,
                                         output_tokens=3)
            assert usage_store.usage_for_job("j9")["total_tokens"] == 8
            assert usage_store.usage_for_job("other")["calls"] == 0
        finally:
            usage_store.settings = original
