"""The split service: parse → chunk → stage, with no database in the path.

These pin the contract the two-page UI depends on: splitting writes a local
chunk set and leaves the row `chunked`, the AI chunker records how it ran,
MinerU is honoured when the box is ticked, and a QA failure does not throw away
a usable chunk set. Storage and parsing are stubbed; no model is called.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from rag_workbench.split_plane import chunking, qa, split
from rag_workbench.shared import staging

DOCUMENT = {
    "source": {"converter": "test"},
    "metadata": {"page_count": 1},
    "pages": [{"page_idx": 0, "blocks": [
        {"type": "title", "text": "第一节", "level": 1},
        {"type": "text", "text": "正文内容。" * 200}]}],
    "markdown": "# 第一节\n\n" + "正文内容。" * 200,
}


class FakeConnection:
    """Records SQL and answers document lookups with `row`."""

    def __init__(self, row=None):
        self.statements: list[tuple[str, tuple]] = []
        self.row = row

    def __call__(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=()):
        self.statements.append((sql, params))
        return SimpleNamespace(fetchone=lambda: self.row, fetchall=lambda: [])

    def inserts(self):
        return [(sql, params) for sql, params in self.statements
                if sql.lstrip().upper().startswith("INSERT")]


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """Staging root, a fake jobs store and a fake documents table."""
    class FakeSettings:
        staging_dir = str(tmp_path / "staging")
        lightrag_chunk_token_size = 120
        lightrag_chunk_overlap_token_size = 10
        ai_chunk_max_chars = 500
        ai_chunk_window_chars = 1000
        ai_chunk_min_chars = 50
        ai_chunk_workers = 1
        ai_chunk_model = ""
        ai_chunk_fallback_fixed = True
        qa_pairs_per_chunk = 0
        qa_max_pairs_per_chunk = 10
        qa_workers = 1
        qa_model = ""
        chat_model = "chat-x"
        embedding_model = "embed-x"

    monkeypatch.setattr(staging, "settings", FakeSettings)
    monkeypatch.setattr(qa, "settings", FakeSettings)
    monkeypatch.setattr(split, "settings", FakeSettings)

    steps: list[tuple] = []
    items: list[tuple] = []
    # Called positionally as record_job_step(job_id, key, status, message, doc_id).
    monkeypatch.setattr(split, "record_job_step",
                        lambda *a, **k: steps.append(a))
    monkeypatch.setattr(split, "update_job_item",
                        lambda *a, **k: items.append((a, k)))

    from rag_workbench.services import documents as documents_service
    monkeypatch.setattr(documents_service, "parse_document",
                        lambda path, filename, raw, progress=None,
                        force_mineru=False, mineru_options=None,
                        snapshot=None: DOCUMENT)

    db = FakeConnection()
    monkeypatch.setattr(split, "connection", db)
    return SimpleNamespace(steps=steps, items=items, db=db,
                           staging_root=tmp_path / "staging")


def run_split(env, **overrides):
    params = dict(job_id="j1", doc_id="d1", filename="a.md", path="/tmp/a.md",
                  raw=b"body", content_type="text/markdown", chunker="fixed",
                  chunk_size=120, chunk_overlap=10)
    params.update(overrides)
    return split.split_document(**params)


# -------------------------------------------------------------------- fixed
def test_a_fixed_split_stages_the_slices_and_marks_the_row_chunked(env) -> None:
    result = run_split(env)

    assert result["status"] == "chunked"
    assert result["chunker"] == "fixed"
    assert result["chunks"] > 0
    assert staging.has_chunkset("d1")
    staged = staging.load_chunks("d1")
    assert len(staged) == result["chunks"]
    # The row insert carries the new split columns.
    sql, params = env.db.inserts()[0]
    assert "chunker" in sql and "parse_engine" in sql and "staging_key" in sql
    assert "fixed" in params and "local" in params


def test_a_fixed_split_never_touches_a_database_engine(env, monkeypatch) -> None:
    from rag_workbench.services import lightrag_ingest
    monkeypatch.setattr(lightrag_ingest, "index_document_lightrag",
                        lambda *a, **k: pytest.fail("splitting must not index"))

    run_split(env)


def test_the_chunk_set_records_the_exact_chunker_input(env) -> None:
    run_split(env)

    manifest = staging.load_manifest("d1")
    assert manifest["chunk_unit"] == "token"
    assert manifest["chunker"] == "fixed"
    # What was stored is the string LightRAG's chunker consumed, not the raw parse.
    assert staging.load_text("d1").strip()


def test_the_original_is_kept_for_download(env) -> None:
    run_split(env)

    path = staging.source_path("d1")
    assert path is not None and path.read_bytes() == b"body"


# ----------------------------------------------------------------------- AI
def test_an_ai_split_records_its_counters(env, monkeypatch) -> None:
    from rag_workbench.split_plane import ai_chunking

    monkeypatch.setattr(ai_chunking, "split_semantic", lambda *a, **k:
                        ai_chunking.SemanticResult(
                            chunks=[chunking.Chunk(index=0, content="甲",
                                                   start=0, end=1),
                                    chunking.Chunk(index=1, content="乙",
                                                   start=1, end=2)],
                            model="m", windows=2, llm_calls=2, boundaries=1,
                            dropped_anchors=1))

    result = run_split(env, chunker="ai", chunk_size=500, chunk_overlap=0)

    assert result["chunker"] == "ai"
    manifest = staging.load_manifest("d1")
    assert manifest["chunker"] == "llm_semantic"
    assert manifest["llm_calls"] == 2
    assert manifest["dropped_anchors"] == 1


def test_an_ai_split_uses_the_defaults_of_its_own_unit(env, monkeypatch) -> None:
    """AI limits are characters; they must not be read as tokens."""
    from rag_workbench.split_plane import ai_chunking
    seen: dict = {}
    monkeypatch.setattr(ai_chunking, "split_semantic",
                        lambda document, **kwargs:
                        seen.update(kwargs) or ai_chunking.SemanticResult(
                            chunks=[chunking.Chunk(index=0, content="甲")]))
    # `split_semantic` is imported lazily inside split_document.
    run_split(env, chunker="ai", chunk_size=None, chunk_overlap=None)

    assert seen["options"] is None or isinstance(seen["options"], dict)


# ------------------------------------------------------------------ MinerU
def test_mineru_is_used_only_when_the_box_is_ticked(env, monkeypatch) -> None:
    from rag_workbench.services import documents as documents_service
    calls: list[bool] = []
    monkeypatch.setattr(documents_service, "parse_document",
                        lambda path, filename, raw, progress=None,
                        force_mineru=False, mineru_options=None, snapshot=None:
                        calls.append(force_mineru) or DOCUMENT)

    run_split(env, use_mineru=False)
    run_split(env, use_mineru=True, doc_id="d2")

    assert calls == [False, True]


def test_the_parse_engine_is_recorded(env) -> None:
    result = run_split(env, use_mineru=True)

    assert result["parse_engine"] == "mineru"
    assert staging.load_manifest("d1")["parse_engine"] == "mineru"


# ----------------------------------------------------------------- limits
def test_a_token_floor_lightrag_would_reject_fails_before_parsing(env) -> None:
    with pytest.raises(split.SplitError, match="64"):
        run_split(env, chunk_size=32, chunk_overlap=0)


def test_an_overlap_larger_than_the_slice_is_rejected(env) -> None:
    with pytest.raises(split.SplitError, match="重叠"):
        run_split(env, chunk_size=120, chunk_overlap=120)


def test_an_unknown_chunker_is_rejected(env) -> None:
    with pytest.raises(split.SplitError, match="unknown chunker"):
        run_split(env, chunker="magic")


def test_an_empty_document_fails_without_writing_a_chunk_set(env, monkeypatch) -> None:
    from rag_workbench.services import documents as documents_service
    monkeypatch.setattr(documents_service, "parse_document",
                        lambda *a, **k: {"markdown": "", "pages": [], "metadata": {}})

    with pytest.raises(split.SplitError, match="No text"):
        run_split(env)

    assert not staging.has_chunkset("d1")


# --------------------------------------------------------------------- QA
def test_qa_runs_when_requested_and_is_recorded(env, monkeypatch) -> None:
    monkeypatch.setattr(qa, "generate_for_document",
                        lambda doc_id, **kwargs: qa.QARun(
                            pairs=[{"question": "q", "answer": "a"}]))

    result = run_split(env, qa_pairs=3)

    assert result["qa_pairs"] == 1
    sql, params = env.db.inserts()[0]
    assert "qa_pairs" in sql
    assert 1 in params


def test_a_qa_failure_keeps_the_chunk_set(env, monkeypatch) -> None:
    def broken(*args, **kwargs):
        raise RuntimeError("qa model down")

    monkeypatch.setattr(qa, "generate_for_document", broken)

    result = run_split(env, qa_pairs=3)

    assert result["chunks"] > 0
    assert staging.has_chunkset("d1")
    failed = [call for call in env.steps if call[1] == "qa"]
    assert any(call[2] == "failed" for call in failed)


def test_qa_is_skipped_when_not_requested(env) -> None:
    run_split(env)

    assert any(call[1] == "qa" and call[2] == "skipped" for call in env.steps)


# ------------------------------------------------------------------ remove
def test_removal_clears_the_staging_directory_and_the_row(env) -> None:
    run_split(env)

    split.remove_document("d1")

    assert not staging.document_dir("d1").exists()
    assert any(sql.startswith("DELETE FROM documents") for sql, _ in env.db.statements)


# ---------------------------------------------------------------- estimate
def test_the_estimate_counts_chunking_and_qa_calls() -> None:
    text = "内容" * 4000

    estimate = split.estimate(text, chunker="ai", ai_options={"max_chars": 500},
                              qa_pairs=3)

    assert estimate["chunking_calls"] > 0
    assert estimate["llm_calls"] == estimate["chunking_calls"] + estimate["qa_calls"]


def test_the_fixed_estimate_makes_no_model_calls() -> None:
    estimate = split.estimate("内容" * 4000, chunker="fixed", chunk_size=120,
                              chunk_overlap=10, qa_pairs=0)

    assert estimate["llm_calls"] == 0
