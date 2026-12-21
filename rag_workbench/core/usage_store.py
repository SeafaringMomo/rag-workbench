"""Small local SQLite ledger for API usage and health-check history."""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from rag_workbench.config import settings


@contextmanager
def connection():
    os.makedirs(os.path.dirname(settings.database_path) or ".", exist_ok=True)
    db = sqlite3.connect(settings.database_path)
    db.row_factory = sqlite3.Row
    try:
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
        }
        for column, definition in additions.items():
            if column not in columns:
                db.execute(f"ALTER TABLE documents ADD COLUMN {column} {definition}")
        yield db
        db.commit()
    finally:
        db.close()


def init_db():
    with connection():
        pass


def record_usage(model: str, task: str, input_tokens: int = 0, output_tokens: int = 0,
                 latency_ms: int = 0, success: bool = True, estimated: bool = False,
                 error: str | None = None, domain: str | None = None,
                 job_id: str = ""):
    """Append one model call to the ledger.

    The domain is resolved in this order: the explicit argument, then the
    current usage scope, then `other`. Resolving it here rather than at every
    call site is what keeps the four `registry` call paths from each having to
    remember it.
    """
    from rag_workbench.core import usage_scope

    resolved_domain = domain or usage_scope.current_domain()
    resolved_job = job_id or usage_scope.current_job_id()
    with connection() as db:
        db.execute(
            "INSERT INTO usage(created_at,model,task,input_tokens,output_tokens,"
            "total_tokens,latency_ms,success,estimated,error,domain,job_id) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (datetime.now(timezone.utc).isoformat(), model, task, input_tokens,
             output_tokens, input_tokens + output_tokens, latency_ms, int(success),
             int(estimated), error, resolved_domain, resolved_job))


def usage_summary():
    with connection() as db:
        totals = dict(db.execute("SELECT COUNT(*) calls, COALESCE(SUM(success),0) successes, COALESCE(SUM(input_tokens),0) input_tokens, COALESCE(SUM(output_tokens),0) output_tokens, COALESCE(SUM(total_tokens),0) total_tokens FROM usage").fetchone())
        totals["models"] = [dict(r) for r in db.execute("SELECT model, COUNT(*) calls, COALESCE(SUM(total_tokens),0) total_tokens, COALESCE(SUM(success),0) successes FROM usage GROUP BY model ORDER BY model")]
        # Per-domain totals: the split and ingest pages show their own, and the
        # overview shows all three. Rows predating the domain column are
        # backfilled to `other`, so the four always sum to the total.
        totals["domains"] = {row["domain"]: dict(row) for row in db.execute(
            "SELECT domain, COUNT(*) calls, COALESCE(SUM(total_tokens),0) total_tokens,"
            " COALESCE(SUM(input_tokens),0) input_tokens,"
            " COALESCE(SUM(output_tokens),0) output_tokens"
            " FROM usage GROUP BY domain")}
        totals["recent"] = [dict(r) for r in db.execute("SELECT created_at,model,task,input_tokens,output_tokens,total_tokens,latency_ms,success,estimated,error,domain,job_id FROM usage ORDER BY id DESC LIMIT 30")]
        return totals


def usage_for_job(job_id: str) -> dict:
    """Model calls attributed to one job, which is how a page shows "this run".

    The split and ingest runners open a `usage_scope` for the job, so every call
    they make carries the id; a job that made no model calls answers zeros
    rather than a missing key.
    """
    with connection() as db:
        row = db.execute(
            "SELECT COUNT(*) calls, COALESCE(SUM(total_tokens),0) total_tokens,"
            " COALESCE(SUM(input_tokens),0) input_tokens,"
            " COALESCE(SUM(output_tokens),0) output_tokens"
            " FROM usage WHERE job_id=?", (job_id,)).fetchone()
    return dict(row)


def list_documents():
    with connection() as db:
        return [dict(r) for r in db.execute("SELECT * FROM documents ORDER BY created_at DESC")]


