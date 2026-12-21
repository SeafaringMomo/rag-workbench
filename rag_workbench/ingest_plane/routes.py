"""The ingest service's `/v1` surface.

Writes (`/v1/jobs`, `/v1/index/text`, the delete), reads that need an engine
(`/v1/query`, the graph endpoints), and the two probes. The control plane's
`/api/ingest/*`, `/api/chat` and `/api/graph/*` call the same functions when it
runs everything in one process and proxy here when it does not.

`targets` arrives as a mapping because the control plane resolved and described
it: this process must not re-derive the storage names from its own `.env` and
disagree about which database a document went into.
"""
from __future__ import annotations

import uuid

from fastapi import APIRouter, BackgroundTasks, HTTPException
from pydantic import BaseModel, Field

from rag_workbench.core.usage_store import (add_job_item, create_job, get_job,
                                           list_jobs, update_job)
from rag_workbench.ingest_plane import ingest
from rag_workbench.ingest_plane import jobs as ingest_jobs
from rag_workbench.shared.settings import RunSettings
from rag_workbench.strategies import engine_cache, register_builtin

router = APIRouter()


class TargetSpec(BaseModel):
    """The control plane's `Targets.describe()`, as the service receives it."""

    minio: bool = False
    milvus: bool = True
    neo4j: bool = True
    bucket: str = ""
    milvus_database: str = ""
    milvus_workspace: str = ""
    neo4j_database: str = ""
    neo4j_workspace: str = ""


class IngestJob(BaseModel):
    doc_ids: list[str] = Field(..., min_length=1)
    targets: TargetSpec

    def to_targets(self) -> ingest.Targets:
        return ingest.Targets(**self.targets.model_dump())


class QueryRequest(BaseModel):
    message: str
    top_k: int | None = None
    chat_model: str | None = None
    embedding_model: str | None = None
    collection_name: str | None = None


@router.get("/v1/healthz")
async def healthz():
    return {"status": "ok"}


@router.get("/v1/jobs")
async def jobs(kind: str | None = None, limit: int = 30):
    return {"jobs": list_jobs(kind=kind, limit=max(1, min(limit, 200)))}


@router.get("/v1/jobs/{job_id}")
async def job(job_id: str):
    found = get_job(job_id)
    if not found:
        raise HTTPException(404, "Job not found")
    return found


@router.post("/v1/jobs")
async def create_ingest_job(req: IngestJob, background_tasks: BackgroundTasks = None):
    targets = req.to_targets()
    plan = ingest.plan(minio=targets.minio, milvus=targets.milvus,
                       neo4j=targets.neo4j)
    job_id = f"in_{uuid.uuid4().hex}"
    create_job(job_id, "ingest", {"profile": plan.profile,
                                  "targets": targets.describe()})
    for doc_id in req.doc_ids:
        add_job_item(job_id, doc_id, doc_id)
    update_job(job_id, status="running", message="已加入入库队列")
    background_tasks.add_task(ingest_jobs.run_ingest_job, job_id=job_id,
                              doc_ids=req.doc_ids, targets=targets, plan=plan,
                              snapshot=RunSettings.snapshot())
    return {"job_id": job_id, "status": "queued", "profile": plan.profile,
            "retrievable": plan.retrievable, "warnings": plan.warnings}


@router.get("/v1/targets")
async def targets():
    """Which stores this process can reach, for the ingest page's checkboxes."""
    plan = ingest.plan(minio=True, milvus=True, neo4j=True)
    return {"profile": plan.profile, "retrievable": plan.retrievable,
            "warnings": plan.warnings, "targets": plan.targets.describe(),
            "registered": engine_cache_names()}


def engine_cache_names() -> list[str]:
    register_builtin()
    from rag_workbench import strategies
    return strategies.names()


@router.post("/v1/index/text")
def index_text(req: dict):
    """The legacy line's synchronous write: one staged document, no job.

    The document must already be staged: the split plane owns writing slices,
    and a second writer here would be a second definition of what a staged
    document is. The caller passes the resolved targets, so a document written
    by the control plane and one written by this process land in the same place.
    """
    doc_id = str(req.get("doc_id") or "")
    if not doc_id:
        raise HTTPException(422, "doc_id is required")
    target_spec = req.get("targets") or {}
    targets = ingest.Targets(**{key: target_spec.get(key, (key in {"minio", "milvus", "neo4j"}))
                                for key in ("minio", "milvus", "neo4j", "bucket",
                                            "milvus_database", "milvus_workspace",
                                            "neo4j_database", "neo4j_workspace")})
    plan = ingest.plan(minio=targets.minio, milvus=targets.milvus,
                       neo4j=targets.neo4j)
    job_id = f"in_{uuid.uuid4().hex}"
    create_job(job_id, "ingest", {"profile": plan.profile, "legacy": True})
    add_job_item(job_id, doc_id, req.get("filename") or doc_id)
    update_job(job_id, status="running", message="同步入库")
    try:
        result = ingest.ingest_document(job_id=job_id, doc_id=doc_id,
                                        targets=targets, plan=plan,
                                        snapshot=RunSettings.snapshot())
    except Exception as exc:
        update_job(job_id, status="failed", error=str(exc)[:2000])
        raise HTTPException(502, str(exc)[:300]) from exc
    update_job(job_id, status="completed", message="入库完成")
    return result


@router.delete("/v1/documents/{doc_id}")
def delete_document(doc_id: str):
    ingest.delete_document(doc_id)
    return {"document_id": doc_id, "status": "deleted"}


@router.post("/v1/query")
def query(req: QueryRequest):
    """The chat page's retrieval-and-answer, against this process's index.

    The signature mirrors `chat.answer`; the control plane's `/api/chat` accepts
    a richer request and calls whichever process owns the index. Keeping the
    subset identical is what stops the two deployments answering differently.
    """
    from rag_workbench.ingest_plane import chat
    kwargs: dict = {}
    if req.top_k is not None:
        kwargs["top_k"] = req.top_k
    if req.chat_model:
        kwargs["chat_model"] = req.chat_model
    if req.embedding_model:
        kwargs["embedding_model"] = req.embedding_model
    if req.collection_name:
        kwargs["collection_name"] = req.collection_name
    return chat.answer(req.message, **kwargs)


@router.get("/v1/status")
def status():
    """The engine cache's contents, for the overview page's health row."""
    register_builtin()
    return {"engines": engine_cache.engine_cache().describe()}
