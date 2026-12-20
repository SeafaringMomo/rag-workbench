"""Usage ledger and recent-error routes.

Both read local state only: the SQLite usage ledger and the log file. Error
summaries are redacted before they leave the process — a provider exception can
carry a prompt fragment, a URL or a credential.
"""
from __future__ import annotations

import re

from fastapi import APIRouter, HTTPException

from rag_workbench.config import settings
from rag_workbench.core.usage_store import usage_for_job, usage_summary

router = APIRouter()

DOMAINS = {"split", "ingest", "chat", "other"}

_ERROR_LINE = re.compile(
    r"^(\S+\s+\S+)\s+(ERROR|CRITICAL)\s+([^ ]+)(?:\s+\[[^]]+\])?\s+(.*)$")
_SECRET = re.compile(r"(api[_-]?key|token|authorization)\s*[:=]\s*\S+", re.I)


@router.get("/api/usage")
async def usage(domain: str | None = None):
    """Totals overall, or for one domain when `domain` is given.

    The split and ingest pages ask for their own domain so the number they show
    is the cost of that step, not of the whole workbench.
    """
    if domain is not None and domain not in DOMAINS:
        raise HTTPException(422, f"unknown usage domain {domain!r}")
    summary = usage_summary()
    if domain is None:
        return summary
    return {**summary, "domain": domain,
            "totals": summary["domains"].get(domain, {
                "domain": domain, "calls": 0, "total_tokens": 0,
                "input_tokens": 0, "output_tokens": 0})}


@router.get("/api/usage/jobs/{job_id}")
async def job_usage(job_id: str):
    """Model cost of one split or ingest job."""
    return {"job_id": job_id, **usage_for_job(job_id)}


@router.get("/api/logs/recent-errors")
async def recent_errors(limit: int = 50):
    limit = max(1, min(limit, 200))
    try:
        with open(settings.log_path, "r", encoding="utf-8") as log_file:
            lines = log_file.readlines()
    except FileNotFoundError:
        return {"path": settings.log_path, "errors": []}
    errors = []
    for line in lines:
        if " ERROR " not in line and " CRITICAL " not in line:
            continue
        match = _ERROR_LINE.match(line.rstrip())
        if match:
            # Exception messages can contain prompts, URLs, or provider details.
            if "Traceback" in match.group(4):
                summary = "Exception recorded; see local log file for details."
            else:
                summary = _SECRET.sub(r"\1=[redacted]", match.group(4))
            errors.append({"time": match.group(1), "level": match.group(2),
                           "logger": match.group(3), "summary": summary[:180]})
        else:
            errors.append({"summary": "Error recorded; see local log file for details."})
    return {"path": settings.log_path, "errors": errors[-limit:]}
