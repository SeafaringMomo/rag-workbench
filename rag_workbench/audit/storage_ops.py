"""One audit row per storage operation, whichever backend served it.

rag-store audits its own `/v1` calls, and that is the authoritative record
while `STORAGE_BACKEND=store`. It stops being a record the moment a port is
pointed at `direct`: the SDK path talks to Milvus or MinIO directly and no
gateway sees it. This table is what keeps the two paths comparable -- the
fields mirror the gateway's audit entries so a row from either side can be read
the same way.

The write is best-effort on purpose: a full disk must not turn a successful
vector write into a failed one.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from rag_workbench.core import usage_store

logger = logging.getLogger(__name__)

# Aligned with the gateway's audit entry names.
_COLUMNS = ("created_at", "backend", "operation", "target", "bytes_in",
            "bytes_out", "latency_ms", "status", "error", "request_id")


def _connection():
    """Indirection so a test can make the ledger fail."""
    return usage_store.connection()


def record_storage_op(*, backend: str, operation: str, target: str,
                      bytes_in: int = 0, bytes_out: int = 0,
                      latency_ms: int = 0, status: str = "ok",
                      error: str = "", request_id: str = "") -> None:
    """Append one row; never raises."""
    try:
        with _connection() as db:
            db.execute(
                "INSERT INTO storage_ops(created_at,backend,operation,target,"
                "bytes_in,bytes_out,latency_ms,status,error,request_id) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (datetime.now(timezone.utc).isoformat(), backend, operation,
                 target, int(bytes_in), int(bytes_out), int(latency_ms),
                 status, (error or "")[:2000], request_id or ""))
    except Exception:
        # An audit failure is a monitoring gap, not a reason to fail the write
        # that already happened.
        logger.warning("storage audit write failed operation=%s target=%s",
                       operation, target, exc_info=True)


def recent_storage_ops(limit: int = 50) -> list[dict]:
    """The newest rows, for the diagnostics view and for tests."""
    with usage_store.connection() as db:
        rows = db.execute(
            "SELECT * FROM storage_ops ORDER BY id DESC LIMIT ?",
            (max(1, int(limit)),)).fetchall()
    return [dict(row) for row in rows]
