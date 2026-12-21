"""The usage ledger gains a domain column and a job id.

Before the split, every model call landed in one undifferentiated stream, so
the split and ingest pages had no way to show their own token totals. These
tests pin the two columns that make the domain addressable, and the one-shot
backfill that labels the rows written before the columns existed.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from rag_workbench.core import usage_store


@pytest.fixture()
def ledger(tmp_path, monkeypatch):
    fake = SimpleNamespace(database_path=str(tmp_path / "usage.sqlite3"))
    monkeypatch.setattr(usage_store, "settings", fake)
    usage_store.init_db()
    return fake


def _legacy_ledger(tmp_path, monkeypatch, tasks: list[str]) -> None:
    """A database written by the code before the domain column existed.

    The migration only runs against a real legacy schema: a fresh database
    already has the columns and version 1, so there is nothing to backfill.
    """
    import sqlite3

    path = tmp_path / "usage.sqlite3"
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE usage (
            id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL,
            model TEXT NOT NULL, task TEXT NOT NULL,
            input_tokens INTEGER NOT NULL DEFAULT 0,
            output_tokens INTEGER NOT NULL DEFAULT 0,
            total_tokens INTEGER NOT NULL DEFAULT 0,
            latency_ms INTEGER NOT NULL DEFAULT 0, success INTEGER NOT NULL,
            estimated INTEGER NOT NULL DEFAULT 0, error TEXT
        );
    """)
    for task in tasks:
        db.execute("INSERT INTO usage(created_at,model,task,total_tokens,success) "
                   "VALUES('2026-01-01T00:00:00+00:00','m',?,1,1)", (task,))
    db.commit()
    db.close()

    fake = SimpleNamespace(database_path=str(path))
    monkeypatch.setattr(usage_store, "settings", fake)


def _rows():
    with usage_store.connection() as db:
        return [dict(r) for r in db.execute(
            "SELECT model, task, domain, job_id FROM usage ORDER BY id")]


def test_record_usage_writes_the_domain_and_job_id(ledger) -> None:
    usage_store.record_usage("m1", "chunking", input_tokens=10, output_tokens=5,
                             domain="split", job_id="sp_1")

    row = _rows()[0]
    assert row["domain"] == "split"
    assert row["job_id"] == "sp_1"


def test_record_usage_defaults_to_other(ledger) -> None:
    usage_store.record_usage("m1", "health")

    assert _rows()[0]["domain"] == "other"


def test_record_usage_keeps_the_existing_columns(ledger) -> None:
    usage_store.record_usage("m1", "chunking", input_tokens=10, output_tokens=5,
                             latency_ms=42, domain="split")

    with usage_store.connection() as db:
        row = dict(db.execute(
            "SELECT input_tokens, output_tokens, total_tokens, latency_ms "
            "FROM usage").fetchone())

    assert row == {"input_tokens": 10, "output_tokens": 5,
                   "total_tokens": 15, "latency_ms": 42}


def test_historical_rows_are_backfilled_from_the_task(tmp_path, monkeypatch) -> None:
    _legacy_ledger(tmp_path, monkeypatch, ["qa"])

    usage_store.init_db()

    assert _rows()[0]["domain"] == "split"


def test_the_backfill_covers_every_known_task(tmp_path, monkeypatch) -> None:
    _legacy_ledger(tmp_path, monkeypatch,
                   ["chunking", "qa", "lightrag", "chat", "rag_chat",
                    "embedding", "health"])

    usage_store.init_db()

    assert {row["task"]: row["domain"] for row in _rows()} == {
        "chunking": "split", "qa": "split",
        "lightrag": "ingest",
        "chat": "chat", "rag_chat": "chat", "embedding": "chat",
        "health": "other",
    }


def test_a_legacy_row_keeps_its_other_columns(tmp_path, monkeypatch) -> None:
    _legacy_ledger(tmp_path, monkeypatch, ["chunking"])

    usage_store.init_db()

    with usage_store.connection() as db:
        row = dict(db.execute("SELECT model, total_tokens, success FROM usage").fetchone())

    assert row == {"model": "m", "total_tokens": 1, "success": 1}


def test_backfill_does_not_rewrite_a_row_twice(ledger) -> None:
    usage_store.record_usage("m", "chat", domain="chat")

    usage_store.init_db()

    assert _rows()[0]["domain"] == "chat"


def test_an_explicit_domain_survives_a_later_init(ledger) -> None:
    usage_store.record_usage("m", "qa", domain="other")

    usage_store.init_db()

    # The version guard, not the task name, decides: a caller that labelled a
    # row deliberately must not have it relabelled by a restart.
    assert _rows()[0]["domain"] == "other"


# --------------------------------------------------------------- the scope
def test_scoped_sets_the_domain_for_nested_calls(ledger) -> None:
    from rag_workbench.core import usage_scope

    with usage_scope.scoped("split", "sp_9"):
        usage_store.record_usage("m", "chunking")

    row = _rows()[0]
    assert (row["domain"], row["job_id"]) == ("split", "sp_9")


def test_scope_is_restored_after_the_block(ledger) -> None:
    from rag_workbench.core import usage_scope

    with usage_scope.scoped("split", "sp_9"):
        pass
    usage_store.record_usage("m", "chat")

    assert _rows()[0]["domain"] == "other"


def test_an_explicit_domain_wins_over_the_scope(ledger) -> None:
    from rag_workbench.core import usage_scope

    with usage_scope.scoped("split", "sp_9"):
        usage_store.record_usage("m", "lightrag", domain="ingest")

    assert _rows()[0]["domain"] == "ingest"


def test_scopes_do_not_leak_into_each_other(ledger) -> None:
    from rag_workbench.core import usage_scope

    with usage_scope.scoped("split", "sp_1"):
        with usage_scope.scoped("ingest", "in_2"):
            usage_store.record_usage("m", "lightrag")
        usage_store.record_usage("m", "chunking")

    assert [(r["domain"], r["job_id"]) for r in _rows()] == [
        ("ingest", "in_2"), ("split", "sp_1")]


def test_a_domain_defaults_to_other_when_empty(ledger) -> None:
    from rag_workbench.core import usage_scope

    with usage_scope.scoped("", ""):
        usage_store.record_usage("m", "chunking")

    assert _rows()[0]["domain"] == "other"


def test_two_ledgers_do_not_share_tables(tmp_path) -> None:
    """The split service's jobs must not appear in the control plane's list."""
    from rag_workbench.core import ledger

    a = str(tmp_path / "a.sqlite3")
    b = str(tmp_path / "b.sqlite3")
    ledger.init_db(a)
    ledger.init_db(b)
    with ledger.connection(a) as db:
        db.execute("INSERT INTO jobs(id,kind,status,params,result,message,"
                   "created_at,updated_at) VALUES('j1','split','queued','{}','{}','','t','t')")
    with ledger.connection(b) as db:
        assert db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0


def test_an_explicit_path_wins_over_configure(tmp_path) -> None:
    """A service configures one file; a test may still open another."""
    from rag_workbench.core import ledger

    configured = str(tmp_path / "configured.sqlite3")
    ledger.configure(configured)
    try:
        ledger.init_db()
        assert tmp_path.joinpath("configured.sqlite3").exists()
    finally:
        ledger._configured = None


def test_a_ledger_path_is_required() -> None:
    """Silently opening `""` would create a file where the process runs."""
    from rag_workbench.core import ledger

    ledger._configured = None
    try:
        import pytest
        with pytest.raises(RuntimeError, match="no ledger path"):
            with ledger.connection():
                pass
    finally:
        ledger._configured = None
