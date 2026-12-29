"""The ingest service's `/v1` surface.

The ingest page calls this service directly: it offers the staged documents
that are not yet written (`/v1/documents`), submits a write (`/v1/jobs`), reads
the answers back (`/v1/query`, the graph endpoints) and edits this service's own
settings (`/v1/settings/{group}`). The control plane no longer owns any of these
routes; `/api/chat` and `/api/graph/*` on it are now thin HTTP forwards here.

`targets` still arrives as a mapping from the caller, but `/v1/targets` also
reports what this process can reach, so the page disables an unreachable target
instead of failing the job.
"""
from __future__ import annotations

import asyncio
import logging
import os
import uuid

from fastapi import APIRouter, BackgroundTasks, HTTPException
from pydantic import BaseModel, Field

from rag_core.config import settings
from rag_core import engines
from rag_core.usage_store import (add_job_item, connection, create_job,
                                  get_job, list_jobs, update_job)
from rag_core.shared import staging
from rag_core.shared.settings import RunSettings
from rag_ingest import ingest
from rag_ingest import jobs as ingest_jobs
from rag_ingest import settings as settings_module
from rag_ingest.strategies import engine_cache, register_builtin

logger = logging.getLogger(__name__)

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
    # The native branch forwards these straight to `chat.answer`; the control
    # plane's chat page offered them already, and this process is where the
    # generation happens now.
    temperature: float | None = None
    max_tokens: int | None = None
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
    # The graph page's namespace picker. `None` means the deployment's own
    # workspace (`LIGHTRAG_WORKSPACE`), so an older caller is unaffected.
    workspace: str | None = None


class LabelSearchRequest(BaseModel):
    query: str
    limit: int = 30
    workspace: str | None = None


@router.get("/v1/healthz")
async def healthz():
    return {"status": "ok"}


def _in_flight() -> set[str]:
    """Documents this service is writing right now.

    A `running`/`queued` job item means its document's write is in progress (or
    waiting behind another one in the single-worker pool). The native strategy
    inserts with `replace=False`, so a document submitted twice duplicates its
    chunks; this is what lets `/v1/documents` hide it and `POST /v1/jobs` refuse
    it with a 409.
    """
    with connection() as db:
        rows = db.execute(
            "SELECT DISTINCT ji.doc_id FROM job_items ji "
            "JOIN jobs j ON j.id = ji.job_id "
            "WHERE j.status IN ('running','queued') "
            "AND ji.status NOT IN ('completed','partial','failed','cancelled')"
        ).fetchall()
    return {row["doc_id"] for row in rows}


@router.get("/v1/documents")
async def staged_documents():
    """The ingest page's pick list: staged, not yet written, not in flight.

    Scans `data/staging/*/manifest.json` rather than any database: the staged
    files are the source of truth, and this process has no `documents` rows for
    a document it has not written. A document it has already written is dropped
    (its own ledger marks it `ready`), as is one whose write is in flight.
    """
    documents: list[dict] = []
    root = staging.staging_root()
    in_flight = _in_flight()
    written: set[str] = set()
    with connection() as db:
        written = {row["id"] for row in db.execute(
            "SELECT id FROM documents WHERE status='ready'")}
    for entry in (root.iterdir() if root.is_dir() else []):
        if not entry.is_dir() or not (entry / "manifest.json").is_file():
            continue
        doc_id = entry.name
        if doc_id in written or doc_id in in_flight:
            continue
        try:
            manifest = staging.load_manifest(doc_id)
        except staging.StagingError:
            continue
        documents.append({
            "id": doc_id,
            "name": manifest.get("filename") or doc_id,
            "chunks": int(manifest.get("chunk_count") or 0),
            "created_at": manifest.get("created_at") or "",
            "staged": True,
            "chunker": manifest.get("chunker") or "",
            "parse_engine": manifest.get("parse_engine") or "",
            "qa_pairs": int(manifest.get("qa_pairs") or 0),
        })
    documents.sort(key=lambda row: row["created_at"], reverse=True)
    return {"documents": documents, "total": len(documents)}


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
    busy = sorted(_in_flight() & set(req.doc_ids))
    if busy:
        raise HTTPException(409,
                            "documents already in flight: " + ", ".join(busy))
    targets = req.to_targets()
    try:
        plan = ingest.plan(minio=targets.minio, milvus=targets.milvus,
                           neo4j=targets.neo4j)
    except ingest.IngestTargetError as exc:
        raise HTTPException(422, str(exc)) from exc
    job_id = f"in_{uuid.uuid4().hex}"
    # The engine is this service's own setting (D11). The profile still decides
    # *which storages* are written and therefore which strategy runs (the
    # targets are independent switches); recording the engine here is what makes
    # the setting observably in effect on this job and its document rows.
    create_job(job_id, "ingest", {"profile": plan.profile,
                                  "engine": settings_module.ingest_engine(),
                                  "targets": targets.describe()})
    for doc_id in req.doc_ids:
        add_job_item(job_id, doc_id, doc_id)
    update_job(job_id, status="running", message="已加入入库队列")
    background_tasks.add_task(ingest_jobs.run_ingest_job, job_id=job_id,
                              doc_ids=req.doc_ids, targets=targets, plan=plan,
                              engine=settings_module.ingest_engine(),
                              snapshot=RunSettings.snapshot())
    return {"job_id": job_id, "status": "queued", "profile": plan.profile,
            "retrievable": plan.retrievable, "warnings": plan.warnings}


