"""Index a staged chunk set into one or more stores.

This is the second half of the two-page flow: the split page writes a local
chunk set, and this page chooses where that chunk set goes. The three targets
are independent switches, which map onto LightRAG storage profiles:

===========  ==========  =========  =========================================
MinIO        Milvus      Neo4j      profile
===========  ==========  =========  =========================================
on           on          on         ``full``      vectors + graph
on           on          off        ``vectors``   vectors only (skip_kg)
on           off         on         ``graph``     graph only (no vectors)
on           off         off        ``archive``   original + slices only
off          on          on         ``full``      no MinIO copy
off          on          off        ``vectors``   no MinIO copy
off          off         on         ``graph``     no MinIO copy
off          off         off        rejected      nothing to write
===========  ==========  =========  =========================================

MinIO is optional because the staged copy is enough for indexing; it is the
durable archive, not an input. ``archive`` writes no index at all.

LightRAG reads the Milvus database and Neo4j database from process environment
variables when it constructs its storages, so engine construction is serialised
under one lock and the variables are restored afterwards.
"""
from __future__ import annotations

import logging
import os
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone

from rag_core.config import settings
from rag_core.object_keys import chunkset_key, document_key
from rag_storage.object_store import put_bytes
from rag_core.usage_store import connection, record_job_step, update_job_item
from rag_core.shared import staging
from rag_core.shared.settings import RunSettings, resolve
from rag_ingest.strategies.base import IndexRequest
from rag_ingest.strategies.engine_cache import (
    PROFILE_ARCHIVE, PROFILE_FULL, PROFILES)

logger = logging.getLogger(__name__)

RETRIEVABLE = {PROFILE_FULL: True, PROFILE_ARCHIVE: False}


class IngestTargetError(ValueError):
    """The requested combination of targets cannot be honoured."""


def _milvus_database(name: str) -> str:
    """Sanitise a Milvus database name the way the workbench does elsewhere.

    `MILVUS_DATABASE` may be configured with e.g. `apptest-database`, which
    Milvus rejects ("can only contain numbers, letters and underscores").
    `core.settings_store.milvus_database_name()` sanitises it for every caller;
    ingest must use the same spelling or LightRAG constructs its storage against
    a database Milvus refuses.
    """
    value = (name or "").strip()
    return "".join(ch if ch.isalnum() or ch == "_" else "_" for ch in value)


@dataclass(frozen=True)
class Targets:
    """Which stores a request may write, and the names it wants there."""

    minio: bool = False
    milvus: bool = True
    neo4j: bool = True
    bucket: str = ""
    milvus_database: str = ""
    milvus_workspace: str = ""
    neo4j_database: str = ""
    neo4j_workspace: str = ""

    def __post_init__(self) -> None:
        # Normalise once, at the boundary: the engine pool key and the value
        # written into `MILVUS_DB_NAME` must agree, or the same target yields
        # two engines (and one of them points at an illegal database).
        object.__setattr__(self, "milvus_database",
                           _milvus_database(self.milvus_database))

    # Resolved names: what the engine pool and `_mark_ready` actually use.
    # `describe()` and the query engine must agree with these, or ingest writes
    # to one Milvus database / workspace and retrieval reads another.
    @property
    def resolved_milvus_database(self) -> str:
        return self.milvus_database or _milvus_database(settings.milvus_database)

    @property
    def resolved_neo4j_database(self) -> str:
        return self.neo4j_database or os.getenv("NEO4J_DATABASE", "")

    @property
    def resolved_workspace(self) -> str:
        return (self.milvus_workspace or self.neo4j_workspace
                or settings.lightrag_workspace)

    def describe(self) -> dict:
        return {"minio": self.minio, "milvus": self.milvus, "neo4j": self.neo4j,
                "bucket": self.bucket or settings.lightrag_minio_bucket
                          or f"{settings.minio_bucket}-lightrag",
                "milvus_database": self.resolved_milvus_database,
                "milvus_workspace": self.milvus_workspace or settings.lightrag_workspace,
                "neo4j_database": self.resolved_neo4j_database,
                "neo4j_workspace": self.neo4j_workspace or settings.lightrag_workspace}


