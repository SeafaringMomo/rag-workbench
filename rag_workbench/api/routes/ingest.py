"""Ingest routes: choose the stores, then write the staged chunk set into them.

The three targets are independent switches. `/api/ingest/targets` reports what
each would resolve to *before* anything is written (including whether the MCP
gateway is reachable), so the page can disable a target instead of failing the
job. Names are resolved server-side: LightRAG fixes its Milvus collection name
from the workspace, model and dimension, so the UI must not pretend a
collection can be named freely.
"""
from __future__ import annotations

import uuid

from fastapi import APIRouter, BackgroundTasks, HTTPException
from pydantic import BaseModel, Field

from rag_workbench.api import runtime
from rag_workbench.config import settings
from rag_workbench.proxy.dispatch import ingest_is_remote
from rag_workbench.shared.settings import RunSettings
from rag_workbench.core.usage_store import (add_job_item, connection, create_job,
                                        get_job, update_job)
from rag_workbench.services import engines
from rag_workbench.ingest_plane import ingest
from rag_workbench.shared import staging

router = APIRouter()


class TargetSettings(BaseModel):
    enabled: bool = False
    bucket: str | None = None
    database: str | None = None
    workspace: str | None = None


class IngestTargets(BaseModel):
    minio: TargetSettings = Field(default_factory=TargetSettings)
    milvus: TargetSettings = Field(default_factory=TargetSettings)
    neo4j: TargetSettings = Field(default_factory=TargetSettings)


class IngestRequest(BaseModel):
    doc_ids: list[str] = Field(min_length=1, max_length=100)
    targets: IngestTargets


@router.get("/api/ingest/documents")
async def staged_documents():
    """Documents that have a staged chunk set and are not indexed yet.

    This is the ingest page's pick list. It reads the `documents` rows rather
    than the split job history, so a document whose split job was pruned is
    still ingestable — the staged files, not the job, are the source of truth.
    """
    with connection() as db:
        rows = db.execute(
            "SELECT id,name,status,chunks,chunker,parse_engine,qa_pairs,"
            "created_at FROM documents WHERE status='chunked' "
            "ORDER BY created_at DESC").fetchall()
    items = []
    for row in rows:
        document = dict(row)
        document["staged"] = staging.has_chunkset(document["id"])
        if document["staged"]:
            items.append(document)
    return {"documents": items, "total": len(items)}


@router.get("/api/ingest/targets")
async def targets():
    """Resolved names, availability and warnings for each storage target."""
    import asyncio
    import os

    minio_available = True
    minio_error = ""
    minio_ready = True
    try:
        # A probe through the port, which is the same path a write takes. A
        # missing bucket is a first-write fact, not an outage: the write
        # establishes it, so the page says so rather than disabling the target.
        from rag_workbench.ports.errors import UpstreamError
        from rag_workbench.runtime import runtime
        try:
            runtime().objects().list(engines.lightrag_bucket(), limit=1)
        except UpstreamError as exc:
            if exc.status != 404:
                raise
            minio_ready = False
    except Exception as exc:  # the backend being down is an expected state
        minio_available = False
        minio_error = str(exc)[:200]

    databases: list[str] = []
    try:
        client = await asyncio.to_thread(_milvus_client)
        if client is not None:
            databases = list(client.list_databases())
    except Exception as exc:
        runtime.logger.warning("Milvus database listing failed: %s", exc)

    workspace = engines.lightrag_workspace()
    # Already carries LightRAG's `<model>_<dim>d` suffix when both are known;
    # the route must not append a second one.
    resolved_collection = engines.lightrag_collection("chunks")
    return {
        "minio": {"available": minio_available, "error": minio_error,
                  "bucket": engines.lightrag_bucket(), "bucket_ready": minio_ready},
        "milvus": {"available": True,
                   "databases": databases,
                   "database": settings.milvus_database,
                   "workspace": workspace,
                   "collection": resolved_collection},
        "neo4j": {"available": True,
                  "workspace": workspace,
                  "database": os.getenv("NEO4J_DATABASE", "")},
        "profiles": {name: {"skip_kg": spec[2],
                            "retrievable": ingest.RETRIEVABLE[name]}
                     for name, spec in ingest.PROFILES.items()},
    }


