"""The LightRAG destination: a graph index plus its vectors.

LightRAG extracts entities and relations from the slices and writes them to
Neo4j and Milvus, using the same embedding model the workbench is configured
with (`services/lightrag_bridge.py` makes that true). Which of the two it writes
is the ingest profile's decision, which the engine's storages encode at
construction and is why engines come from `engine_cache` rather than being built
here: LightRAG allows one live backing file per namespace.

Two units must not be confused here: the workbench's slices are characters,
LightRAG's chunk sizes are tokens. The manifest records which chunker produced
the slices; a semantic split registers its slices by content hash so the index
holds exactly the downloaded slices, and a fixed split hands LightRAG the text to
chunk with its own tokenizer.
"""
from __future__ import annotations

import logging
from typing import Callable

from rag_ingest.strategies.base import IndexRequest, IndexResult
from rag_ingest.strategies.engine_cache import engine_cache

logger = logging.getLogger(__name__)


class LightRAGGraphStrategy:
    name = "lightrag-graph"
    engine = "lightrag"

    def index(self, request: IndexRequest,
              progress: Callable[[str, str], None] | None = None) -> IndexResult:
        from rag_ingest import settings as ingest_settings
        from rag_ingest.lightrag import ingest as lightrag_ingest

        def step(key: str, message: str) -> None:
            if progress:
                progress(key, message)

        targets = request.targets
        engine = engine_cache().acquire(
            profile=request.profile,
            milvus_database=targets.resolved_milvus_database,
            neo4j_database=targets.resolved_neo4j_database,
            workspace=targets.resolved_workspace,
            # The pair this service's own `ingest-model` group resolves to: this
            # process calls the embedder and builds the LightRAG collection name
            # `<workspace>_chunks_<model>_<dim>d` from it (D9). The splitter's
            # and the QA model are other services' choices and must not leak in.
            model_pair=ingest_settings.ingest_model())

        lightrag_ingest.require_lightrag()
        result = lightrag_ingest.index_document_lightrag(
            request.doc_id, request.filename,
            {"markdown": request.text, "pages": []},
            chunk_token_size=self._token_size(request),
            chunk_overlap_token_size=self._token_overlap(request),
            skip_kg=request.skip_kg,
            engine=engine,
            # The semantic splitter's slices are already the download's; register
            # them by content hash so LightRAG indexes exactly those. The fixed
            # splitter leaves LightRAG to chunk the text with its own tokenizer.
            prechunked=list(request.chunks)
                       if request.manifest.get("chunker") == "llm_semantic" else None,
            progress=lambda key, message: step(key, "processing"))

        chunk_count = int(result.get("chunks") or 0)
        logger.info("LightRAG index written doc_id=%s profile=%s chunks=%d skip_kg=%s",
                    request.doc_id, request.profile, chunk_count, request.skip_kg)
        return IndexResult(doc_id=request.doc_id, indexed=True, chunks=chunk_count,
                           profile=request.profile,
                           collection=result.get("collection", ""))

    @staticmethod
    def _token_size(request: IndexRequest) -> int:
        # The manifest's `chunk_size` on a LightRAG document is already a token
        # count: the split served this engine and recorded its native unit. The
        # snapshot fills a manifest that predates the field.
        return int(request.manifest.get("chunk_size")
                   or request.run.chunking.token_size)

    @staticmethod
    def _token_overlap(request: IndexRequest) -> int:
        return int(request.manifest.get("chunk_overlap")
                   or request.run.chunking.overlap)
