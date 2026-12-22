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
    # The LightRAG branch: the control plane's chat page sends these, and the
    # engine in this process is the one that can answer them.
    engine: str = "native"
    mode: str = "mix"
    chunk_top_k: int | None = None
    conversation_history: list[dict[str, str]] = []


class GraphRequest(BaseModel):
    label: str = "*"
    max_depth: int = 2
    max_nodes: int = 200


class LabelSearchRequest(BaseModel):
    query: str
    limit: int = 30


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
    """The chat page's answer, against this process's index.

    `engine=lightrag` answers through the graph index with sources and entities
    (`answer_with_sources`); anything else uses the native chunk store. The
    control plane forwards the request and returns this body unchanged, so a
    single definition of the answer shape serves both.
    """
    if req.engine == "lightrag":
        from rag_workbench.services import lightrag_engine
        engine = lightrag_engine.get_engine()
        return engine.answer_with_sources(
            req.message, mode=req.mode,
            top_k=req.top_k if req.top_k is not None else 60,
            chunk_top_k=req.chunk_top_k if req.chunk_top_k is not None else 20,
            conversation_history=list(req.conversation_history or []))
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


@router.post("/v1/graph/labels/popular")
def graph_popular(req: dict | None = None):
    """The graph page's opening view: entities by degree."""
    from rag_workbench.services import lightrag_engine
    limit = int((req or {}).get("limit") or 60)
    return {"labels": lightrag_engine.get_engine().popular_labels(limit)}


@router.post("/v1/graph/labels/search")
def graph_label_search(req: LabelSearchRequest):
    from rag_workbench.services import lightrag_engine
    return {"labels": lightrag_engine.get_engine().search_labels(req.query, req.limit)}


@router.post("/v1/graph/subgraph")
def graph_subgraph(req: GraphRequest):
    """The bounded subgraph, normalized to the shape the canvas renders."""
    from rag_workbench.services import lightrag_engine
    result = lightrag_engine.get_engine().graph(req.label, req.max_depth,
                                                req.max_nodes)
    return _normalize_graph(result, req.label)


@router.get("/v1/graph/status")
def graph_status():
    """The LightRAG engine's configuration, for the chat page's status line."""
    from rag_workbench.services import lightrag_engine
    engine = lightrag_engine.get_engine()
    try:
        binding = engine.binding
    except Exception as exc:
        raise HTTPException(503, f"LightRAG is unavailable: {exc}") from exc
    return {"started": engine._started,
            "engine": "lightrag",
            "chat_model": binding.chat_model,
            "embedding_model": binding.embedding_model,
            "embedding_dim": binding.embedding_dim,
            "vector_storage": engine.vector_storage or "default",
            "graph_storage": engine.graph_storage or "default",
            "working_dir": str(engine.working_dir),
            "workspace": engine.workspace,
            "collections": engine.collection_names()}


def _normalize_graph(result, label: str) -> dict:
    """LightRAG's Pydantic graph objects as the plain shape the canvas wants."""
    nodes = []
    for node in getattr(result, "nodes", None) or []:
        properties = dict(getattr(node, "properties", None) or {})
        labels = [x for x in (getattr(node, "labels", None) or []) if x]
        nodes.append({"id": str(getattr(node, "id", "")),
                      "label": labels[0] if labels else properties.get("entity_id", ""),
                      "type": properties.get("entity_type", "UNKNOWN"),
                      "properties": properties})
    edges = []
    for edge in getattr(result, "edges", None) or []:
        properties = dict(getattr(edge, "properties", None) or {})
        edges.append({"id": str(getattr(edge, "id", "")),
                      "source": str(getattr(edge, "source", "")),
                      "target": str(getattr(edge, "target", "")),
                      "description": properties.get("description", ""),
                      "keywords": properties.get("keywords", ""),
                      "weight": properties.get("weight", 1.0)})
    return {"label": label, "nodes": nodes, "edges": edges,
            "truncated": bool(getattr(result, "is_truncated", False))}


@router.get("/v1/status")
def status():
    """The engine cache's contents, for the overview page's health row."""
    register_builtin()
    return {"engines": engine_cache.engine_cache().describe()}