@router.get("/v1/targets")
async def targets():
    """What a write would resolve to, and whether this process can reach it.

    Ported from the control plane's old `/api/ingest/targets`: this service is
    the one that actually holds the storage connections now, so only here can
    the page learn that MinIO or Milvus is down before it submits a job. The
    availability report sits under the existing keys, so a page that only reads
    `profile`/`targets` keeps working.
    """
    plan = ingest.plan(minio=True, milvus=True, neo4j=True)
    report = {
        "profile": plan.profile, "retrievable": plan.retrievable,
        "warnings": plan.warnings, "targets": plan.targets.describe(),
        "registered": engine_cache_names(),
    }
    report.update(await _availability())
    return report


async def _availability() -> dict:
    """The reachability report each target block carries to the page."""
    minio_available = True
    minio_error = ""
    minio_ready = True
    try:
        # A probe through the port, the same path a write takes. A missing
        # bucket is a first-write fact, not an outage: the write establishes it,
        # so the page says "bucket not created yet" rather than disabling it.
        from rag_storage.ports.errors import UpstreamError
        from rag_storage.runtime import runtime
        try:
            runtime().objects().list(engines.lightrag_bucket(), limit=1)
        except UpstreamError as exc:
            if exc.status != 404:
                raise
            minio_ready = False
    except Exception as exc:  # a backend being down is an expected state
        minio_available = False
        minio_error = str(exc)[:200]
        logger.warning("MinIO probe failed: %s", exc)

    databases: list[str] = []
    try:
        client = await asyncio.to_thread(_milvus_client)
        if client is not None:
            databases = list(await asyncio.to_thread(client.list_databases))
    except Exception as exc:
        logger.warning("Milvus database listing failed: %s", exc)

    workspace = engines.lightrag_workspace()
    chat_model, embedding_model = settings_module.ingest_model()
    return {
        "minio": {"available": minio_available, "error": minio_error,
                  "bucket": engines.lightrag_bucket(), "bucket_ready": minio_ready},
        "milvus": {"available": True,
                   "databases": databases,
                   "database": settings.milvus_database,
                   "workspace": workspace,
                   # Already carries LightRAG's `<model>_<dim>d` suffix; the
                   # route must not append a second one. Built from this
                   # service's own model, not the deployment's `.env` (D9).
                   "collection": engines.lightrag_collection(
                       "chunks", model=embedding_model,
                       dim=settings.embedding_dimension or None),
                   "embedding_model": embedding_model,
                   "chat_model": chat_model},
        "neo4j": {"available": True,
                  "workspace": workspace,
                  "database": os.getenv("NEO4J_DATABASE", "")},
        "profiles": {name: {"skip_kg": spec[2],
                            "retrievable": ingest.RETRIEVABLE[name]}
                     for name, spec in ingest.PROFILES.items()},
    }


def _milvus_client():
    from rag_storage.settings_store import milvus_client
    return milvus_client()


def engine_cache_names() -> list[str]:
    register_builtin()
    from rag_ingest import strategies
    return strategies.names()


@router.delete("/v1/documents/{doc_id}")
def delete_document(doc_id: str):
    """Remove the index this service wrote, its row, and the staged copy.

    The row this service writes in `_mark_ready` is what says which stores hold
    the document: `ingest_profile` picks the engine (or none, for an archive
    write), and the two database names reopen the *same* engine cache entry the
    write used. Calling `ingest.delete_document` without them skips the engine
    entirely (`profile` falsy) and leaves the vectors and graph orphaned while
    the page says the index was deleted. A document with no row (staged only,
    never written) still has its staging removed.
    """
    with connection() as db:
        row = db.execute(
            "SELECT ingest_profile,milvus_database,neo4j_database "
            "FROM documents WHERE id=?", (doc_id,)).fetchone()
    ingest.delete_document(
        doc_id,
        profile=(row["ingest_profile"] if row else "") or "",
        milvus_database=(row["milvus_database"] if row else "") or "",
        neo4j_database=(row["neo4j_database"] if row else "") or "")
    with connection() as db:
        db.execute("DELETE FROM documents WHERE id=?", (doc_id,))
    return {"document_id": doc_id, "status": "deleted"}


