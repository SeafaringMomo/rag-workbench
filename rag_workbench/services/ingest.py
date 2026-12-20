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
from dataclasses import dataclass, field

from rag_workbench.config import settings
from rag_workbench.core import runtime_settings
from rag_workbench.core.object_keys import chunkset_key, document_key
from rag_workbench.core.object_store import put_bytes
from rag_workbench.core.usage_store import connection, record_job_step, update_job_item
from rag_workbench.services import staging

logger = logging.getLogger(__name__)

PROFILE_FULL = "full"
PROFILE_VECTORS = "vectors"
PROFILE_GRAPH = "graph"
PROFILE_ARCHIVE = "archive"

# profile → (vector storage, graph storage, skip_kg)
PROFILES: dict[str, tuple[str | None, str | None, bool]] = {
    PROFILE_FULL: (None, None, False),           # LightRAG's configured defaults
    PROFILE_VECTORS: (None, "NetworkXStorage", True),
    PROFILE_GRAPH: ("NoopVectorDBStorage", None, False),
    PROFILE_ARCHIVE: (None, None, False),        # never constructed
}

RETRIEVABLE = {PROFILE_FULL: True, PROFILE_VECTORS: True,
               PROFILE_GRAPH: False, PROFILE_ARCHIVE: False}


class IngestTargetError(ValueError):
    """The requested combination of targets cannot be honoured."""