@dataclass(frozen=True)
class IngestPlan:
    """What one document's ingest will actually do."""

    profile: str
    targets: Targets
    skip_kg: bool
    retrievable: bool
    warnings: list[str] = field(default_factory=list)


def plan(*, minio: bool, milvus: bool, neo4j: bool) -> IngestPlan:
    """Resolve the three switches into a storage profile.

    Any selection that writes an index resolves to `full`: the engine cache
    builds one engine per workspace from `PROFILE_FULL`, so a `vectors` or
    `graph` profile could only ever describe a storage combination that is never
    constructed. Rather than accept a switch that silently does nothing, a
    Milvus-or-Neo4j write is reported as what it is — LightRAG's full index —
    and a warning says which extra stores that touches.

    `archive` (MinIO only) is the one genuinely different outcome: it writes the
    original and the chunk set and no index at all.
    """
    if not (minio or milvus or neo4j):
        raise IngestTargetError("至少选择一个写入目标")
    if milvus or neo4j:
        profile = PROFILE_FULL
        warnings = []
        if not neo4j:
            # LightRAG extraction is not switched off per run, so a Milvus-only
            # request still writes the graph. Say so instead of implying it was
            # skipped.
            warnings = ["LightRAG 一次写入同时产生向量与图谱；未勾选 Neo4j 也会写图谱"]
        elif not milvus:
            warnings = ["LightRAG 一次写入同时产生向量与图谱；未勾选 Milvus 也会写向量"]
    else:
        profile = PROFILE_ARCHIVE
        warnings = ["仅归档：原件与切片写入 MinIO，不生成索引"]
    return IngestPlan(profile=profile, targets=Targets(minio=minio, milvus=milvus,
                                                       neo4j=neo4j),
                      skip_kg=PROFILES[profile][2],
                      retrievable=RETRIEVABLE[profile],
                      warnings=warnings)


def strategy_for(profile: str) -> str:
    """Which strategy owns a profile.

    `archive` writes no index, so it has no strategy to run: the dispatcher
    archives and stops. Everything else is LightRAG's — it is the only engine
    this build indexes with, since the workbench's own Milvus collection was
    retired (it duplicated a write that LightRAG already does, and the two
    disagreed about which storage switches they honoured).
    """
    return "none" if profile == PROFILE_ARCHIVE else "lightrag-graph"


def _index_request(doc_id: str, filename: str, chunks, text: str, manifest: dict,
                   targets: Targets, snapshot: RunSettings) -> IndexRequest:
    return IndexRequest(
        doc_id=doc_id, filename=filename,
        chunks=[chunk.content for chunk in chunks], text=text,
        manifest=manifest, targets=targets, run=snapshot,
        provenance=[{"page": getattr(chunk, "page", None),
                     "section": getattr(chunk, "section", None)}
                    for chunk in chunks])


def ingest_document(*, job_id: str, doc_id: str, targets: Targets,
                    plan: IngestPlan, strategy: str | None = None,
                    snapshot: RunSettings | None = None,
                    progress=None) -> dict:
    """Write one staged document to the selected stores.

    Raises after recording the failure on the job item, so a batch can carry on
    with the next document.
    """
    from rag_ingest import strategies

    # One snapshot for the whole document; `None` means "take one now", which is
    # what an older caller passes.
    snapshot = resolve(snapshot)
    # Idempotent: the app registers at startup, but a direct caller (a test, a
    # script, a worker process) would otherwise see an empty registry.
    strategies.register_builtin()
    chosen = strategy or strategy_for(plan.profile)
    # Looked up *before* the first write: a typo must not archive half a document
    # and then discover the strategy does not exist.
    registered = (None if chosen == "none" else strategies.get(chosen))

    def step(key: str, status: str, message: str = "") -> None:
        record_job_step(job_id, key, status, message, doc_id)
        if progress:
            progress(key, status, message)

    try:
        chunks = staging.load_chunks(doc_id)
        text = staging.load_text(doc_id)
        manifest = staging.load_manifest(doc_id)
    except staging.StagingError as exc:
        step("staging", "failed", str(exc)[:300])
        update_job_item(job_id, doc_id, status="failed", error=str(exc)[:2000])
        raise

    update_job_item(job_id, doc_id, status="running",
                    total=len(chunks), message="正在写入所选存储")
    step("staging", "completed", f"已读取 {len(chunks)} 片切分结果")

    try:
        return _write_targets(job_id, doc_id, chunks, text, manifest, targets,
                              plan, step, registered, snapshot)
    except Exception as exc:
        # Every failing step records its own message, but the *item* is what the
        # job summary counts as failed; leaving it `running` made a failed
        # archive end as a `completed` job with a spinning item.
        update_job_item(job_id, doc_id, status="failed", error=str(exc)[:2000])
        logger.exception("Ingest failed doc_id=%s profile=%s", doc_id, plan.profile)
        raise


