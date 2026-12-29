"""RAG engine backed by LightRAG, sharing the workbench's models and storage.

LightRAG is the only engine this build indexes with: its graph-augmented
retrieval also extracts entities and relations while indexing. The workbench's
own chunk store (a second Milvus collection fed by a character chunker) was
retired — it duplicated a write LightRAG already makes, and the two disagreed
about which storage switches they honoured.

The engine draws on the same OpenAI-compatible provider and the same ledger as
everything else, so usage and model selection stay in one place. It keeps its
own storage: LightRAG suffixes its Milvus collections by embedding model, so it
never reads or writes a collection of its own choosing.
"""
from __future__ import annotations

import asyncio
import logging
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Coroutine

from rag_core.config import settings
from rag_core.paths import DATA_DIR
from rag_core import lightrag_runtime
from rag_ingest.lightrag.bridge import LightRAGModelBinding, build_binding

logger = logging.getLogger(__name__)

ENGINE_LIGHTRAG = "lightrag"


class LightRAGUnavailable(RuntimeError):
    """LightRAG is not installed or could not start."""


def lightrag_working_dir() -> Path:
    return DATA_DIR / "lightrag"


class LightRAGEngine:
    """Owns one LightRAG instance and the event loop it runs on.

    LightRAG's API is asynchronous while the workbench's service layer is
    synchronous (FastAPI runs those handlers in a worker thread). Rather than
    making every caller async, the engine keeps a dedicated loop thread and
    submits coroutines to it, returning their results synchronously.
    """

    def __init__(self, working_dir: Path | None = None,
                 binding: LightRAGModelBinding | None = None,
                 *, workspace: str | None = None,
                 vector_storage: str | None = None,
                 vector_storage_kwargs: dict[str, Any] | None = None,
                 graph_storage: str | None = None,
                 graph_storage_kwargs: dict[str, Any] | None = None):
        from rag_core import engines
        self.working_dir = Path(working_dir or lightrag_working_dir())
        # `None` means "use LIGHTRAG_WORKSPACE"; an explicit "" still means
        # LightRAG's shared namespace, so an override is distinguishable from
        # the default.
        self.workspace = engines.lightrag_workspace() if workspace is None else workspace
        self.vector_storage = vector_storage or settings.lightrag_vector_storage
        self.vector_storage_kwargs = dict(vector_storage_kwargs or {})
        self.graph_storage = graph_storage or settings.lightrag_graph_storage
        self.graph_storage_kwargs = dict(graph_storage_kwargs or {})
        self._binding = binding
        self._rag: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._started = False
        # Slices registered for pre-chunked inserts, keyed by text hash. The
        # lock makes register → enqueue → process → unregister atomic, so two
        # concurrent documents cannot see each other's slices.
        self._prechunk_lock = threading.Lock()
        self._prechunked: dict[str, list[dict]] = {}

    # ------------------------------------------------------------- lifecycle
    @property
    def binding(self) -> LightRAGModelBinding:
        if self._binding is None:
            self._binding = build_binding()
        return self._binding

    def start(self) -> None:
        """Create the instance and initialize its storages (idempotent)."""
        with self._lock:
            if self._started:
                return
            try:
                lightrag_runtime.ensure_importable()
                from lightrag import LightRAG
            except lightrag_runtime.LightRAGRuntimeError as exc:  # pragma: no cover
                raise LightRAGUnavailable(str(exc)) from exc
            except ImportError as exc:  # pragma: no cover - optional dependency
                raise LightRAGUnavailable(
                    f"LightRAG could not be imported: {exc}") from exc

            self.working_dir.mkdir(parents=True, exist_ok=True)
            binding = self.binding
            kwargs: dict[str, Any] = {
                "working_dir": str(self.working_dir),
                "llm_model_func": binding.llm_model_func,
                "embedding_func": binding.embedding_func,
                # Token counts, not characters: LightRAG must not inherit the
                # native engine's character limits from CHUNK_SIZE.
                "chunk_token_size": int(settings.lightrag_chunk_token_size),
                "chunk_overlap_token_size": int(settings.lightrag_chunk_overlap_token_size),
                # `C` (used for pre-chunked documents) dispatches to this
                # callable; everything else keeps LightRAG's own chunkers.
                # It must be a plain closure, not a bound method: LightRAG's
                # `__post_init__` runs `asdict(self)`, which deep-copies every
                # field — a `self._dispatch_chunking` would drag the engine's
                # `threading.Lock`s through `copy.deepcopy` and fail with
                # "cannot pickle '_thread.lock' object".
                "chunking_func": self._make_chunking_func(),
            }
            if self.workspace:
                kwargs["workspace"] = self.workspace
            if self.vector_storage:
                kwargs["vector_storage"] = self.vector_storage
            if self.vector_storage_kwargs:
                kwargs["vector_db_storage_cls_kwargs"] = self.vector_storage_kwargs
            if self.graph_storage:
                kwargs["graph_storage"] = self.graph_storage
            if self.graph_storage_kwargs:
                kwargs["graph_storage_cls_kwargs"] = self.graph_storage_kwargs
            rag = LightRAG(**kwargs)
            self._run(rag.initialize_storages())
            self._rag = rag
            self._started = True
            logger.info("LightRAG engine started dir=%s workspace=%s vector=%s graph=%s "
                        "embedding=%s dim=%d", self.working_dir, self.workspace or "-",
                        self.vector_storage or "default", self.graph_storage or "default",
                        binding.embedding_model, binding.embedding_dim)

    def stop(self) -> None:
        with self._lock:
            rag, self._rag = self._rag, None
            self._started = False
        if rag is not None:
            try:
                self._run(rag.finalize_storages())
            except Exception:
                logger.exception("LightRAG finalize failed")
        self._shutdown_loop()

    def __enter__(self) -> "LightRAGEngine":
        self.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.stop()

    # ------------------------------------------------------------- execution
    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        """Start the dedicated loop thread on first use."""
        if self._loop is None:
            loop = asyncio.new_event_loop()
            thread = threading.Thread(target=loop.run_forever,
                                      name="lightrag-loop", daemon=True)
            thread.start()
            self._loop, self._thread = loop, thread
        return self._loop

    def _shutdown_loop(self) -> None:
        loop, thread = self._loop, self._thread
        self._loop = self._thread = None
        if loop is None:
            return
        loop.call_soon_threadsafe(loop.stop)
        if thread is not None:
            thread.join(timeout=5)
        loop.close()

    def _run(self, coro: Coroutine[Any, Any, Any]) -> Any:
        """Run a coroutine on the dedicated loop and wait for its result.

        Called from the workbench's worker threads, never from the loop thread
        itself; submitting to it from inside would deadlock on `future.result()`.
        The coroutine is closed on that path too, so a refused call does not
        leave an un-awaited coroutine to be garbage collected with a warning.
        """
        if self._thread is threading.current_thread():
            coro.close()
            raise RuntimeError("LightRAG engine cannot be driven from its own loop thread")
        loop = self._ensure_loop()
        future = asyncio.run_coroutine_threadsafe(coro, loop)
        return future.result()

    @property
    def rag(self) -> Any:
        if self._rag is None:
            self.start()
        return self._rag

    # ------------------------------------------------------------------ API
    def insert(self, content: str | list[str], *, ids: list[str] | None = None,
               file_paths: list[str] | None = None, skip_kg: bool = False,
               prechunked: list[str] | None = None) -> Any:
        """Index text into the graph + vector stores.

        LightRAG splits the text with its own token chunker (configured by
        `CHUNK_SIZE` / `CHUNK_OVERLAP_SIZE` and the F-strategy env vars), which
        is what makes it a distinct *splitting method* from the workbench's
        character chunker.

        `skip_kg=True` keeps the chunks in the vector store but skips entity
        extraction (LightRAG's `!` process option), so naive / mix retrieval
        still works while the graph stays untouched. It needs the explicit
        enqueue + process pair: `ainsert` does not take `process_options`.

        `prechunked`, when given, is the exact slice list to index instead of
        re-chunking: the request selects LightRAG's ``C`` strategy, whose
        dispatch goes through `_make_chunking_func`, and the slices are
        registered for the duration of this call. Without it, LightRAG's
        chunker would produce a second, different split of the same text, so
        the download and the index would disagree.
        """
        if prechunked:
            return self._insert_prechunked(content, prechunked, ids=ids,
                                           file_paths=file_paths, skip_kg=skip_kg)
        if not skip_kg:
            return self._run(self.rag.ainsert(content, ids=ids, file_paths=file_paths))

        rag = self.rag

        async def enqueue_and_process() -> None:
            await rag.apipeline_enqueue_documents(
                content, ids=ids, file_paths=file_paths, process_options="F!")
            await rag.apipeline_process_enqueue_documents()
        return self._run(enqueue_and_process())

    def _insert_prechunked(self, content: str | list[str], slices: list[str],
                           *, ids: list[str] | None, file_paths: list[str] | None,
                           skip_kg: bool) -> Any:
        """Index caller-provided slices through LightRAG's ``C`` strategy.

        The slices are keyed by a hash of the normalised text they belong to.
        `_make_chunking_func` returns them for that key and falls back to the
        fixed token chunker for any other text, so a concurrent insert of a
        different document cannot receive these slices.
        """
        from rag_core.chunkers.token import lightrag_text
        rag = self.rag
        key = _slice_key(lightrag_text(_as_text(content)))
        rows = [{"content": piece, "tokens": len(piece), "chunk_order_index": index}
                for index, piece in enumerate(slices)]
        with self._prechunk_lock:
            self._prechunked[key] = rows
            try:
                options = "C!" if skip_kg else "C"

                async def enqueue_and_process() -> None:
                    await rag.apipeline_enqueue_documents(
                        content, ids=ids, file_paths=file_paths,
                        process_options=options)
                    await rag.apipeline_process_enqueue_documents()
                return self._run(enqueue_and_process())
            finally:
                self._prechunked.pop(key, None)

    def _make_chunking_func(self):
        """LightRAG's legacy 6-arg chunker callback, bound to this engine.

        A closure rather than a bound method: see the `chunking_func` comment in
        `start()`. Everything it touches (`_prechunked`, `_slice_key`) is module
        level, so the engine's locks never enter the closure.
        """
        registered = self._prechunked

        def chunking_func(tokenizer, content, split_by_character=None,
                          split_by_character_only=False,
                          chunk_overlap_token_size=None,
                          chunk_token_size=None):
            """Registered slices win; anything else is chunked exactly as
            LightRAG would have chunked it, so the callback is transparent."""
            rows = registered.get(_slice_key(content))
            if rows is not None:
                return [dict(row) for row in rows]
            from lightrag.chunker import chunking_by_token_size
            return chunking_by_token_size(
                tokenizer, content, split_by_character, split_by_character_only,
                chunk_overlap_token_size, chunk_token_size)

        return chunking_func

    def delete_document(self, doc_id: str) -> dict:
        """Remove one document, its chunks and its graph contributions."""
        result = self._run(self.rag.adelete_by_doc_id(doc_id))
        return {"status": getattr(result, "status", ""),
                "message": getattr(result, "message", ""),
                "doc_id": getattr(result, "doc_id", doc_id)}

    def document_status(self, doc_id: str) -> dict | None:
        """The LightRAG doc_status row for `doc_id`, if it exists."""
        # Resolve the instance before submitting: accessing `self.rag` lazily
        # inside the coroutine would start the engine from its own loop thread,
        # which the `_run` guard refuses.
        rag = self.rag

        async def fetch() -> dict | None:
            return await rag.doc_status.get_by_id(doc_id)
        return self._run(fetch())

    def collection_names(self) -> dict[str, str]:
        """The Milvus collections this workspace writes, when Milvus is used."""
        from rag_core import engines
        if "Milvus" not in (self.vector_storage or ""):
            return {}
        binding = self.binding
        return {namespace: engines.lightrag_collection(
                    namespace, model=binding.embedding_model, dim=binding.embedding_dim)
                for namespace in ("chunks", "entities", "relationships")}

    @contextmanager
    def chunk_limits(self, chunk_token_size: int, chunk_overlap_token_size: int):
        """Temporarily change the chunker used by subsequently inserted docs.

        LightRAG snapshots the chunker config per document at enqueue time; the
        live `addon_params['chunker']` is what a new document reads, so it is
        mutated for the duration and restored afterwards. Values are tokens —
        LightRAG's chunker is token-based, unlike the workbench's.
        """
        chunker = self.rag.addon_params["chunker"]
        top = chunker.get("chunk_token_size")
        fixed = chunker.setdefault("fixed_token", {})
        overlap = fixed.get("chunk_overlap_token_size")
        chunker["chunk_token_size"] = int(chunk_token_size)
        fixed["chunk_overlap_token_size"] = int(chunk_overlap_token_size)
        try:
            yield
        finally:
            if top is None:
                chunker.pop("chunk_token_size", None)
            else:
                chunker["chunk_token_size"] = top
            if overlap is None:
                fixed.pop("chunk_overlap_token_size", None)
            else:
                fixed["chunk_overlap_token_size"] = overlap

    def query(self, question: str, *, mode: str = "mix", top_k: int = 60,
              chunk_top_k: int = 20, stream: bool = False,
              enable_rerank: bool = False,
              conversation_history: list[dict[str, str]] | None = None,
              **params: Any) -> Any:
        """Answer a question over the graph-augmented index.

        `enable_rerank` defaults to False here although LightRAG defaults it to
        True: the workbench configures no rerank model, so leaving it on would
        log a warning and pay a no-op pass on every query.
        `conversation_history` is context for the answering LLM only — it is
        never used for retrieval.
        """
        from lightrag import QueryParam

        param = QueryParam(mode=mode, top_k=top_k, chunk_top_k=chunk_top_k,
                           stream=stream, enable_rerank=enable_rerank,
                           conversation_history=list(conversation_history or []),
                           **params)
        return self._run(self.rag.aquery(question, param=param))

    def answer_with_sources(self, question: str, *, mode: str = "mix",
                            top_k: int = 60, chunk_top_k: int = 20,
                            conversation_history: list[dict[str, str]] | None = None,
                            **params: Any) -> dict:
        """Answer plus the retrieved chunks and entities behind it.

        Plain `aquery` returns only the answer text, which left the LightRAG
        branch of chat with no sources to cite. `aquery_llm` returns the same
        answer together with the structured retrieval result; the mapping below
        keeps the workbench's `{answer, sources}` shape so both engines answer
        the same way.
        """
        from lightrag import QueryParam

        query_param = QueryParam(mode=mode, top_k=top_k, chunk_top_k=chunk_top_k,
                                 stream=False, enable_rerank=False,
                                 conversation_history=list(conversation_history or []),
                                 **params)
        result = self._run(self.rag.aquery_llm(question, param=query_param))
        if not isinstance(result, dict):
            # Older LightRAG builds return the text directly from this call.
            return {"answer": str(result), "sources": [], "entities": []}
        llm = result.get("llm_response") or {}
        data = result.get("data") or {}
        references = {str(ref.get("reference_id")): ref.get("file_path", "")
                      for ref in data.get("references") or []}
        sources = []
        for chunk in data.get("chunks") or []:
            reference_id = str(chunk.get("reference_id") or "")
            sources.append({
                "doc_name": chunk.get("file_path") or references.get(reference_id) or "",
                "content": chunk.get("content", ""),
                "chunk_id": chunk.get("chunk_id", ""),
                "reference_id": reference_id,
                "score": None,
            })
        entities = [{
            "name": entity.get("entity_name", ""),
            "type": entity.get("entity_type", ""),
            "description": entity.get("description", ""),
            "file_path": entity.get("file_path", ""),
        } for entity in data.get("entities") or []]
        return {"answer": llm.get("content") or "", "sources": sources,
                "entities": entities, "status": result.get("status", "")}

    # ----------------------------------------------------------------- graph
    def _graph_storage(self) -> Any:
        return self.rag.chunk_entity_relation_graph

    def popular_labels(self, limit: int = 60) -> list[str]:
        """Entity names ordered by degree (most connected first)."""
        storage = self._graph_storage()

        async def fetch() -> list[str]:
            return await storage.get_popular_labels(limit)
        return list(self._run(fetch()) or [])

    def search_labels(self, query: str, limit: int = 30) -> list[str]:
        storage = self._graph_storage()

        async def fetch() -> list[str]:
            return await storage.search_labels(query, limit)
        return list(self._run(fetch()) or [])

    def graph(self, label: str = "*", max_depth: int = 2,
              max_nodes: int = 200) -> Any:
        """A bounded subgraph around `label`, or the whole graph for `*`."""
        rag = self.rag

        async def fetch() -> Any:
            return await rag.get_knowledge_graph(
                node_label=label, max_depth=max_depth, max_nodes=max_nodes)
        return self._run(fetch())

    def status(self) -> dict:
        return {
            "engine": ENGINE_LIGHTRAG,
            "started": self._started,
            "working_dir": str(self.working_dir),
            "workspace": self.workspace,
            "chat_model": self.binding.chat_model,
            "embedding_model": self.binding.embedding_model,
            "embedding_dim": self.binding.embedding_dim,
            "vector_storage": self.vector_storage or "default",
            "graph_storage": self.graph_storage or "default",
            "collections": self.collection_names(),
        }


def _as_text(content: str | list[str]) -> str:
    """The text a pre-chunked insert belongs to (the first document)."""
    if isinstance(content, str):
        return content
    return content[0] if content else ""


def _slice_key(text: str) -> str:
    """Hash of the normalised text a slice list was cut from."""
    import hashlib
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def get_engine(workspace: str | None = None) -> LightRAGEngine:
    """The engine reads and ingest share.

    Deliberately delegates to `ingest.query_engine()`: a standalone engine here
    would be a *second* LightRAG instance with its own working directory, so it
    never saw what ingest wrote (the bug that made an indexed document answer
    with "no-context"). Tests replace either this function or
    `ingest.query_engine`.

    `workspace` asks for a namespace other than the deployment's own (the graph
    page's picker); the pool then returns a sibling engine with its own backing
    directory. `None` is the deployment's workspace, unchanged.
    """
    from rag_ingest import ingest
    return ingest.query_engine(workspace)


def shutdown_engine() -> None:
    """Compatibility shim: the engine lives in the ingest pool now."""
    from rag_ingest import ingest
    ingest.shutdown_pool()
