"""Job history: three ledgers, one list.

The control plane used to own every job row. Now a split job lives in
`rag-split`'s ledger and an ingest job in `rag-ingest`'s, so the page that lists
"recent work" has to ask all three. `rag_workbench.proxy.jobs` does the merging;
these two handlers are its HTTP face.

The body stays a plain list -- the overview page renders it directly, and the
shape is pinned by `test_web_ui.py`. Which services did not answer travels in
`X-Unavailable-Services`: a header keeps one service's outage from turning the
page into an error, without a breaking change to the list.
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response

from rag_core.proxy.client import ServiceError
from rag_workbench.proxy import jobs as jobs_proxy

router = APIRouter()


@router.get("/api/jobs")
async def all_jobs(response: Response, kind: str | None = None, limit: int = 30):
    merged = await jobs_proxy.aggregate_async(kind, limit)
    if merged["unavailable"]:
        response.headers["X-Unavailable-Services"] = ",".join(merged["unavailable"])
    return merged["jobs"]


@router.get("/api/jobs/{job_id}")
async def job_detail(job_id: str):
    try:
        job = jobs_proxy.fetch_job(job_id)
    except ServiceError as exc:
        # The ledger that owns this id is down; the id is well-formed, so an
        # empty 404 would claim the job does not exist.
        raise HTTPException(502, str(exc)) from exc
    if not job:
        raise HTTPException(404, "Job not found")
    return job