def _archive_step(doc_id: str, chunks, manifest: dict, targets: Targets,
                  step) -> None:
    """The MinIO half, shared by every profile that writes it."""
    if targets.minio:
        _archive(doc_id, chunks, manifest, targets, step)
    else:
        step("minio", "skipped", "未选择 MinIO，切分结果仅保留在本地暂存区")


def _write_targets(job_id: str, doc_id: str, chunks, text: str, manifest: dict,
                   targets: Targets, plan: IngestPlan, step,
                   strategy=None, snapshot: RunSettings | None = None) -> dict:
    """Run the chosen strategy; `ingest_document` owns the failure."""
    snapshot = resolve(snapshot)

    if plan.profile == PROFILE_ARCHIVE:
        # `Targets.minio` is true for this profile by construction (`plan()`
        # rejects an empty selection), so the archive is the whole job.
        _archive_step(doc_id, chunks, manifest, targets, step)
        _mark_ready(doc_id, plan, targets, chunks, manifest, indexed=False)
        update_job_item(job_id, doc_id, status="completed", done=len(chunks),
                        message="已归档（未建立索引）")
        return {"doc_id": doc_id, "status": "ready", "indexed": False,
                "chunks": len(chunks), "profile": plan.profile}

    _archive_step(doc_id, chunks, manifest, targets, step)
    if strategy is None:
        # `ingest_document` resolves the strategy before it gets here, so this is
        # a programming error, not a user one. Returning None would report a
        # half-done ingest (archived, not indexed) as success.
        raise RuntimeError(
            f"profile {plan.profile!r} needs a strategy but none was given")
    return _run_strategy(job_id, doc_id, chunks, text, manifest, targets,
                         plan, step, strategy, snapshot)


def _run_strategy(job_id: str, doc_id: str, chunks, text: str, manifest: dict,
                  targets: Targets, plan: IngestPlan, step, strategy,
                  snapshot: RunSettings) -> dict:
    """Hand one document to a strategy and record what it reports.

    The strategy writes the index and knows nothing about jobs or the documents
    table; the steps that describe the write live here, next to the accounting.
    """
    request = _index_request(doc_id, manifest.get("filename") or doc_id, chunks,
                             text, manifest, targets, snapshot)
    request = replace(request, profile=plan.profile, skip_kg=plan.skip_kg)
    try:
        result = strategy.index(
            request, progress=lambda key, message: step(key, "processing", message))
    except Exception as exc:
        step(strategy_step_key(strategy), "failed", str(exc)[:300])
        raise

    # The progress callback only ever says `processing`; without this the step
    # spins forever in a job the summary already calls completed. The labels
    # belong to the LightRAG strategy, which already reported `persist`.
    if getattr(strategy, "engine", "") == "lightrag":
        step("lightrag", "completed",
             "已写入 LightRAG 向量" if plan.skip_kg else "已写入 LightRAG 图谱与向量")
        if plan.targets.milvus:
            step("milvus", "completed", f"已写入 {result.chunks} 个向量片段")
        if plan.targets.neo4j:
            step("neo4j", "completed", "实体与关系已写入图谱")

    _mark_ready(doc_id, plan, targets, chunks, manifest, indexed=result.indexed,
                collection=result.collection,
                engine=getattr(strategy, "engine", "") or None)
    update_job_item(job_id, doc_id, status="completed", done=len(chunks),
                    message=f"已写入 {result.chunks} 个片段")
    return {"doc_id": doc_id, "status": "ready", "indexed": result.indexed,
            "chunks": result.chunks, "profile": plan.profile,
            "collection": result.collection,
            "engine": getattr(strategy, "engine", "")}


