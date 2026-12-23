"""Which retrieval engine owns a document, and where each engine stores it.

A document is indexed into exactly one engine:

* ``native``  — the workbench chunker (character counts) writes the workbench
  MinIO bucket and its own Milvus collection;
* ``lightrag`` — LightRAG's token chunker and graph extraction write the
  LightRAG MinIO bucket, LightRAG's Milvus collections and Neo4j.

Choosing the engine therefore chooses both the splitting strategy and every
storage location. The mapping lives here so ingest, conversion, deletion, the
API and the UI all read one definition instead of re-deriving names.
"""
from __future__ import annotations

import re

from rag_core.config import settings

ENGINE_NATIVE = "native"
ENGINE_LIGHTRAG = "lightrag"
ENGINES = (ENGINE_NATIVE, ENGINE_LIGHTRAG)

# A LightRAG workspace is a single path component and prefixes its Milvus
# collections and Neo4j labels. Empty means LightRAG's shared namespace
# (`base` in Neo4j, no prefix in Milvus) — still disjoint from the workbench's
# own collection, which never carries the `chunks_<model>_<dim>d` suffix.
_WORKSPACE_RE = re.compile(r"^[A-Za-z0-9._-]+$")


class EngineError(ValueError):
    """The requested engine (or its storage configuration) is not usable."""


def normalize_engine(value: str | None) -> str:
    """Map a request value to an engine name; empty means the native engine."""
    engine = (value or "").strip().lower() or ENGINE_NATIVE
    if engine not in ENGINES:
        raise EngineError(
            f"unknown engine {value!r}; expected one of {', '.join(ENGINES)}")
    return engine


def document_engine(row) -> str:
    """Engine of a stored document row.

    Rows created before the column existed carry no engine and were all built
    by the native path, so they fall back to it without raising on legacy junk.
    """
    try:
        value = row["engine"]
    except (KeyError, IndexError, TypeError):
        value = ""
    return ENGINE_LIGHTRAG if str(value or "").strip().lower() == ENGINE_LIGHTRAG \
        else ENGINE_NATIVE


def lightrag_workspace() -> str:
    """The validated LightRAG workspace, or '' when none is configured."""
    workspace = (settings.lightrag_workspace or "").strip()
    if not workspace:
        return ""
    if not _WORKSPACE_RE.match(workspace):
        raise EngineError(
            f"LIGHTRAG_WORKSPACE={workspace!r} is not a single path component "
            "(letters, digits, '.', '_' and '-' only)")
    return workspace


def lightrag_bucket() -> str:
    """MinIO bucket holding LightRAG-owned originals and artifacts."""
    explicit = (settings.lightrag_minio_bucket or "").strip()
    if explicit:
        return explicit
    return f"{settings.minio_bucket}-lightrag"


def minio_bucket(engine: str) -> str:
    return lightrag_bucket() if normalize_engine(engine) == ENGINE_LIGHTRAG \
        else settings.minio_bucket


def _safe_model_name(model: str) -> str:
    """LightRAG's collection suffix fold: lower-case, non-alphanumerics → '_'."""
    return re.sub(r"[^a-zA-Z0-9_]", "_", (model or "").strip().lower())


def lightrag_collection(namespace: str = "chunks", *, model: str | None = None,
                        dim: int | None = None) -> str:
    """LightRAG's container name: ``<workspace>_<namespace>_<model>_<dim>d``.

    The suffix is omitted when the model or dimension is not known yet, which
    is exactly what LightRAG does — the UI shows the prefix in that case.
    """
    workspace = lightrag_workspace()
    base = f"{workspace}_{namespace}" if workspace else namespace
    model_name = _safe_model_name(model or settings.embedding_model)
    dimension = int(dim or settings.embedding_dimension or 0)
    if not model_name or dimension <= 0:
        return base
    return f"{base}_{model_name}_{dimension}d"


def collection_name(engine: str, *, model: str | None = None,
                    dim: int | None = None) -> str:
    """The Milvus collection a document of `engine` lives in."""
    if normalize_engine(engine) == ENGINE_LIGHTRAG:
        return lightrag_collection("chunks", model=model, dim=dim)
    return settings.collection


def describe() -> dict:
    """Engine storage map for `/api/config` and the settings page.

    `milvus_collection` is the chunk container. LightRAG appends the embedding
    suffix at runtime (`<model>_<dim>d`), so when the dimension is not
    configured yet the placeholder is shown rather than a name that will not
    exist.
    """
    lightrag_chunks = lightrag_collection("chunks")
    model = _safe_model_name(settings.embedding_model) or "<model>"
    dim = int(settings.embedding_dimension or 0)
    if dim > 0:
        lightrag_display = f"{lightrag_chunks}_{model}_{dim}d"
    else:
        lightrag_display = f"{lightrag_chunks}_{model}_<dim>d"
    return {
        "default": ENGINE_NATIVE,
        "engines": [
            {
                "name": ENGINE_NATIVE,
                "label": "rag-workbench 原生",
                "chunk_unit": "char",
                "chunk_size": settings.chunk_size,
                "chunk_overlap": settings.chunk_overlap,
                "chunker": f"字符切分（{settings.chunk_size} / {settings.chunk_overlap}）",
                "minio_bucket": settings.minio_bucket,
                "milvus_collection": settings.collection,
                "graph": None,
            },
            {
                "name": ENGINE_LIGHTRAG,
                "label": "LightRAG 图谱",
                "chunk_unit": "token",
                "chunk_size": settings.lightrag_chunk_token_size,
                "chunk_overlap": settings.lightrag_chunk_overlap_token_size,
                "chunker": (f"LightRAG token 切分（{settings.lightrag_chunk_token_size} / "
                            f"{settings.lightrag_chunk_overlap_token_size}）"),
                "minio_bucket": lightrag_bucket(),
                "milvus_collection": lightrag_display,
                "graph": f"Neo4j workspace {lightrag_workspace() or 'base'}",
            },
        ],
    }
