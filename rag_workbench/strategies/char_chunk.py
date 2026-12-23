"""The native destination: the workbench's own Milvus collection.

The character chunker's slices are embedded with the configured model and
written to `MILVUS_COLLECTION` by `core.settings_store.insert_chunks`. This is
the pre-LightRAG path, moved here unchanged: it is a strategy like any other, so
nothing in the ingest dispatcher branches on `engine == "native"`.

Chunk sizes here are **characters**, not tokens. The number comes from the
manifest, which recorded what the splitter actually used; a token count copied
into this field would make the download differ from the index.
"""
from __future__ import annotations

import logging
import os
from typing import Callable

from rag_core.config import settings
from rag_core.object_keys import document_key
from rag_workbench.strategies.base import IndexRequest, IndexResult

logger = logging.getLogger(__name__)


class CharChunkStrategy:
    """Embed the staged slices and write them to the native collection."""

    name = "char-chunk"
    engine = "native"

    def index(self, request: IndexRequest,
              progress: Callable[[str, str], None] | None = None) -> IndexResult:
        from rag_core.model_registry import registry
        from rag_workbench.core.settings_store import milvus_client
        from rag_core import engines
        from rag_workbench.services import embedding

        def step(key: str, message: str) -> None:
            if progress:
                progress(key, message)

        contents = list(request.chunks)
        if not contents:
            raise ValueError("The staged chunk set is empty")

        # The manifest says how the document was sliced. Where to write it is the
        # request's business: `collection_name` and `bucket` are optional fields
        # the caller supplies when it knows better than the engine defaults.
        embedding_model = (request.manifest.get("embedding_model")
                           or settings.embedding_model)
        collection = request.collection_name or engines.collection_name(self.engine)

        step("embedding", f"正在使用 {embedding_model} 生成向量")
        vectors = registry.embed(contents, embedding_model)
        dims = {len(vector) for vector in vectors}
        if len(dims) != 1:
            raise ValueError("Embedding model returned inconsistent vector dimensions")
        dim = dims.pop()
        if settings.embedding_dimension and settings.embedding_dimension != dim:
            raise ValueError(f"Configured dimension {settings.embedding_dimension} "
                             f"differs from embedding output {dim}")
        step("embedding", f"已生成 {len(vectors)} 个向量，维度 {dim}")

        client = milvus_client()
        step("collection", f"正在检查 collection：{collection}")
        created = embedding.ensure_collection(client, dim, collection)
        client.load_collection(collection)
        step("collection", "collection 已就绪并加载；"
                           + ("缺失的向量索引已创建" if created else "向量索引已确认")
                           + f"；维度 {dim}")

        step("persist", "正在写入文本片段和向量")
        bucket = request.bucket or engines.minio_bucket(self.engine)
        # The manifest records how the document was sliced, not where the
        # original was stored. The key is a pure function of the document, so
        # compute it: reading it from the manifest silently produced
        # `minio://bucket/` whenever the archive had not run first.
        object_key = document_key(request.doc_id, request.filename)
        count = embedding.insert_chunks(
            request.doc_id, request.filename, contents,
            replace=False, embedding_model=embedding_model,
            collection_name=collection, vectors=vectors,
            provenance=request.provenance or None,
            title=os.path.splitext(request.filename)[0],
            url=f"minio://{bucket}/{object_key}")
        step("persist", f"已写入 {count} 条记录")
        logger.info("Native index written doc_id=%s collection=%s chunks=%d",
                    request.doc_id, collection, count)
        return IndexResult(doc_id=request.doc_id, indexed=True, chunks=count,
                           profile=request.profile,
                           collection=collection)