def strategy_step_key(strategy) -> str:
    """The step row a strategy's progress belongs to."""
    return "lightrag" if getattr(strategy, "engine", "") == "lightrag" else "persist"


def delete_document(doc_id: str, *, profile: str = "", milvus_database: str = "",
                    neo4j_database: str = "", workspace: str = "") -> None:
    """Remove the index (when there is one), the archived objects and staging.

    Nothing here is fatal: an index that cannot be reached must not leave the
    document listed, and an object store that is down must not either. Each step
    logs and carries on, so a delete always retires the document row.
    """
    from rag_ingest.lightrag import engine as lightrag_engine

    if profile and profile != PROFILE_ARCHIVE:
        try:
            engine = get_pool().acquire(
                profile=profile, milvus_database=milvus_database,
                neo4j_database=neo4j_database, workspace=workspace)
            engine.delete_document(doc_id)
        except Exception:
            logger.warning("Index deletion failed doc_id=%s profile=%s",
                           doc_id, profile, exc_info=True)
    _remove_archived_objects(doc_id)
    staging.remove_document(doc_id)


def _remove_archived_objects(doc_id: str) -> None:
    """Drop this document's originals and chunk sets from MinIO.

    Both live under a per-document prefix, so removing the prefix leaves nothing
    of the document behind — which is what a user deleting it expects. Deleting
    only the index (the old behaviour) left the uploaded file and its four
    artifacts in the bucket forever, invisible from every page.
    """
    from rag_storage.runtime import runtime
    from rag_core import engines

    bucket = engines.lightrag_bucket()
    try:
        objects = runtime().objects()
    except Exception:
        logger.warning("Object store unavailable; skipping object removal doc_id=%s",
                       doc_id, exc_info=True)
        return
    for prefix in (f"documents/{doc_id}/", f"chunksets/{doc_id}/"):
        try:
            removed = objects.remove_prefix(bucket, prefix)
            if removed:
                logger.info("Removed %d object(s) doc_id=%s prefix=%s",
                            removed, doc_id, prefix)
        except Exception:
            logger.warning("Object removal failed doc_id=%s prefix=%s",
                           doc_id, prefix, exc_info=True)


# ------------------------------------------------------------------ helpers
def _archive(doc_id: str, chunks, manifest: dict, targets: Targets, step) -> None:
    """Push the original and the chunk set to MinIO."""
    bucket = targets.bucket or (settings.lightrag_minio_bucket
                                or f"{settings.minio_bucket}-lightrag")
    step("minio", "processing", f"正在写入 MinIO（bucket {bucket}）")
    try:
        original = staging.source_path(doc_id)
        if original is not None:
            put_bytes(original.read_bytes(),
                      document_key(doc_id, manifest.get("filename") or original.name),
                      "application/octet-stream", bucket)
        for name in ("chunks.jsonl", "chunks.md", "text.txt", "manifest.json"):
            try:
                payload = staging.read_artifact(doc_id, name)
            except staging.StagingError:
                continue
            put_bytes(payload, chunkset_key(doc_id, name),
                      "application/octet-stream", bucket)
    except Exception as exc:
        step("minio", "failed", str(exc)[:300])
        raise
    step("minio", "completed", f"已写入 MinIO（bucket {bucket}）")


