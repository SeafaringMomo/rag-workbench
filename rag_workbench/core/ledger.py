"""One SQLite ledger per service, with the same schema.

Each process owns its own file: the control plane keeps `usage.sqlite3` (the
token ledger, the `documents` table and its own jobs), `rag-split` keeps
`split.sqlite3` and `rag-ingest` keeps `ingest.sqlite3`. The jobs tables are
identical because the three processes report progress in the same shape, while
the files are separate so a split job cannot appear in the control plane's list
and one process cannot block another on a SQLite write lock.

The schema below is `usage_store`'s, moved here unchanged; this module owns the
file, `usage_store` owns what is written to it. `configure(path)` exists for the
two services, which run the same store code against their own file; the control
plane never calls it, because its path comes from `settings.database_path`.
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager

_configured: str | None = None


def configure(path: str) -> None:
    """Point this process at `path` (the two services call this at startup)."""
    global _configured
    _configured = path


def configured_path() -> str | None:
    return _configured


def _migrate(db: sqlite3.Connection) -> None:
    db.executescript("""
    CREATE TABLE IF NOT EXISTS usage (
        id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL,
        model TEXT NOT NULL, task TEXT NOT NULL, input_tokens INTEGER NOT NULL DEFAULT 0,
        output_tokens INTEGER NOT NULL DEFAULT 0, total_tokens INTEGER NOT NULL DEFAULT 0,
        latency_ms INTEGER NOT NULL DEFAULT 0, success INTEGER NOT NULL,
        estimated INTEGER NOT NULL DEFAULT 0, error TEXT
    );
    CREATE TABLE IF NOT EXISTS documents (
        id TEXT PRIMARY KEY, name TEXT NOT NULL, object_key TEXT, sha256 TEXT NOT NULL,
        status TEXT NOT NULL, chunks INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL,
        error TEXT, chunk_size INTEGER NOT NULL DEFAULT 900,
        chunk_overlap INTEGER NOT NULL DEFAULT 120,
        embedding_model TEXT NOT NULL DEFAULT '', collection_name TEXT NOT NULL DEFAULT '',
        engine TEXT NOT NULL DEFAULT 'native', bucket TEXT NOT NULL DEFAULT '',
        chunkset_key TEXT NOT NULL DEFAULT ''
    );
    CREATE TABLE IF NOT EXISTS app_settings (
        key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS ingest_tasks (
        id TEXT PRIMARY KEY, filename TEXT NOT NULL, status TEXT NOT NULL,
        current_step TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        details TEXT NOT NULL DEFAULT '[]', error TEXT, document_id TEXT
    );
    CREATE TABLE IF NOT EXISTS conversions (
        id TEXT PRIMARY KEY, batch_id TEXT NOT NULL DEFAULT '',
        filename TEXT NOT NULL, status TEXT NOT NULL,
        stage TEXT NOT NULL DEFAULT '', message TEXT NOT NULL DEFAULT '',
        converter TEXT NOT NULL DEFAULT '', object_key TEXT NOT NULL DEFAULT '',
        json_key TEXT NOT NULL DEFAULT '', md_key TEXT NOT NULL DEFAULT '',
        sha256 TEXT NOT NULL DEFAULT '', page_count INTEGER NOT NULL DEFAULT 0,
        block_count INTEGER NOT NULL DEFAULT 0, char_count INTEGER NOT NULL DEFAULT 0,
        image_count INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        error TEXT, document_id TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_conversions_batch ON conversions(batch_id);
    -- One row per split/ingest/QA run. `jobs` is the new task model; the
    -- older `ingest_tasks` table stays for the endpoints it still serves.
    CREATE TABLE IF NOT EXISTS jobs (
        id TEXT PRIMARY KEY, kind TEXT NOT NULL, status TEXT NOT NULL,
        params TEXT NOT NULL DEFAULT '{}', result TEXT NOT NULL DEFAULT '{}',
        message TEXT NOT NULL DEFAULT '', error TEXT,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS job_items (
        id TEXT PRIMARY KEY, job_id TEXT NOT NULL, doc_id TEXT NOT NULL,
        filename TEXT NOT NULL DEFAULT '', status TEXT NOT NULL,
        message TEXT NOT NULL DEFAULT '',
        progress_done INTEGER NOT NULL DEFAULT 0,
        progress_total INTEGER NOT NULL DEFAULT 0,
        error TEXT
    );
    CREATE TABLE IF NOT EXISTS job_steps (
        id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL,
        doc_id TEXT NOT NULL DEFAULT '', key TEXT NOT NULL,
        status TEXT NOT NULL, message TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_jobs_kind ON jobs(kind, created_at);
    CREATE INDEX IF NOT EXISTS idx_job_items_job ON job_items(job_id);
    CREATE INDEX IF NOT EXISTS idx_job_steps_job ON job_steps(job_id);
    """)
    # Usage domains: `split`, `ingest`, `chat`, `other`. The split and
    # ingest processes keep their own ledgers, so a domain is what lets the
    # two pages show separate token totals. `job_id` attributes a call to
    # the run that made it, which a time window cannot do once two jobs
    # overlap.
    usage_columns = {row[1] for row in db.execute("PRAGMA table_info(usage)")}
    if "domain" not in usage_columns:
        db.execute("ALTER TABLE usage ADD COLUMN domain TEXT NOT NULL DEFAULT 'other'")
    if "job_id" not in usage_columns:
        db.execute("ALTER TABLE usage ADD COLUMN job_id TEXT NOT NULL DEFAULT ''")
    db.execute("CREATE INDEX IF NOT EXISTS idx_usage_domain ON usage(domain, created_at)")
    # One row per storage operation, whichever backend served it. The
    # columns mirror the gateway's own audit entries so a row from either
    # path reads the same way; the direct path has no gateway to record it.
    db.executescript("""
    CREATE TABLE IF NOT EXISTS storage_ops (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at TEXT NOT NULL,
        backend TEXT NOT NULL,
        operation TEXT NOT NULL,
        target TEXT NOT NULL,
        bytes_in INTEGER NOT NULL DEFAULT 0,
        bytes_out INTEGER NOT NULL DEFAULT 0,
        latency_ms INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL,
        error TEXT,
        request_id TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_storage_ops_time ON storage_ops(created_at);
    """)
    # Label the rows written before the columns existed. Guarded by
    # `user_version` so a row a caller labelled deliberately is never
    # relabelled by a restart.
    if db.execute("PRAGMA user_version").fetchone()[0] < 1:
        db.execute("""
            UPDATE usage SET domain = CASE
              WHEN task IN ('chunking','qa')               THEN 'split'
              WHEN task = 'lightrag'                       THEN 'ingest'
              WHEN task IN ('chat','rag_chat','embedding') THEN 'chat'
              ELSE 'other' END
            WHERE domain = 'other'
        """)
        db.execute("PRAGMA user_version = 1")
    columns = {row[1] for row in db.execute("PRAGMA table_info(documents)")}
    if "chunk_size" not in columns:
        db.execute("ALTER TABLE documents ADD COLUMN chunk_size INTEGER NOT NULL DEFAULT 900")
    if "chunk_overlap" not in columns:
        db.execute("ALTER TABLE documents ADD COLUMN chunk_overlap INTEGER NOT NULL DEFAULT 120")
    if "embedding_model" not in columns:
        db.execute("ALTER TABLE documents ADD COLUMN embedding_model TEXT NOT NULL DEFAULT ''")
    if "collection_name" not in columns:
        db.execute("ALTER TABLE documents ADD COLUMN collection_name TEXT NOT NULL DEFAULT ''")
    # Engine ownership and the MinIO bucket the original lives in. Rows
    # written before the split are native documents in the default bucket,
    # which the empty defaults already represent.
    if "engine" not in columns:
        db.execute("ALTER TABLE documents ADD COLUMN engine TEXT NOT NULL DEFAULT 'native'")
    if "bucket" not in columns:
        db.execute("ALTER TABLE documents ADD COLUMN bucket TEXT NOT NULL DEFAULT ''")
    # The standalone chunk set ("chunk now, index later"): object prefix of
    # the stored slices, empty for a document that was indexed directly.
    if "chunkset_key" not in columns:
        db.execute("ALTER TABLE documents ADD COLUMN chunkset_key TEXT NOT NULL DEFAULT ''")
    # The split pipeline's own record: which chunker ran, whether MinerU
    # parsed it, and where its local staging directory is.
    additions = {
        "chunker": "TEXT NOT NULL DEFAULT 'fixed'",
        "parse_engine": "TEXT NOT NULL DEFAULT 'local'",
        "staging_key": "TEXT NOT NULL DEFAULT ''",
        "qa_pairs": "INTEGER NOT NULL DEFAULT 0",
        "ingest_profile": "TEXT NOT NULL DEFAULT ''",
        "milvus_database": "TEXT NOT NULL DEFAULT ''",
        "neo4j_database": "TEXT NOT NULL DEFAULT ''",
        # The split/ingest services report a document's outcome back here over
        # `/internal/documents/{id}/state`; these two record when the split was
        # staged and when the last callback arrived. Reconciliation uses the
        # latter to tell "still working" from "never heard back".
        "staged_at": "TEXT NOT NULL DEFAULT ''",
        "state_updated_at": "TEXT NOT NULL DEFAULT ''",
    }
    for column, definition in additions.items():
        if column not in columns:
            db.execute(f"ALTER TABLE documents ADD COLUMN {column} {definition}")


@contextmanager
def connection(path: str | None = None):
    """A connection to one ledger, schema applied, committed on a clean exit."""
    target = path or _configured or ""
    if not target:
        raise RuntimeError("no ledger path: call ledger.configure() or pass a path")
    os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
    db = sqlite3.connect(target)
    db.row_factory = sqlite3.Row
    try:
        _migrate(db)
        yield db
        db.commit()
    finally:
        db.close()


def init_db(path: str | None = None) -> None:
    with connection(path):
        pass