def _milvus_database(name: str) -> str:
    """Sanitise a Milvus database name the way the native path does.

    `MILVUS_DATABASE` may be configured with e.g. `apptest-database`, which
    Milvus rejects ("can only contain numbers, letters and underscores").
    `core.settings_store.milvus_database_name()` sanitises it for the native
    engine; ingest must use the same spelling or LightRAG construct its storage
    against a database Milvus refuses.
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
    """Resolve the three switches into a storage profile."""
    if not (minio or milvus or neo4j):
        raise IngestTargetError("至少选择一个写入目标")
    if neo4j and not milvus:
        profile = PROFILE_GRAPH
        warnings = ["未写入 Milvus 时只能浏览图谱，向量检索需要另行重建"]
    elif milvus and neo4j:
        profile = PROFILE_FULL
        warnings = []
    elif milvus:
        profile = PROFILE_VECTORS
        warnings = []
    else:
        profile = PROFILE_ARCHIVE
        warnings = ["仅归档：原件与切片写入 MinIO，不生成索引"]
    return IngestPlan(profile=profile, targets=Targets(minio=minio, milvus=milvus,
                                                       neo4j=neo4j),
                      skip_kg=PROFILES[profile][2],
                      retrievable=RETRIEVABLE[profile],
                      warnings=warnings)


def ingest_document(*, job_id: str, doc_id: str, targets: Targets,
                    plan: IngestPlan, progress=None) -> dict:
    """Write one staged document to the selected stores.

    Raises after recording the failure on the job item, so a batch can carry on
    with the next document.
    """
    from rag_workbench.services import lightrag_engine, lightrag_ingest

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
        return _write_targets(job_id, doc_id, chunks, text, manifest, targets, plan, step)
    except Exception as exc:
        # Every failing step records its own message, but the *item* is what the
        # job summary counts as failed; leaving it `running` made a failed
        # archive end as a `completed` job with a spinning item.
        update_job_item(job_id, doc_id, status="failed", error=str(exc)[:2000])
        logger.exception("Ingest failed doc_id=%s profile=%s", doc_id, plan.profile)
        raise


def _write_targets(job_id: str, doc_id: str, chunks, text: str, manifest: dict,
                   targets: Targets, plan: IngestPlan, step) -> dict:
    """The profile-dependent write itself; `ingest_document` owns the failure."""
    from rag_workbench.services import lightrag_ingest

    if plan.profile == PROFILE_ARCHIVE:
        _archive(doc_id, chunks, manifest, targets, step)
        _mark_ready(doc_id, plan, targets, chunks, indexed=False)
        update_job_item(job_id, doc_id, status="completed", done=len(chunks),
                        message="已归档（未建立索引）")
        return {"doc_id": doc_id, "status": "ready", "indexed": False,
                "chunks": len(chunks), "profile": plan.profile}

    if targets.minio:
        _archive(doc_id, chunks, manifest, targets, step)
    else:
        step("minio", "skipped", "未选择 MinIO，切分结果仅保留在本地暂存区")

    step("milvus", "processing" if plan.targets.milvus else "skipped",
         "正在写入 LightRAG 向量" if plan.targets.milvus else "未写入 Milvus")
    if plan.targets.neo4j:
        step("neo4j", "processing", "正在抽取实体与关系")
    else:
        step("neo4j", "skipped", "未写入 Neo4j")

    engine = get_pool().acquire(
        profile=plan.profile,
        milvus_database=targets.resolved_milvus_database,
        neo4j_database=targets.resolved_neo4j_database,
        workspace=targets.resolved_workspace)
    try:
        lightrag_ingest.require_lightrag()
        result = lightrag_ingest.index_document_lightrag(
            doc_id, manifest.get("filename") or doc_id,
            {"markdown": text, "pages": []},
            chunk_token_size=int(manifest.get("chunk_size")
                                 or runtime_settings.chunk_token_size()),
            chunk_overlap_token_size=int(manifest.get("chunk_overlap") or 0),
            skip_kg=plan.skip_kg,
            engine=engine,
            prechunked=[chunk.content for chunk in chunks]
                       if manifest.get("chunker") == "llm_semantic" else None,
            progress=lambda key, message: step(key, "processing", message))
    except Exception as exc:
        # Mark the step that was in flight; the item and the job summary are
        # `ingest_document`'s job, so the accounting stays in one place.
        step("lightrag", "failed", str(exc)[:300])
        raise

    # The progress callback only ever says `processing`; without this the
    # LightRAG step spins forever in a job the summary already calls completed.
    step("lightrag", "completed",
         "LightRAG 向量已写入" if plan.skip_kg else "LightRAG 图谱与向量已写入")

    if plan.targets.milvus:
        step("milvus", "completed", f"已写入 {result.get('chunks', 0)} 个向量片段")
    if plan.targets.neo4j:
        step("neo4j", "completed", "实体与关系已写入图谱")

    _mark_ready(doc_id, plan, targets, chunks, indexed=True,
                collection=result.get("collection", ""))
    update_job_item(job_id, doc_id, status="completed", done=len(chunks),
                    message=f"已写入 {result.get('chunks', 0)} 个片段")
    return {"doc_id": doc_id, "status": "ready", "indexed": True,
            "chunks": int(result.get("chunks") or 0), "profile": plan.profile,
            "collection": result.get("collection", "")}


def delete_document(doc_id: str, *, profile: str = "", milvus_database: str = "",
                    neo4j_database: str = "", workspace: str = "") -> None:
    """Remove the index (when there is one) and the staged copy."""
    from rag_workbench.services import lightrag_engine

    if profile and profile != PROFILE_ARCHIVE:
        try:
            engine = get_pool().acquire(
                profile=profile, milvus_database=milvus_database,
                neo4j_database=neo4j_database, workspace=workspace)
            engine.delete_document(doc_id)
        except Exception:
            logger.warning("Index deletion failed doc_id=%s profile=%s",
                           doc_id, profile, exc_info=True)
    staging.remove_document(doc_id)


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
                *, indexed: bool, collection: str = "") -> None:
    with connection() as db:
        db.execute(
            "UPDATE documents SET status=?,chunks=?,ingest_profile=?,"
            "milvus_database=?,neo4j_database=?,collection_name=?,error=NULL "
            "WHERE id=?",
            ("ready" if indexed else "chunked", len(chunks), plan.profile,
             targets.resolved_milvus_database,
             targets.resolved_neo4j_database,
             collection, doc_id))


# --------------------------------------------------------------- engine pool
@contextmanager
def _environment(profile: str, milvus_database: str, neo4j_database: str,
                 workspace: str):
    """Temporarily point LightRAG's storage constructors at these databases.

    LightRAG reads ``MILVUS_DB_NAME`` / ``NEO4J_DATABASE`` / ``*_WORKSPACE`` when
    a storage object is constructed, not when it is used, so the values must be
    in place for the constructor and restored afterwards. The constructor is
    serialised by the pool's ``_construction_lock``; this helper only owns the
    save/restore.
    """
    keys = {"MILVUS_DB_NAME": milvus_database,
            "NEO4J_DATABASE": neo4j_database}
    if workspace:
        keys["MILVUS_WORKSPACE"] = workspace
        keys["NEO4J_WORKSPACE"] = workspace
    previous = {key: os.environ.get(key) for key in keys}
    try:
        for key, value in keys.items():
            if value:
                os.environ[key] = value
            else:
                os.environ.pop(key, None)
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class EnginePool:
    """A small LRU of LightRAG engines, one per storage configuration.

    Each engine owns an event-loop thread and its storage connections, so the
    pool is bounded: beyond the limit the least recently used engine is shut
    down. Construction is serialised because LightRAG reads its database names
    from process environment variables.
    """

    def __init__(self, limit: int | None = None):
        self.limit = max(1, int(limit or settings.lightrag_engine_pool_size))
        self._engines: dict[tuple, object] = {}
        self._lock = threading.Lock()
        self._construction_lock = threading.Lock()

    def key(self, *, profile: str, milvus_database: str = "",
            neo4j_database: str = "", workspace: str = "") -> tuple:
        return (profile or PROFILE_FULL, milvus_database or "",
                neo4j_database or "", workspace or "")

    def acquire(self, *, profile: str, milvus_database: str = "",
                neo4j_database: str = "", workspace: str = ""):
        from rag_workbench.services import lightrag_engine
        key = self.key(profile=profile, milvus_database=milvus_database,
                       neo4j_database=neo4j_database, workspace=workspace)
        with self._lock:
            engine = self._engines.pop(key, None)
            if engine is not None:
                # Re-insert to mark it as most recently used.
                self._engines[key] = engine
                return engine
        with self._construction_lock:
            with self._lock:
                existing = self._engines.get(key)
            if existing is not None:
                return existing
            engine = self._build(key)
            with self._lock:
                self._engines[key] = engine
                self._evict_locked(protect=key)
            return engine

    def _build(self, key: tuple):
        from rag_workbench.services import lightrag_engine
        profile, milvus_database, neo4j_database, workspace = key
        vector, graph, _ = PROFILES.get(profile, PROFILES[PROFILE_FULL])
        working_dir = lightrag_engine.lightrag_working_dir() / _dir_name(key)
        engine = lightrag_engine.LightRAGEngine(
            working_dir=working_dir,
            workspace=workspace,
            vector_storage=vector or settings.lightrag_vector_storage,
            graph_storage=graph or settings.lightrag_graph_storage)
        with _environment(profile, milvus_database, neo4j_database, workspace):
            engine.start()
        logger.info("Engine pooled key=%s dir=%s", key, working_dir)
        return engine

    def _evict_locked(self, protect: tuple) -> None:
        while len(self._engines) > self.limit:
            for key in list(self._engines):
                if key == protect:
                    continue
                engine = self._engines.pop(key)
                try:
                    engine.stop()
                except Exception:
                    logger.warning("Engine shutdown failed key=%s", key, exc_info=True)
                break
            else:  # pragma: no cover - only the protected key remains
                break

    def close(self) -> None:
        with self._lock:
            engines, self._engines = list(self._engines.values()), {}
        for engine in engines:
            try:
                engine.stop()
            except Exception:
                logger.warning("Engine shutdown failed", exc_info=True)

    def describe(self) -> list[dict]:
        with self._lock:
            return [{"profile": key[0], "milvus_database": key[1],
                     "neo4j_database": key[2], "workspace": key[3],
                     "started": bool(getattr(engine, "_started", False)),
                     "working_dir": str(getattr(engine, "working_dir", ""))}
                    for key, engine in self._engines.items()]


def _dir_name(key: tuple) -> str:
    """The working directory for one engine configuration.

    Keyed by the *storage namespace*, not by the profile. LightRAG keeps one
    in-memory copy per `workspace:namespace` and refuses a second live copy
    backed by a different file, so two profiles on the same workspace must share
    a directory. `vectors` and `full` differ in whether the graph is written,
    not in which documents/chunks KV they own -- those are the same rows.
    """
    _, milvus_database, neo4j_database, workspace = key
    parts = [milvus_database or "default", neo4j_database or "default",
             workspace or "base"]
    return os.path.join(*[part.replace("/", "_") for part in parts])


_pool: EnginePool | None = None
_pool_lock = threading.Lock()


def get_pool() -> EnginePool:
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = EnginePool()
        return _pool


def shutdown_pool() -> None:
    global _pool
    with _pool_lock:
        pool, _pool = _pool, None
    if pool is not None:
        pool.close()


# ---------------------------------------------------------------- retrieval
def default_profile() -> str:
    """The profile the default engine configuration maps to.

    Retrieval does not know which profile wrote a document, so it opens the one
    ingest creates for the fully-defaulted targets (`full`: vectors + graph).
    Keep this in step with `plan()` and with the workspace / database resolved
    by `Targets.describe()`.
    """
    return PROFILE_FULL


def query_engine():
    """The engine a read-only query should use.

    It must be the *same* engine `ingest` writes through: its working directory
    holds the LightRAG document/entity KV shards, and its storages point at the
    resolved Milvus database and workspace. Building a second, defaulted
    `LightRAGEngine` (as the old `get_engine()` did) reads a different directory
    and an empty index, so a successful ingest was still unqueryable.
    """
    targets = Targets()
    return get_pool().acquire(
        profile=default_profile(),
        milvus_database=targets.resolved_milvus_database,
        neo4j_database=targets.resolved_neo4j_database,
        workspace=targets.resolved_workspace)
