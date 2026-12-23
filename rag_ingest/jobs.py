"""The ingest service's job runner.

The work is `rag_ingest.ingest`'s; this module owns the job bookkeeping, the
usage domain, and the callback that tells the control plane where the document
ended up. One document at a time, like the in-process runner it replaces: two
ingests of the same workspace would meet on LightRAG's namespace lock, and a
batch that failed halfway should not have been running the rest concurrently
anyway.
"""
from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor

from rag_core.config import settings
from rag_core import usage_scope
from rag_core.usage_store import get_job, update_job
from rag_ingest import ingest
from rag_core.proxy.client import control_client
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


def report_state(doc_id: str, *, job_id: str, **fields) -> None:
    """Best effort: a finished write must not fail because a callback did.

    Any exception is swallowed, not just `ServiceError`: with the control plane
    down, an ingest must still complete (the index is written; the document row
    lives in the control plane's ledger and was never this process's to set). A
    raising callback would otherwise mark a successful write failed, or abort the
    rest of the batch. `rag_split/jobs.py` does the same.
    """
    try:
        control_client().request("POST", f"/internal/documents/{doc_id}/state",
                                 json={**fields, "job_id": job_id})
    except Exception as exc:  # the control plane being down is expected
        logger.warning("State callback failed doc_id=%s error=%s", doc_id, exc)


def run_ingest_job(*, job_id: str, doc_ids: list[str], targets, plan,
                   snapshot: RunSettings | None = None) -> None:
    """One document at a time, failures isolated so the batch continues."""
    def job() -> None:
        with usage_scope.scoped(usage_scope.DOMAIN_INGEST, job_id):
            for doc_id in doc_ids:
                _ingest_one(job_id, doc_id, targets, plan, snapshot)
            _finish(job_id)

    pool().submit(job)


def _ingest_one(job_id: str, doc_id: str, targets, plan,
                snapshot: RunSettings | None) -> None:
    try:
        result = ingest.ingest_document(
            job_id=job_id, doc_id=doc_id, targets=targets, plan=plan,
            snapshot=snapshot)
    except Exception as exc:
        logger.exception("Ingest item failed job_id=%s doc_id=%s", job_id, doc_id)
        report_state(doc_id, job_id=job_id, status="error",
                     error=str(exc)[:2000])
        return
    report_state(doc_id, job_id=job_id, status=result.get("status") or "ready",
                 chunks=int(result.get("chunks") or 0),
                 ingest_profile=result.get("profile") or plan.profile,
                 milvus_database=targets.resolved_milvus_database,
                 neo4j_database=targets.resolved_neo4j_database,
                 collection_name=result.get("collection") or "",
                 engine=result.get("engine") or "",
                 error=None)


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
    """Fail the jobs a previous process left running, and tell the control plane."""
    from rag_core.usage_store import connection
    with connection() as db:
        rows = db.execute(
            "SELECT id FROM jobs WHERE status IN ('running','queued')").fetchall()
        ids = [row["id"] for row in rows]
        for job_id in ids:
            db.execute(
                "UPDATE jobs SET status='failed', error=?, message=? WHERE id=?",
                ("服务重启，任务已中止", "服务重启，任务已中止", job_id))
    for job_id in ids:
        job = get_job(job_id) or {}
        for item in job.get("items") or []:
            report_state(item["doc_id"], job_id=job_id, status="error",
                         error="服务重启，任务已中止")
    if ids:
        logger.warning("Failed %d orphaned ingest jobs: %s", len(ids), ids)
    return ids