def get_setting(key: str, default: str) -> str:
    with connection() as db:
        row = db.execute("SELECT value FROM app_settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default


def set_settings(values: dict[str, str]) -> None:
    now = datetime.now(timezone.utc).isoformat()
    with connection() as db:
        db.executemany("INSERT INTO app_settings(key,value,updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                       [(key, value, now) for key, value in values.items()])
    # `runtime_settings` caches its reads; without this a saved value would not
    # take effect until the process restarted, which is the bug it fixed.
    from rag_workbench.core import runtime_settings
    runtime_settings.invalidate()


def delete_settings(keys: list[str]) -> None:
    with connection() as db:
        db.executemany("DELETE FROM app_settings WHERE key=?", [(key,) for key in keys])
    from rag_workbench.core import runtime_settings
    runtime_settings.invalidate()


def selected_models() -> tuple[str, str]:
    return get_setting("chat_model", settings.chat_model), get_setting("embedding_model", settings.embedding_model)


def create_ingest_task(task_id: str, filename: str) -> None:
    import json
    now = datetime.now(timezone.utc).isoformat()
    details = [{"key": step, "label": label, "status": "pending", "message": "等待处理"}
               for step, label in [
                   ("upload", "文档上传"), ("minio", "保存原文件到 MinIO"),
                   ("split", "文本提取与切分"), ("embedding", "调用 BGE 生成向量"),
                   ("collection", "检查/创建并加载 Milvus collection"),
                   ("persist", "保存切分文本与向量到 Milvus"),
                   ("lightrag", "写入 LightRAG 图谱索引")]]
    with connection() as db:
        db.execute("INSERT INTO ingest_tasks(id,filename,status,current_step,created_at,updated_at,details) VALUES(?,?,?,?,?,?,?)",
                   (task_id, filename, "processing", "upload", now, now, json.dumps(details, ensure_ascii=False)))


def update_ingest_task(task_id: str, step: str, status: str, message: str = "", *,
                       task_status: str | None = None, error: str | None = None,
                       document_id: str | None = None) -> None:
    import json
    now = datetime.now(timezone.utc).isoformat()
    with connection() as db:
        row = db.execute("SELECT details,status FROM ingest_tasks WHERE id=?", (task_id,)).fetchone()
        if not row:
            return
        details = json.loads(row["details"])
        known = False
        for item in details:
            if item["key"] == step:
                item.update(status=status, message=message)
                known = True
                break
        if not known:
            # A step the task was not created with (an optional stage such as
            # LightRAG indexing). Append it rather than dropping the update:
            # otherwise the stage would run invisibly and its failure would be
            # lost from the task record.
            details.append({"key": step, "label": step, "status": status,
                            "message": message})
        db.execute("UPDATE ingest_tasks SET details=?,current_step=?,status=?,updated_at=?,error=COALESCE(?,error),document_id=COALESCE(?,document_id) WHERE id=?",
                   (json.dumps(details, ensure_ascii=False), step,
                    task_status or row["status"], now, error, document_id, task_id))


def get_ingest_task(task_id: str) -> dict | None:
    import json
    with connection() as db:
        row = db.execute("SELECT * FROM ingest_tasks WHERE id=?", (task_id,)).fetchone()
    if not row:
        return None
    result = dict(row)
    result["details"] = json.loads(result["details"])
    return result


def recent_ingest_tasks(limit: int = 20) -> list[dict]:
    import json
    with connection() as db:
        rows = db.execute("SELECT * FROM ingest_tasks ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["details"] = json.loads(item["details"])
        result.append(item)
    return result


# ------------------------------------------------------------- conversions
def create_conversion(conversion_id: str, batch_id: str, filename: str) -> None:
    now = datetime.now(timezone.utc).isoformat()
    with connection() as db:
        db.execute(
            "INSERT INTO conversions(id,batch_id,filename,status,stage,message,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (conversion_id, batch_id, filename, "processing", "received", "等待解析", now, now))


def update_conversion(conversion_id: str, *, status: str | None = None,
                      stage: str | None = None, message: str | None = None,
                      error: str | None = None, document_id: str | None = None,
                      **fields) -> None:
    allowed = {"converter", "object_key", "json_key", "md_key", "sha256",
               "page_count", "block_count", "char_count", "image_count"}
    updates = {key: value for key, value in fields.items() if key in allowed}
    if status is not None:
        updates["status"] = status
    if stage is not None:
        updates["stage"] = stage
    if message is not None:
        updates["message"] = message
    if error is not None:
        updates["error"] = error
    if document_id is not None:
        updates["document_id"] = document_id
    updates["updated_at"] = datetime.now(timezone.utc).isoformat()
    columns = ", ".join(f"{key}=?" for key in updates)
    with connection() as db:
        db.execute(f"UPDATE conversions SET {columns} WHERE id=?",
                   (*updates.values(), conversion_id))


def get_conversion(conversion_id: str) -> dict | None:
    with connection() as db:
        row = db.execute("SELECT * FROM conversions WHERE id=?", (conversion_id,)).fetchone()
    return dict(row) if row else None


def list_conversions(limit: int = 50, batch_id: str | None = None) -> list[dict]:
    with connection() as db:
        if batch_id:
            rows = db.execute(
                "SELECT * FROM conversions WHERE batch_id=? ORDER BY created_at DESC",
                (batch_id,)).fetchall()
        else:
            rows = db.execute(
                "SELECT * FROM conversions ORDER BY created_at DESC LIMIT ?",
                (limit,)).fetchall()
    return [dict(row) for row in rows]


def delete_conversion(conversion_id: str) -> None:
    with connection() as db:
        db.execute("DELETE FROM conversions WHERE id=?", (conversion_id,))


def claim_conversion(conversion_id: str, *, status: str = "processing",
                     stage: str = "received", message: str = "") -> bool:
    """Atomically move a conversion out of an idle state.

    Returns False when another request (or a running job) already owns it, so a
    double-clicked retry cannot start two parses of the same record.
    """
    now = datetime.now(timezone.utc).isoformat()
    with connection() as db:
        cursor = db.execute(
            "UPDATE conversions SET status=?,stage=?,message=?,error='',updated_at=? "
            "WHERE id=? AND status NOT IN ('processing','indexing')",
            (status, stage, message, now, conversion_id))
        return cursor.rowcount > 0


# ------------------------------------------------------------------- jobs
JOB_TERMINAL = {"completed", "partial", "failed", "cancelled"}


def create_job(job_id: str, kind: str, params: dict | None = None) -> None:
    import json
    now = datetime.now(timezone.utc).isoformat()
    with connection() as db:
        db.execute(
            "INSERT INTO jobs(id,kind,status,params,result,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (job_id, kind, "queued", json.dumps(params or {}, ensure_ascii=False),
             "{}", now, now))


def add_job_item(job_id: str, doc_id: str, filename: str = "",
                 total: int = 0) -> str:
    """Register one document under a job; returns the item id."""
    import uuid
    item_id = uuid.uuid4().hex
    with connection() as db:
        db.execute(
            "INSERT INTO job_items(id,job_id,doc_id,filename,status,progress_total) "
            "VALUES(?,?,?,?,?,?)",
            (item_id, job_id, doc_id, filename, "queued", int(total)))
    return item_id


def update_job(job_id: str, *, status: str | None = None, message: str | None = None,
               error: str | None = None, result: dict | None = None) -> None:
    import json
    updates: dict[str, object] = {"updated_at": datetime.now(timezone.utc).isoformat()}
    if status is not None:
        updates["status"] = status
    if message is not None:
        updates["message"] = message
    if error is not None:
        updates["error"] = error
    if result is not None:
        updates["result"] = json.dumps(result, ensure_ascii=False)
    columns = ", ".join(f"{key}=?" for key in updates)
    with connection() as db:
        db.execute(f"UPDATE jobs SET {columns} WHERE id=?",
                   (*updates.values(), job_id))


def update_job_item(job_id: str, doc_id: str, *, status: str | None = None,
                    message: str | None = None, done: int | None = None,
                    total: int | None = None, error: str | None = None) -> None:
    updates: dict[str, object] = {}
    if status is not None:
        updates["status"] = status
    if message is not None:
        updates["message"] = message
    if done is not None:
        updates["progress_done"] = int(done)
    if total is not None:
        updates["progress_total"] = int(total)
    if error is not None:
        updates["error"] = error
    if not updates:
        return
    columns = ", ".join(f"{key}=?" for key in updates)
    with connection() as db:
        db.execute(f"UPDATE job_items SET {columns} WHERE job_id=? AND doc_id=?",
                   (*updates.values(), job_id, doc_id))


def record_job_step(job_id: str, key: str, status: str, message: str = "",
                    doc_id: str = "") -> None:
    """Append-or-replace one step row for a document."""
    now = datetime.now(timezone.utc).isoformat()
    with connection() as db:
        existing = db.execute(
            "SELECT id FROM job_steps WHERE job_id=? AND doc_id=? AND key=? "
            "ORDER BY id DESC LIMIT 1", (job_id, doc_id, key)).fetchone()
        if existing:
            db.execute("UPDATE job_steps SET status=?,message=?,updated_at=? WHERE id=?",
                       (status, message, now, existing["id"]))
        else:
            db.execute(
                "INSERT INTO job_steps(job_id,doc_id,key,status,message,updated_at) "
                "VALUES(?,?,?,?,?,?)",
                (job_id, doc_id, key, status, message, now))


def get_job(job_id: str) -> dict | None:
    import json
    with connection() as db:
        row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not row:
            return None
        items = [dict(item) for item in db.execute(
            "SELECT * FROM job_items WHERE job_id=? ORDER BY rowid", (job_id,))]
        steps = [dict(step) for step in db.execute(
            "SELECT * FROM job_steps WHERE job_id=? ORDER BY id", (job_id,))]
        usage = db.execute(
            "SELECT COUNT(*) calls, COALESCE(SUM(total_tokens),0) total_tokens"
            " FROM usage WHERE job_id=?", (job_id,)).fetchone()
    job = dict(row)
    job["params"] = json.loads(job["params"] or "{}")
    job["result"] = json.loads(job["result"] or "{}")
    job["items"] = items
    job["steps"] = steps
    # Same shape as `list_jobs` gives, so a detail view and a list row agree.
    job["usage"] = {"calls": usage["calls"], "total_tokens": usage["total_tokens"]}
    return job


def list_jobs(kind: str | None = None, limit: int = 30) -> list[dict]:
    import json
    with connection() as db:
        if kind:
            rows = db.execute(
                "SELECT * FROM jobs WHERE kind=? ORDER BY created_at DESC LIMIT ?",
                (kind, limit)).fetchall()
        else:
            rows = db.execute(
                "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        jobs = []
        for row in rows:
            job = dict(row)
            job["params"] = json.loads(job["params"] or "{}")
            job["result"] = json.loads(job["result"] or "{}")
            job["items"] = [dict(item) for item in db.execute(
                "SELECT * FROM job_items WHERE job_id=? ORDER BY rowid", (job["id"],))]
            jobs.append(job)
        # One grouped query rather than one per job: the list page shows a
        # "this run" column, and asking the ledger per row would be N round
        # trips for a table that is already rendering.
        usage = {row["job_id"]: {"calls": row["calls"],
                                 "total_tokens": row["total_tokens"]}
                 for row in db.execute(
                     "SELECT job_id, COUNT(*) calls,"
                     " COALESCE(SUM(total_tokens),0) total_tokens"
                     " FROM usage WHERE job_id<>'' GROUP BY job_id")}
    for job in jobs:
        job["usage"] = usage.get(job["id"], {"calls": 0, "total_tokens": 0})
    return jobs


def delete_job(job_id: str) -> None:
    with connection() as db:
        db.execute("DELETE FROM job_steps WHERE job_id=?", (job_id,))
        db.execute("DELETE FROM job_items WHERE job_id=?", (job_id,))
        db.execute("DELETE FROM jobs WHERE id=?", (job_id,))
