"""Callbacks from `rag-split` and `rag-ingest`.

The two services own their work, so they report a document's outcome back here
rather than writing to this process's ledger. Two rules make that safe:

* **Update only.** A document can be deleted while its split is still running.
  An INSERT would put the row back — a pick-list entry for bytes that are gone —
  so a callback that matches no row answers `204` and leaves it deleted.
* **A field whitelist.** The service may say how the document ended up
  (`status`, chunk counts, the resolved storage names); it may not rewrite the
  identity the control plane created (`name`, `sha256`, `object_key`). Unknown
  fields are ignored and logged, so a service one version ahead does not fail a
  document over a field this process does not know yet.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Header, HTTPException, Response

from rag_workbench.config import settings
from rag_workbench.core.usage_store import connection

logger = logging.getLogger(__name__)

router = APIRouter()

# Everything a service may report. `state_updated_at` is set here, not by the
# caller: it is this process's clock, which reconciliation compares against.
_MUTABLE = {
    "status", "chunks", "chunker", "parse_engine", "qa_pairs", "staged_at",
    "ingest_profile", "milvus_database", "neo4j_database", "collection_name",
    "engine", "error", "split_failed", "ingesting",
}


def _check_token(token: str | None) -> None:
    """An empty configured token allows any caller (single-host deployment)."""
    expected = settings.service_token
    if expected and token != expected:
        raise HTTPException(401, "service token required")


@router.post("/internal/documents/{doc_id}/state")
async def document_state(doc_id: str, body: dict,
                         response: Response,
                         x_service_token: str | None = Header(default=None)):
    """Apply the fields a service reported for one document."""
    _check_token(x_service_token)
    if not body:
        raise HTTPException(422, "empty state callback")

    known = {key: value for key, value in body.items() if key in _MUTABLE}
    ignored = sorted(set(body) - _MUTABLE - {"job_id"})
    if ignored:
        logger.warning("Ignoring unknown callback fields doc_id=%s fields=%s",
                       doc_id, ignored)
    if not known:
        # Nothing to write, but the row still exists and the call is not an
        # error: a service may report only a job id it has since finished.
        response.status_code = 204
        return None

    known["state_updated_at"] = datetime.now(timezone.utc).isoformat()
    assignments = ", ".join(f"{column}=?" for column in known)
    values = list(known.values()) + [doc_id]
    with connection() as db:
        cursor = db.execute(f"UPDATE documents SET {assignments} WHERE id=?", values)
        changed = cursor.rowcount

    if not changed:
        # Deleted while the work was in flight: leave it deleted.
        logger.warning("Callback for a missing document doc_id=%s job_id=%s",
                       doc_id, body.get("job_id"))
        response.status_code = 204
        return None
    return {"doc_id": doc_id, "updated": sorted(known)}
