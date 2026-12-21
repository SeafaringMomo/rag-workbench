"""`/api/jobs` merges what the three processes know.

The control plane used to own every job row. Now a split job lives in
`rag-split`'s ledger and an ingest job in `rag-ingest`'s, so the page that lists
"recent work" has to ask all three. The rule that matters is that one service
being down must not empty the page: a partial answer with `unavailable` naming
what is missing is more useful than an error, and it tells the user which page's
history is incomplete.

A job id routes by its prefix (`sp_`, `qa_`, `in_`). The prefix is the only thing
that says which ledger holds it; an id with no known prefix is this process's, and
one that matches nothing anywhere is a 404 rather than a guess.
"""
from __future__ import annotations

import asyncio
import logging

from rag_workbench.core.usage_store import get_job, list_jobs
from rag_workbench.proxy.client import ServiceError, ingest_client, split_client
from rag_workbench.proxy.dispatch import ingest_is_remote, split_is_remote

logger = logging.getLogger(__name__)

SPLIT_PREFIXES = ("sp_", "qa_")
INGEST_PREFIXES = ("in_",)


def _fetch_split(kind: str | None, limit: int) -> list[dict]:
    params = {"limit": limit}
    if kind:
        params["kind"] = kind
    return split_client().request("GET", "/v1/jobs", params=params).get("jobs", [])


def _fetch_ingest(kind: str | None, limit: int) -> list[dict]:
    params = {"limit": limit}
    if kind:
        params["kind"] = kind
    return ingest_client().request("GET", "/v1/jobs", params=params).get("jobs", [])


def _fetch_control(kind: str | None, limit: int) -> list[dict]:
    return list_jobs(kind=kind, limit=limit)


def _sources() -> tuple[tuple[str, object], ...]:
    """The ledgers to merge, decided by where each plane runs.

    A plane in `local` mode writes its jobs to this process's ledger, so there
    is no service to ask and none to miss. Asking anyway would mark the page's
    history incomplete on a deployment where nothing is missing — the default
    one. `reconcile.py` makes the same distinction before it asks a service
    about a stuck document.
    """
    sources: list[tuple[str, object]] = []
    if split_is_remote():
        sources.append(("split", _fetch_split))
    if ingest_is_remote():
        sources.append(("ingest", _fetch_ingest))
    sources.append(("control", _fetch_control))
    return tuple(sources)


def aggregate(kind: str | None, limit: int) -> dict:
    """The three lists, newest first, plus which services did not answer."""
    limit = max(1, min(int(limit), 200))
    sources = _sources()
    jobs: list[dict] = []
    unavailable: list[str] = []
    for name, fetch in sources:
        try:
            jobs.extend(fetch(kind, limit))
        except ServiceError as exc:
            # One service down must not empty the page.
            logger.warning("Job list unavailable service=%s error=%s", name, exc)
            unavailable.append(name)
    jobs.sort(key=lambda job: job.get("created_at") or "", reverse=True)
    return {"jobs": jobs[:limit], "unavailable": unavailable}


async def aggregate_async(kind: str | None, limit: int) -> dict:
    """As `aggregate`, with the three calls in flight together.

    Each service call is blocking (`httpx` sync client, because the services
    themselves are synchronous), so each one runs in its own thread.
    """
    return await asyncio.to_thread(aggregate, kind, limit)


def route_by_prefix(job_id: str) -> str:
    """Which ledger holds `job_id`: `"split"`, `"ingest"` or `"control"`."""
    if job_id.startswith(SPLIT_PREFIXES):
        return "split"
    if job_id.startswith(INGEST_PREFIXES):
        return "ingest"
    return "control"


def fetch_job(job_id: str) -> dict | None:
    """One job from the ledger its prefix names; `None` when it is not there."""
    where = route_by_prefix(job_id)
    if where == "control":
        return get_job(job_id)
    client = split_client() if where == "split" else ingest_client()
    try:
        return client.request("GET", f"/v1/jobs/{job_id}")
    except ServiceError as exc:
        if exc.status == 404:
            return None
        raise