def _mark_ready(doc_id: str, plan: IngestPlan, targets: Targets, chunks,
                manifest: dict | None = None, *, indexed: bool,
                collection: str = "", engine: str | None = None) -> None:
    """Write this service's own outcome row for the document.

    An **upsert**, not an update: this process used to write no `documents` row
    at all (the split process created it in its own ledger), so the plain
    `UPDATE` matched nothing and the status never became `ready`. That left
    `/v1/documents` offering the document again after its job finished (a
    re-submit would index it twice) and left the embedding-model consistency
    check reading an empty table. This service now owns the row it needs.

    `engine` is not decoration: reindex, delete and the duplicate check all read
    it to decide which stores to reach for. `embedding_model` is what
    `chat.retrieve` compares the selected model against, so a row without it
    silently disables that guard.
    """
    manifest = manifest or {}
    try:
        sha256 = _source_digest(doc_id)
    except Exception:  # a missing original must not fail a finished write
        sha256 = ""
    with connection() as db:
        db.execute(
            "INSERT INTO documents(id,name,object_key,sha256,status,chunks,"
            "created_at,embedding_model,ingest_profile,milvus_database,"
            "neo4j_database,collection_name,engine,error) "
            "VALUES(?,?,'',?,?,?,?,?,?,?,?,?,?,NULL) "
            "ON CONFLICT(id) DO UPDATE SET name=excluded.name,"
            "sha256=excluded.sha256,status=excluded.status,chunks=excluded.chunks,"
            "embedding_model=excluded.embedding_model,"
            "ingest_profile=excluded.ingest_profile,"
            "milvus_database=excluded.milvus_database,"
            "neo4j_database=excluded.neo4j_database,"
            "collection_name=excluded.collection_name,engine=excluded.engine,"
            "error=NULL",
            (doc_id, manifest.get("filename") or doc_id, sha256,
             "ready" if indexed else "chunked", len(chunks),
             datetime.now(timezone.utc).isoformat(),
             manifest.get("embedding_model") or settings.embedding_model,
             plan.profile, targets.resolved_milvus_database,
             targets.resolved_neo4j_database, collection, engine or ""))


def _source_digest(doc_id: str) -> str:
    """The staged original's sha256, or '' when there is no readable original.

    The column allows an empty string, and a document that was staged without an
    original (a hand-made chunk set) still gets its row.
    """
    import hashlib

    original = staging.source_path(doc_id)
    if original is None or not original.is_file():
        return ""
    return hashlib.sha256(original.read_bytes()).hexdigest()


# --------------------------------------------------------------- engine cache
# The engines live in the strategy layer now. These aliases keep the public names
# `ingest` had (`get_pool` / `shutdown_pool` / `EnginePool`) working for callers
# and tests that reach them from here; new code imports the strategy module.
from rag_ingest.strategies.engine_cache import (  # noqa: E402
    EngineCache, dir_name as _dir_name, engine_cache, shutdown_cache)

EnginePool = EngineCache


def get_pool() -> EngineCache:
    return engine_cache()


def shutdown_pool() -> None:
    shutdown_cache()


# ---------------------------------------------------------------- retrieval
def default_profile() -> str:
    """The profile the default engine configuration maps to.

    Retrieval does not know which profile wrote a document, so it opens the one
    ingest creates for the fully-defaulted targets (`full`: vectors + graph).
    Keep this in step with `plan()` and with the workspace / database resolved
    by `Targets.describe()`.
    """
    return PROFILE_FULL


def query_engine(workspace: str | None = None):
    """The engine a read-only query should use.

    It must be the *same* engine `ingest` writes through: its working directory
    holds the LightRAG document/entity KV shards, and its storages point at the
    resolved Milvus database and workspace. Building a second, defaulted
    `LightRAGEngine` (as the old `get_engine()` did) reads a different directory
    and an empty index, so a successful ingest was still unqueryable.

    `workspace` selects a *different* namespace than the one ingest writes by
    default -- the graph page's picker. It takes the same pool path on purpose:
    the pool keys engines by `(milvus_database, neo4j_database, workspace, model
    pair)` and gives each its own working directory (`dir_name`), so an engine
    for another workspace is a sibling in the cache, never a competing instance
    on the same backing file. `None` keeps the deployment's own workspace, so
    every existing caller is unchanged.
    """
    from rag_ingest import settings as ingest_settings

    targets = Targets()
    # The same model pair the strategy passes to `acquire`, or a query would
    # build a second engine and read the same directory through a different
    # instance -- the exact split this pool exists to prevent. The pair is this
    # service's own setting (D9/D11), not the control plane's.
    return get_pool().acquire(
        profile=default_profile(),
        milvus_database=targets.resolved_milvus_database,
        neo4j_database=targets.resolved_neo4j_database,
        workspace=targets.resolved_workspace if workspace is None else workspace,
        model_pair=ingest_settings.ingest_model())