@router.post("/api/ingest/jobs")
async def create_ingest_job(req: IngestRequest,
                            background_tasks: BackgroundTasks = None):
    minio = req.targets.minio
    milvus = req.targets.milvus
    neo4j = req.targets.neo4j
    try:
        plan = ingest.plan(minio=minio.enabled, milvus=milvus.enabled,
                           neo4j=neo4j.enabled)
    except ingest.IngestTargetError as exc:
        raise HTTPException(422, str(exc)) from exc

    targets = ingest.Targets(
        minio=minio.enabled, milvus=milvus.enabled, neo4j=neo4j.enabled,
        bucket=minio.bucket or "",
        milvus_database=milvus.database or "",
        milvus_workspace=milvus.workspace or "",
        neo4j_database=neo4j.database or "",
        neo4j_workspace=neo4j.workspace or "")

    documents: list[dict] = []
    with connection() as db:
        for doc_id in req.doc_ids:
            row = db.execute("SELECT id,name,status FROM documents WHERE id=?",
                             (doc_id,)).fetchone()
            if not row:
                raise HTTPException(404, f"Document {doc_id} not found")
            if not staging.has_chunkset(doc_id):
                raise HTTPException(409, f"Document {doc_id} has no staged chunk set")
            documents.append(dict(row))

    doc_ids = [d["id"] for d in documents]
    if ingest_is_remote():
        return _submit_remote_ingest(doc_ids, targets, plan)

    job_id = uuid.uuid4().hex
    create_job(job_id, "ingest", {"profile": plan.profile,
                                  "targets": targets.describe()})
    for document in documents:
        add_job_item(job_id, document["id"], document["name"])
    update_job(job_id, status="running", message="已加入入库队列")

    # Frozen here, at submit time: a job that waits in the queue must run with
    # the numbers the user saw when they submitted it.
    background_tasks.add_task(run_ingest_job, job_id, doc_ids,
                              targets, plan, RunSettings.snapshot())
    return {"job_id": job_id, "status": "queued", "profile": plan.profile,
            "retrievable": plan.retrievable, "warnings": plan.warnings,
            "documents": len(documents)}


def _submit_remote_ingest(doc_ids: list[str], targets: ingest.Targets,
                          plan: ingest.IngestPlan) -> dict:
    """Mark `ingesting` here, run the write there.

    The row is this process's, so the `ingesting` state that stops a second job
    picking the same document is set before the bytes leave. A 409 from the
    service means it is already being written: the mark rolls back to `chunked`
    rather than leaving the document stuck.
    """
    from rag_workbench.proxy.client import ServiceError, ingest_client
    with connection() as db:
        for doc_id in doc_ids:
            db.execute("UPDATE documents SET status='ingesting' WHERE id=?", (doc_id,))
    try:
        submitted = ingest_client().request(
            "POST", "/v1/jobs", json={"doc_ids": doc_ids,
                                      "targets": targets.describe()})
    except ServiceError as exc:
        with connection() as db:
            for doc_id in doc_ids:
                db.execute(
                    "UPDATE documents SET status='chunked' WHERE id=?", (doc_id,))
        raise HTTPException(502, str(exc)) from exc
    return {"job_id": submitted.get("job_id"), "status": "queued",
            "profile": plan.profile, "retrievable": plan.retrievable,
            "warnings": plan.warnings, "documents": len(doc_ids)}


def run_ingest_job(job_id: str, doc_ids: list[str], targets: ingest.Targets,
                   plan: ingest.IngestPlan,
                   snapshot: RunSettings | None = None) -> None:
    """Background body: one document at a time, failures isolated."""
    from rag_workbench.core import usage_scope

    with usage_scope.scoped(usage_scope.DOMAIN_INGEST, job_id):
        failures = 0
        for doc_id in doc_ids:
            try:
                ingest.ingest_document(job_id=job_id, doc_id=doc_id,
                                       targets=targets, plan=plan,
                                       snapshot=snapshot)
            except Exception:
                failures += 1
                runtime.logger.exception("Ingest item failed job_id=%s doc_id=%s",
                                         job_id, doc_id)
        job = get_job(job_id) or {}
        items = job.get("items") or []
        failed = [item for item in items if item["status"] == "failed"]
        if failed and len(failed) == len(items):
            update_job(job_id, status="failed", message="全部文档入库失败")
        elif failed:
            update_job(job_id, status="partial",
                       message=f"{len(failed)} 个文档失败")
        else:
            update_job(job_id, status="completed", message="入库完成")


@router.delete("/api/ingest/documents/{doc_id}")
async def delete_document(doc_id: str):
    """Remove a document from its index and from staging."""
    with connection() as db:
        row = db.execute(
            "SELECT name,ingest_profile,milvus_database,neo4j_database,engine "
            "FROM documents WHERE id=?", (doc_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Document not found")
    try:
        ingest.delete_document(
            doc_id, profile=row["ingest_profile"] or "",
            milvus_database=row["milvus_database"] or "",
            neo4j_database=row["neo4j_database"] or "",
            workspace=engines.lightrag_workspace())
    except Exception as exc:
        raise HTTPException(502, str(exc)) from exc
    with connection() as db:
        db.execute("DELETE FROM documents WHERE id=?", (doc_id,))
    return {"success": True, "id": doc_id}


def _milvus_client():
    from rag_workbench.core.settings_store import milvus_client
    return milvus_client()