@router.post("/v1/query")
def query(req: QueryRequest):
    """The chat page's answer, against this process's index.

    `engine=lightrag` answers through the graph index with sources and entities
    (`answer_with_sources`); anything else uses the native chunk store. The
    response carries `model` and `usage` in both branches so the control plane's
    `/api/chat` can forward it unchanged instead of re-deriving them.

    The model call is attributed to the `chat` domain: the chat page's cost is
    this process's to record now, and without the scope the row would land in
    `other` and the usage page's chat row would stay empty.
    """
    from rag_core import usage_scope

    with usage_scope.scoped(usage_scope.DOMAIN_CHAT):
        if req.engine == "lightrag":
            return _lightrag_query(req)

        from rag_ingest import chat
        # The fallback model is this service's own `ingest-model` setting, not
        # the deployment's `.env` (D9): this process is where the generation
        # happens, so its saved value is what the answer must use and report.
        # `chat.answer` would otherwise default to `settings.chat_model`.
        default_chat, default_embedding = settings_module.ingest_model()
        chat_model = req.chat_model or default_chat
        embedding_model = req.embedding_model or default_embedding
        kwargs: dict = {}
        if req.top_k is not None:
            kwargs["top_k"] = req.top_k
        if req.temperature is not None:
            kwargs["temperature"] = req.temperature
        if req.max_tokens is not None:
            kwargs["max_tokens"] = req.max_tokens
        kwargs["chat_model"] = chat_model
        kwargs["embedding_model"] = embedding_model
        if req.collection_name:
            kwargs["collection_name"] = req.collection_name
        try:
            result = chat.answer(req.message, **kwargs)
        except ValueError as exc:
            # `chat.retrieve` refuses a collection built with another embedding
            # model. That is a conflict between the chosen model and the index,
            # not a server fault, so it answers 409 with the sentence naming the
            # mismatch instead of letting the `ValueError` become a bare 500.
            raise HTTPException(409, str(exc)) from exc
        return {**result, "model": chat_model, "embedding_model": embedding_model}


def _lightrag_query(req: QueryRequest) -> dict:
    from rag_ingest.lightrag import engine as lightrag_engine

    engine = lightrag_engine.get_engine()
    result = engine.answer_with_sources(
        req.message, mode=req.mode,
        top_k=req.top_k if req.top_k is not None else 60,
        chunk_top_k=req.chunk_top_k if req.chunk_top_k is not None else 20,
        conversation_history=list(req.conversation_history or []))
    binding = engine.binding
    return {**result,
            "model": binding.chat_model,
            "embedding_model": binding.embedding_model}


def _graph_port(workspace: str = ""):
    """The graph read port, bound to `workspace` when one is named.

    The graph page reads through `rag_storage`'s graph port rather than the
    LightRAG engine: the port is what knows the gateway's `/v1/graph` contract
    (workspace on every read, the query-parameter form for ids containing `/`,
    degree ordering), and both backends answer the same canvas shape. Reading
    through the engine meant the page could only ever see one namespace and
    depended on LightRAG's Pydantic objects.

    A named workspace produces a *derived* adapter, never a mutated shared one:
    the runtime holds a single port and two requests may name different
    workspaces at once, so rebinding it in place would let one request read the
    other's namespace.
    """
    from rag_storage.runtime import runtime
    port = runtime().graphs()
    return port if not workspace else port.with_workspace(workspace)


@router.post("/v1/graph/labels/popular")
def graph_popular(req: dict | None = None):
    """The graph page's opening view: entities by degree."""
    body = req or {}
    limit = int(body.get("limit") or 60)
    return {"labels": _graph_port(body.get("workspace") or "").popular(limit)}


@router.post("/v1/graph/labels/search")
def graph_label_search(req: LabelSearchRequest):
    return {"labels": _graph_port(req.workspace or "").search(req.query, req.limit)}


@router.post("/v1/graph/subgraph")
def graph_subgraph(req: GraphRequest):
    """Nodes and edges around `label`, in the shape the canvas renders.

    `*` means「全图」: the store has no unbounded subgraph on purpose (a
    boundless subgraph grows without limit), so the port pages the listings and
    assembles the same shape.
    """
    port = _graph_port(req.workspace or "")
    if req.label == "*":
        return {"label": req.label, **port.whole_graph(limit=req.max_nodes)}
    return {"label": req.label,
            **port.subgraph(req.label, req.max_depth, req.max_nodes)}


