"""Chunking and vector persistence for BGE backed document embedding."""
from __future__ import annotations

import logging
from rag_core.chunkers.char import content_hash, split_text  # noqa: F401 - re-exported
from rag_core.config import settings
from rag_core.model_registry import registry

logger = logging.getLogger(__name__)


def ensure_collection(client, dim: int, collection_name: str | None = None) -> bool:
    collection_name = collection_name or settings.collection
    from pymilvus import DataType
    created = False
    if not client.has_collection(collection_name):
        schema = client.create_schema(auto_id=False, enable_dynamic_field=False)
        schema.add_field("id", DataType.VARCHAR, is_primary=True, max_length=128)
        schema.add_field("doc_id", DataType.VARCHAR, max_length=64)
        schema.add_field("doc_name", DataType.VARCHAR, max_length=512)
        schema.add_field("chunk_index", DataType.INT64)
        schema.add_field("content", DataType.VARCHAR, max_length=65535)
        schema.add_field("vector", DataType.FLOAT_VECTOR, dim=dim)
        client.create_collection(collection_name=collection_name, schema=schema)
        created = True
        logger.info("Milvus collection created name=%s dimension=%d", collection_name, dim)
    else:
        description = client.describe_collection(collection_name)
        vector_field = next((f for f in description.get("fields", []) if f.get("name") == "vector"), None)
        existing_dim = (vector_field or {}).get("params", {}).get("dim")
        if existing_dim is not None and int(existing_dim) != dim:
            raise ValueError(f"Collection {collection_name} dimension is {existing_dim}; selected embedding model returned {dim}")
    vector_indexes = client.list_indexes(collection_name, field_name="vector")
    index_created = False
    if not vector_indexes:
        index_params = client.prepare_index_params()
        index_params.add_index(field_name="vector", index_type="AUTOINDEX", metric_type="COSINE")
        client.create_index(collection_name=collection_name, index_params=index_params)
        index_created = True
        logger.info("Milvus vector index created name=%s dimension=%d created_collection=%s",
                    collection_name, dim, created)
    client.load_collection(collection_name)
    logger.info("Milvus collection loaded name=%s", collection_name)
    return index_created


def insert_chunks(doc_id: str, doc_name: str, chunks: list[str], replace: bool = False,
                  embedding_model: str | None = None, collection_name: str | None = None,
                  vectors: list[list[float]] | None = None,
                  provenance: list[dict] | None = None, *, title: str = "",
                  url: str = "") -> int:
    """Write chunk text plus vectors; `provenance` carries per-chunk page/section.

    `provenance[i]` holds `{"page": int|None, "section": str|None}` for chunk `i`.
    `title` is the document title; when absent, the first chunk's section is used
    so a chunk cited without a heading still has something to show.
    """
    if not chunks:
        return 0
    collection_name = collection_name or settings.collection
    vectors = vectors if vectors is not None else registry.embed(chunks, embedding_model)
    dims = {len(v) for v in vectors}
    if len(dims) != 1:
        raise ValueError("Embedding model returned inconsistent vector dimensions")
    dim = dims.pop()
    if settings.embedding_dimension and settings.embedding_dimension != dim:
        raise ValueError(f"Configured dimension {settings.embedding_dimension} differs from model dimension {dim}")
    document_title = title or _first_section(chunks, provenance) or doc_name
    from rag_workbench.ports.vectors import VectorRow
    from rag_workbench.runtime import runtime

    rows = []
    for index, (chunk, vector) in enumerate(zip(chunks, vectors)):
        info = provenance[index] if provenance and index < len(provenance) else {}
        rows.append(VectorRow(
            content=chunk, vector=list(vector),
            page=(info or {}).get("page"), section=(info or {}).get("section"),
            title=document_title, url=url, doc_name=doc_name,
            embedding_model=embedding_model or ""))
    written = runtime().vectors().upsert(collection_name, doc_id, rows,
                                         replace=replace)
    logger.info("Vectors persisted collection=%s doc_id=%s rows=%d dimension=%d replace=%s",
                collection_name, doc_id, written, dim, replace)
    return written


def _first_section(chunks: list[str], provenance: list[dict] | None) -> str:
    """Title fallback: the first heading any chunk sits under."""
    for info in provenance or []:
        section = (info or {}).get("section")
        if section:
            return section
    return ""


def delete_document_vectors(doc_id: str, collection_name: str | None = None) -> None:
    collection_name = collection_name or settings.collection
    from rag_workbench.runtime import runtime
    runtime().vectors().delete_document(collection_name, doc_id)
    logger.info("Vectors deleted collection=%s doc_id=%s", collection_name, doc_id)
