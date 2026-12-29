"""The ingest service's job runner.

The work is `rag_ingest.ingest`'s; this module owns the job bookkeeping and the
usage domain. One document at a time, like the in-process runner it replaces:
two ingests of the same workspace would meet on LightRAG's namespace lock, and a
batch that failed halfway should not have been running the rest concurrently
anyway.

There is no callback to the control plane: the document row this service needs
is written here (`ingest._mark_ready`), and the control plane neither owns nor
reads it (D4).
"""
from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor

from rag_core import usage_scope
from rag_core.usage_store import get_job, update_job
from rag_ingest import ingest
from rag_core.shared.settings import RunSettings

logger = logging.getLogger(__name__)

_pool: ThreadPoolExecutor | None = None
_pool_lock = threading.Lock()


def pool() -> ThreadPoolExecutor:
    global _pool
    with _pool_lock:
        if _pool is None:
            # One worker: an ingest of the same namespace must be serialised,
            # and LightRAG would refuse a second engine on it anyway.
            _pool = ThreadPoolExecutor(max_workers=1,
                                       thread_name_prefix="ingest-job")
        return _pool


def shutdown() -> None:
    global _pool
    with _pool_lock:
        current, _pool = _pool, None
    if current is not None:
        current.shutdown(wait=False, cancel_futures=True)


def run_ingest_job(*, job_id: str, doc_ids: list[str], targets, plan,
                   engine: str | None = None,
                   snapshot: RunSettings | None = None) -> None:
    """One document at a time, failures isolated so the batch continues.

    `engine` is the index family this job was submitted with; it decides which
    strategy writes the document (`char-chunk` for `native`, `lightrag-graph`
    otherwise). It is passed down rather than read again here so a settings save
    mid-job cannot change where a running batch writes, the same reason the
    snapshot exists.
    """
    def job() -> None:
        with usage_scope.scoped(usage_scope.DOMAIN_INGEST, job_id):
            for doc_id in doc_ids:
                _ingest_one(job_id, doc_id, targets, plan, snapshot, engine)
            _finish(job_id)

    pool().submit(job)


def _ingest_one(job_id: str, doc_id: str, targets, plan,
                snapshot: RunSettings | None, engine: str | None = None) -> None:
    try:
        ingest.ingest_document(
            job_id=job_id, doc_id=doc_id, targets=targets, plan=plan,
            engine=engine, snapshot=snapshot)
    except Exception:
        logger.exception("Ingest item failed job_id=%s doc_id=%s", job_id, doc_id)


def _finish(job_id: str) -> None:
    job = get_job(job_id) or {}
    items = job.get("items") or []
    failed = [item for item in items if item["status"] == "failed"]
    if failed and len(failed) == len(items):
        update_job(job_id, status="failed", message="全部文档入库失败")
    elif failed:
        update_job(job_id, status="partial", message=f"{len(failed)} 个文档失败")
    else:
        update_job(job_id, status="completed", message="入库完成")


def recover_orphans() -> list[str]:
    """Fail the jobs a previous process left running."""
    from rag_core.usage_store import connection
    with connection() as db:
        rows = db.execute(
            "SELECT id FROM jobs WHERE status IN ('running','queued')").fetchall()
        ids = [row["id"] for row in rows]
        for job_id in ids:
            db.execute(
                "UPDATE jobs SET status='failed', error=?, message=? WHERE id=?",
                ("服务重启，任务已中止", "服务重启，任务已中止", job_id))
    if ids:
        logger.warning("Failed %d orphaned ingest jobs: %s", len(ids), ids)
    return ids
