"""Usage ledger and recent-error routes.

`/api/usage` now spans three ledgers: this process's own (legacy/other model
calls) and each service's `/v1/usage/summary`. The split and ingest processes
own the ledgers their work writes to, so the page showing "all model calls" has
to ask all three and add them up.

The merge keeps the shape the frontend pins (`webui/src/api/types.ts`
`UsageSummary`): scalar totals summed, `domains` and `models` summed per key,
`recent` concatenated and re-sorted newest first. A service that does not answer
is named in `X-Unavailable-Services` — the same header `/api/jobs` uses — and the
partial total is returned rather than an error.

`/api/usage/jobs/{job_id}` and `/api/logs/recent-errors` stay local: a job id
routes to one ledger by its prefix (`rag_workbench.proxy.jobs`), and the error
log is this process's own file.
"""
from __future__ import annotations

import asyncio
import logging
import re

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response

from rag_core.config import settings
from rag_core.proxy.client import ServiceError, ingest_client, split_client
from rag_core.usage_store import usage_for_job, usage_summary

logger = logging.getLogger(__name__)

router = APIRouter()

DOMAINS = {"split", "ingest", "chat", "other"}

# The scalar totals summed across ledgers. `total_tokens` is the sum of the
# other two and is summed explicitly (not re-derived) so a provider that reports
# a differing total still adds up across services.
_SCALAR_FIELDS = ("calls", "successes", "input_tokens", "output_tokens",
                  "total_tokens")
# A `domains` row has no `successes`; it is the four `UsageTotals` fields.
_DOMAIN_FIELDS = ("calls", "total_tokens", "input_tokens", "output_tokens")

_ERROR_LINE = re.compile(
    r"^(\S+\s+\S+)\s+(ERROR|CRITICAL)\s+([^ ]+)(?:\s+\[[^]]+\])?\s+(.*)$")
_SECRET = re.compile(r"(api[_-]?key|token|authorization)\s*[:=]\s*\S+", re.I)


def _service_summary(make_client) -> dict:
    return make_client().request("GET", "/v1/usage/summary")


def _fetch_all() -> tuple[list[dict], list[str]]:
    """Every ledger's summary, plus the names of those that did not answer."""
    summaries = [usage_summary()]
    unavailable: list[str] = []
    for name, make_client in (("split", split_client), ("ingest", ingest_client)):
        try:
            summaries.append(_service_summary(make_client))
        except ServiceError as exc:
            logger.warning("Usage summary unavailable service=%s error=%s", name, exc)
            unavailable.append(name)
    return summaries, unavailable


def merge_summaries(summaries: list[dict]) -> dict:
    """Add several `usage_summary()` bodies into the shape the page pins.

    Scalars add; `domains` and `models` add per key; `recent` concatenates and is
    re-sorted newest first, then trimmed. A missing key in one ledger (a domain
    with no calls) is simply absent from that ledger's contribution, so the sum
    is the same as if it held zeros.
    """
    merged = {field: 0 for field in _SCALAR_FIELDS}
    domains: dict[str, dict] = {}
    models: dict[str, dict] = {}
    recent: list[dict] = []

    for summary in summaries:
        for field in _SCALAR_FIELDS:
            merged[field] += int(summary.get(field) or 0)
        for domain, row in (summary.get("domains") or {}).items():
            bucket = domains.setdefault(domain, {"domain": domain,
                                                **{f: 0 for f in _DOMAIN_FIELDS}})
            for field in _DOMAIN_FIELDS:
                bucket[field] += int(row.get(field) or 0)
        for row in summary.get("models") or []:
            bucket = models.setdefault(row.get("model") or "",
                                       {"model": row.get("model") or "",
                                        "calls": 0, "total_tokens": 0,
                                        "successes": 0})
            bucket["calls"] += int(row.get("calls") or 0)
            bucket["total_tokens"] += int(row.get("total_tokens") or 0)
            bucket["successes"] += int(row.get("successes") or 0)
        recent.extend(summary.get("recent") or [])

    recent.sort(key=lambda row: row.get("created_at") or "", reverse=True)
    return {**merged,
            "models": [models[key] for key in sorted(models)],
            "domains": domains,
            "recent": recent[:30]}


@router.get("/api/usage")
async def usage(response: Response, domain: str | None = None):
    """Totals overall, or for one domain when `domain` is given.

    The split and ingest pages ask for their own domain so the number they show
    is the cost of that step, not of the whole workbench. The sum spans the
    services' ledgers, so a split job's cost shows up here even though it was
    recorded in `rag-split`'s database.
    """
    if domain is not None and domain not in DOMAINS:
        raise HTTPException(422, f"unknown usage domain {domain!r}")
    summaries, unavailable = await asyncio.to_thread(_fetch_all)
    if unavailable:
        response.headers["X-Unavailable-Services"] = ",".join(unavailable)
    summary = merge_summaries(summaries)
    if domain is None:
        return summary
    return {**summary, "domain": domain,
            "totals": summary["domains"].get(domain, {
                "domain": domain, "calls": 0, "total_tokens": 0,
                "input_tokens": 0, "output_tokens": 0})}


@router.get("/api/usage/jobs/{job_id}")
async def job_usage(job_id: str):
    """Model cost of one split or ingest job.

    This stays local: the job id is carried on every usage row inside the
    ledger that wrote it, and a page's "this run" column reads the job object it
    already holds from `/api/jobs`, so there is no second round trip to make.
    """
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
