"""The split service's job runner.

The work is `rag_split.split`'s; this module owns the things a job needs that
the splitter does not: a bounded thread pool, the usage domain every model call
belongs to, and the callback that offers the control plane the document's final
state (best effort -- this service works with the control plane down).

The control plane used to run this itself. It is here because a split must work
while Milvus, Neo4j and the gateway are all down, and a process that also serves
chat and the document table can never make that promise.
"""
from __future__ import annotations

import contextlib
import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor

from datetime import datetime, timezone

from rag_core.config import settings
from rag_core import usage_scope
from rag_core.usage_store import get_job, update_job
from rag_core.proxy.client import control_client
from rag_core.shared import staging
from rag_core.shared.settings import RunSettings
from rag_split import split as split_service

logger = logging.getLogger(__name__)

_pool: ThreadPoolExecutor | None = None
_pool_lock = threading.Lock()


def pool() -> ThreadPoolExecutor:
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = ThreadPoolExecutor(
                max_workers=max(1, settings.conversion_workers),
                thread_name_prefix="split-job")
        return _pool


def shutdown() -> None:
    global _pool
    with _pool_lock:
        pool, _pool = _pool, None
    if pool is not None:
        pool.shutdown(wait=False, cancel_futures=True)


def report_state(doc_id: str, *, job_id: str, **fields) -> None:
    """Tell the control plane how the document ended up, if it is there.

    Best effort on purpose: the split is this service's own work and has already
    finished, so a control plane that is down (or never deployed) must not turn
    it into a failed job. Every failure is swallowed and logged; the split page
    reads the document back from staging, not from this callback.
    """
    try:
        control_client().request("POST", f"/internal/documents/{doc_id}/state",
                                 json={**fields, "job_id": job_id})
    except Exception as exc:  # unreachable, 5xx, bad body: all just a lost update
        logger.warning("State callback failed doc_id=%s error=%s", doc_id, exc)


def run_split_job(*, job_id: str, doc_id: str, path: str, filename: str,
                  payload: bytes, content_type: str, chunker: str, size: int,
                  overlap: int, ai_options: dict | None, use_mineru: bool,
                  qa_pairs: int, qa_model: str | None,
                  mineru_options: dict | None = None,
                  snapshot: RunSettings | None = None,
                  staging_root: str = "") -> None:
    """Pool body of a split; the temp file is removed whatever happens.

    `staging_root` is resolved by the caller, before the job is submitted: this
    body runs on a pool thread that may outlive whoever submitted it, so it
    must not read `settings` for a path that can change underneath it.
    """
    def job() -> None:
        # `ThreadPoolExecutor.submit` does not copy the caller's context, so the
        # scope is set inside the task. Without it every model call here would
        # be recorded as `other` and the split page's token total would be zero.
        with usage_scope.scoped(usage_scope.DOMAIN_SPLIT, job_id), \
                (staging.bind_root(staging_root) if staging_root
                 else contextlib.nullcontext()):
            try:
                result = split_service.split_document(
                    job_id=job_id, doc_id=doc_id, filename=filename, path=path,
                    raw=payload, content_type=content_type, chunker=chunker,
                    chunk_size=size, chunk_overlap=overlap, ai_options=ai_options,
                    use_mineru=use_mineru, mineru_options=mineru_options,
                    qa_pairs=qa_pairs, qa_model=qa_model, snapshot=snapshot)
                update_job(job_id, status="completed", message="切分完成")
                report_state(doc_id, job_id=job_id, status="chunked",
                             chunks=int(result.get("chunks") or 0),
                             chunker=result.get("chunker") or chunker,
                             parse_engine=result.get("parse_engine") or "",
                             qa_pairs=int(result.get("qa_pairs") or 0),
                             staged_at=result.get("created_at")
                                       or datetime.now(timezone.utc).isoformat(),
                             error=None)
            except Exception as exc:
                logger.exception("Split job failed job_id=%s", job_id)
                update_job(job_id, status="failed", error=str(exc)[:2000],
                           message="切分失败")
                report_state(doc_id, job_id=job_id, status="split_failed",
                             error=str(exc)[:2000])
            finally:
                if os.path.exists(path):
                    os.unlink(path)

    pool().submit(job)


def run_qa_job(*, job_id: str, doc_id: str, pairs_per_chunk: int | None,
               model: str | None, snapshot: RunSettings | None = None,
               staging_root: str = "") -> None:
    """Pool body of a QA regeneration; `staging_root` as in `run_split_job`."""
    def job() -> None:
        with usage_scope.scoped(usage_scope.DOMAIN_SPLIT, job_id), \
                (staging.bind_root(staging_root) if staging_root
                 else contextlib.nullcontext()):
            try:
                result = split_service.refresh_qa(
                    job_id=job_id, doc_id=doc_id,
                    pairs_per_chunk=pairs_per_chunk, model=model,
                    snapshot=snapshot)
                update_job(job_id, status="completed",
                           message=f"已生成 {result['pairs']} 对",
                           result={"pairs": result["pairs"]})
                report_state(doc_id, job_id=job_id,
                             qa_pairs=int(result["pairs"]))
            except Exception as exc:
                logger.exception("QA job failed job_id=%s", job_id)
                update_job(job_id, status="failed", error=str(exc)[:2000])

    pool().submit(job)


def recover_orphans() -> list[str]:
    """Fail the jobs a previous process left `running`.

    A killed service leaves its rows saying work is in progress that nobody is
    doing. Marking them failed here is the only place that can know: the job is
    in this process's ledger, so no one else will notice it stopped.
    """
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
            report_state(item["doc_id"], job_id=job_id, status="split_failed",
                         error="服务重启，任务已中止")
    if ids:
        logger.warning("Failed %d orphaned split jobs: %s", len(ids), ids)
    return ids
