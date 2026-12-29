"""The cached LightRAG engines, one per storage configuration.

This is `services/ingest.EnginePool` under a name that says what it does: it
caches engines, it does not choose storages. It moved here when the index
destinations became strategies, because only the LightRAG strategy needs an
engine at all.

**It is not removed on purpose.** LightRAG keeps one in-memory copy per
`workspace:namespace` and refuses a second live copy backed by a different file
(`SharedNamespaceBackingConflictError`). This cache is what makes "one engine per
storage namespace" true: the construction lock serialises engine building, and
the cache key is the namespace, so two ingests on the same workspace find the
same instance. Deleting it would remove that guarantee, not just a cache.
"""
from __future__ import annotations

import logging
import os
import threading
from contextlib import contextmanager

from rag_core.config import settings

logger = logging.getLogger(__name__)

PROFILE_FULL = "full"
PROFILE_ARCHIVE = "archive"

# profile → (vector storage, graph storage, skip_kg)
#
# `vectors` (NetworkXStorage, skip extraction) and `graph` (NoopVectorDBStorage)
# used to live here, but `_build()` constructs every engine from PROFILE_FULL —
# one engine per workspace, so its storages are fixed at construction. Those two
# entries therefore described combinations that were never built, and `plan()`
# no longer produces them. An index write is the full index.
PROFILES: dict[str, tuple[str | None, str | None, bool]] = {
    PROFILE_FULL: (None, None, False),           # LightRAG's configured defaults
    PROFILE_ARCHIVE: (None, None, False),        # never constructed
}


@contextmanager
def _environment(profile: str, milvus_database: str, neo4j_database: str,
                 workspace: str):
    """Temporarily point LightRAG's storage constructors at these databases.

    LightRAG reads ``MILVUS_DB_NAME`` / ``NEO4J_DATABASE`` / ``*_WORKSPACE`` when
    a storage object is constructed, not when it is used, so the values must be
    in place for the constructor and restored afterwards. The constructor is
    serialised by the cache's ``_construction_lock``; this helper only owns the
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


def dir_name(key: tuple) -> str:
    """The working directory for one cache entry.

    Only the *storage namespace* decides it -- the first three elements. A
    different profile or model pair produces a different cache entry but the
    same directory, because LightRAG keeps one in-memory copy per
    `workspace:namespace` and refuses a second live copy backed by a different
    file. Two engines with identical storages may share the directory; two
    directories may never share the namespace.
    """
    milvus_database, neo4j_database, workspace = key[:3]
    parts = [milvus_database or "default", neo4j_database or "default",
             workspace or "base"]
    return os.path.join(*[part.replace("/", "_") for part in parts])


class EngineCache:
    """A small LRU of LightRAG engines, one per storage configuration.

    Each engine owns an event-loop thread and its storage connections, so the
    cache is bounded: beyond the limit the least recently used engine is shut
    down. Construction is serialised because LightRAG reads its database names
    from process environment variables.
    """

    def __init__(self, limit: int | None = None):
        self.limit = max(1, int(limit or settings.lightrag_engine_pool_size))
        self._engines: dict[tuple, object] = {}
        self._lock = threading.Lock()
        self._construction_lock = threading.Lock()

    def key(self, *, milvus_database: str = "", neo4j_database: str = "",
            workspace: str = "",
            model_pair: tuple[str, str] = ("", "")) -> tuple:
        """The cache key: the storage namespace plus the model pair.

        The profile is deliberately not part of it. It decides which storages
        the engine writes (vectors only, or vectors plus graph), not which
        documents/chunks KV it owns, and LightRAG allows one live backing file
        per `workspace:namespace`. Keying by profile would build a second engine
        whose constructor LightRAG then refuses.

        The model *is* part of it: an engine's binding is fixed at construction,
        so a cached engine would keep embedding with whichever model was
        configured when it was built. Two engines on one namespace is fine --
        they share the directory and LightRAG's in-memory copy, which is exactly
        what it supports -- while a stale model is not.
        """
        return (milvus_database or "", neo4j_database or "", workspace or "",
                tuple(model_pair))

    def acquire(self, *, profile: str, milvus_database: str = "",
                neo4j_database: str = "", workspace: str = "",
                model_pair: tuple[str, str] = ("", "")):
        key = self.key(milvus_database=milvus_database,
                       neo4j_database=neo4j_database, workspace=workspace,
                       model_pair=model_pair)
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
        from rag_ingest.lightrag import bridge as lightrag_bridge, engine as lightrag_engine
        milvus_database, neo4j_database, workspace, model_pair = key
        # The engine is built once per cache entry and its storages are fixed at
        # construction; the profile that asked first decides the shape. A later
        # request with a different profile reuses it, which is correct: the KV is
        # shared and the vector/graph stores are chosen by the queue's targets.
        profile = PROFILE_FULL
        vector, graph, _ = PROFILES[profile]
        working_dir = lightrag_engine.lightrag_working_dir() / dir_name(key)
        chat_model, embedding_model = model_pair
        engine = lightrag_engine.LightRAGEngine(
            working_dir=working_dir,
            binding=lightrag_bridge.build_binding(chat_model or None,
                                                  embedding_model or None),
            workspace=workspace,
            vector_storage=vector or settings.lightrag_vector_storage,
            graph_storage=graph or settings.lightrag_graph_storage)
        with _environment(profile, milvus_database, neo4j_database, workspace):
            engine.start()
        logger.info("Engine cached key=%s dir=%s", key, working_dir)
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
            return [{"milvus_database": key[0], "neo4j_database": key[1],
                     "workspace": key[2], "model_pair": list(key[3]),
                     "started": bool(getattr(engine, "_started", False)),
                     "working_dir": str(getattr(engine, "working_dir", ""))}
                    for key, engine in self._engines.items()]


_cache: EngineCache | None = None
_cache_lock = threading.Lock()


def engine_cache() -> EngineCache:
    global _cache
    with _cache_lock:
        if _cache is None:
            _cache = EngineCache()
        return _cache


def shutdown_cache() -> None:
    global _cache
    with _cache_lock:
        cache, _cache = _cache, None
    if cache is not None:
        cache.close()
