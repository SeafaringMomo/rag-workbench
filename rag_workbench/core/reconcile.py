"""Bring the `documents` table back in line with what the services know.

The two services report state by callback, and a callback can be lost: a process
killed between the write and the notification leaves the document `splitting` or
`ingesting` forever, and the user sees a spinner for work that ended.

Reconciliation asks each service about the documents this process believes are
in flight and settles them. One that a service says it has no job for, and that
no callback has touched within `STALE_TASK_SECONDS`, is marked `unconfirmed`:
not failed, because the write may well have succeeded, but not "in progress"
either, because nothing is.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from rag_workbench.config import settings
from rag_workbench.core.usage_store import connection
from rag_workbench.proxy.client import ServiceError, ingest_client, split_client
from rag_workbench.proxy.dispatch import ingest_is_remote, split_is_remote

logger = logging.getLogger(__name__)

IN_FLIGHT = {"splitting": "split", "ingesting": "ingest"}


def _stale(updated: str) -> bool:
    if not updated:
        return False
    try:
        when = datetime.fromisoformat(updated.replace("Z", "+00:00"))
    except ValueError:
        return False
    return datetime.now(timezone.utc) - when > timedelta(
        seconds=settings.stale_task_seconds)


def _service_job_state(service: str, job_id: str) -> str | None:
    """The service's own view of a job, or `None` when it has no record."""
    client = split_client() if service == "split" else ingest_client()
    try:
        job = client.request("GET", f"/v1/jobs/{job_id}")
    except ServiceError as exc:
        if exc.status == 404:
            return None
        raise
    return (job or {}).get("status")


def reconcile() -> list[str]:
    """Settle the documents whose outcome no callback reported.

    Returns the ids this pass changed, so a caller can log or test it without
    re-reading the table.
    """
    changed: list[str] = []
    try:
        with connection() as db:
            rows = [dict(row) for row in db.execute(
                "SELECT id,status,state_updated_at FROM documents"
                " WHERE status IN ('splitting','ingesting')")]
    except Exception:  # the table may not exist yet in a fresh process
        logger.debug("Reconcile skipped: ledger not ready", exc_info=True)
        return changed

    for row in rows:
        service = IN_FLIGHT[row["status"]]
        # A plane that runs in this process has no service to ask: its own
        # runner settles the row, and a stale one here means a crash this pass
        # cannot learn anything about.
        if service == "split" and not split_is_remote():
            continue
        if service == "ingest" and not ingest_is_remote():
            continue
        try:
            state = _service_job_state(service, row["id"])
        except ServiceError as exc:
            logger.info("Reconcile could not reach %s for %s: %s",
                        service, row["id"], exc)
            continue
        if state in {"completed"}:
            continue  # the callback is merely in flight
        if state is None and _stale(row["state_updated_at"]):
            with connection() as db:
                db.execute(
                    "UPDATE documents SET status='unconfirmed' WHERE id=?",
                    (row["id"],))
            changed.append(row["id"])
            logger.warning("Document unconfirmed doc_id=%s status=%s",
                           row["id"], row["status"])
    return changed