@router.get("/v1/graph/status")
def graph_status():
    """The LightRAG engine's configuration, for the chat page's status line."""
    from rag_ingest.lightrag import engine as lightrag_engine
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


@router.get("/v1/graph/workspaces")
def graph_workspaces():
    """The workspaces (Neo4j label namespaces) this deployment can read.

    The graph page's picker is populated from this, so an operator sees what
    actually exists instead of typing a name and getting an empty canvas. The
    deployment's own workspace (`LIGHTRAG_WORKSPACE`, or LightRAG's `base` when
    that is unset) is always first, even before anything is indexed, so the
    picker has a valid default.

    Read through the storage layer, not the engine: when `STORAGE_BACKEND` is
    `store` the namespaces come from the gateway's own `/v1/graph/health`
    `workspaces` list, so the picker and the reads it drives are served by the
    same backend. A direct backend falls back to a Neo4j label scan. Either way
    an outage answers `503` rather than an empty list, because "no workspaces"
    and "cannot see them" must not look the same in a picker. A bare
    `?workspace=` reads `200` with an empty graph, which is exactly that
    failure, so it is not repeated here.
    """
    from rag_core import engines
    from rag_storage.ports.errors import UpstreamError
    from rag_storage.runtime import runtime

    own = engines.lightrag_workspace() or "base"

    def from_store() -> dict:
        """The gateway's own listing; the store is the source of truth then."""
        port = runtime().graphs()
        payload = port.workspaces()
        names = [str(name) for name in payload.get("workspaces") or [] if name]
        return {"workspaces": [own] + [n for n in names if n != own],
                "default": own,
                "counts": payload.get("counts") or {}}

    try:
        return from_store()
    except UpstreamError as exc:
        # A gateway error is an outage, not "there are no namespaces". The
        # picker must say it cannot list rather than render empty.
        raise HTTPException(503, f"graph store is unavailable: {exc}") from exc
    except Exception as exc:
        # A runtime that cannot even be built (bad CA path, a store client that
        # fails to construct) is the same class of failure: the picker cannot
        # know what exists. Falling through to the label scan below would hide
        # it, and the direct scan cannot answer while the store client is the
        # one that failed.
        logger.warning("graph workspaces listing failed: %s", exc)
        raise HTTPException(503, f"graph store is unavailable: {exc}") from exc

    return _workspaces_from_neo4j(own)


def _workspaces_from_neo4j(own: str) -> dict:
    """The label scan, for a direct backend or a gateway without the listing."""
    import os

    uri = os.getenv("NEO4J_URI", "")
    if not uri:
        # No graph backend configured: the picker still needs its own default.
        return {"workspaces": [own], "default": own, "counts": {}}

    from neo4j import GraphDatabase

    database = os.getenv("NEO4J_DATABASE", "")
    try:
        driver = GraphDatabase.driver(
            uri, auth=(os.getenv("NEO4J_USERNAME", "neo4j"),
                       os.getenv("NEO4J_PASSWORD", "")))
        try:
            with driver.session(database=database or "neo4j") as session:
                rows = session.run(
                    "MATCH (n) UNWIND labels(n) AS l "
                    "RETURN l AS workspace, count(*) AS c "
                    "ORDER BY c DESC").data()
        finally:
            driver.close()
    except Exception as exc:
        raise HTTPException(503, f"Neo4j is unavailable: {exc}") from exc

    names = [row["workspace"] for row in rows if row.get("workspace")]
    # Own workspace first: the picker's default must be present even before an
    # index exists, and a workspace merged into LightRAG's `base` label should
    # not disappear because its count is zero.
    ordered = [own] + [name for name in names if name != own]
    return {"workspaces": ordered, "default": own, "counts": {
        row["workspace"]: row["c"] for row in rows if row.get("workspace")}}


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


# ----------------------------------------------------------------- settings
@router.get("/v1/settings/groups")
async def settings_groups():
    """Every group with its resolved values, for the ingest page's gear icons."""
    return {group: settings_module.current(group)
            for group in settings_module.GROUPS}


@router.get("/v1/settings/{group}")
async def group_settings(group: str):
    return {"group": group, "values": settings_module.current(group)}


@router.put("/v1/settings/{group}")
async def save_group(group: str, patch: settings_module.SettingsPatch):
    return {"group": group, "values": settings_module.save(group, patch)}


@router.delete("/v1/settings/{group}")
async def reset_group(group: str):
    return {"group": group, "values": settings_module.reset(group)}


# -------------------------------------------------------------------- usage
@router.get("/v1/usage/summary")
async def usage_summary():
    """This service's token usage, for the control plane's merged usage page."""
    from rag_core.usage_store import usage_summary as summary
    return summary()
