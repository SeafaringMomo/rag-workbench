"""The direct vector adapter, over the Milvus SDK.

Two things are deliberately narrower than the existing code in
`services/embedding.py`:

* the row carries exactly the nine columns `VectorRow` declares, so a backend
  switch cannot drop a field the store does not have;
* `top_k` is clamped by `ports.validate` to the same ceiling the store applies,
  so an oversized request returns the same number of hits either way.
"""
from __future__ import annotations

import logging
import time
from typing import Callable

from rag_workbench.ports.errors import ValidationError
from rag_workbench.ports.validate import (validate_collection, validate_dimension,
                                          validate_document_id, validate_top_k)
from rag_workbench.ports.vectors import VectorHit, VectorRow

logger = logging.getLogger(__name__)

# The columns the store declares; the direct row must not exceed them.
ROW_FIELDS = ("id", "doc_id", "doc_name", "chunk_index", "content", "vector",
              "title", "url", "page", "metadata")


class DirectVectorAdapter:
    """`VectorPort` over a `pymilvus` MilvusClient."""

    def __init__(self, collection_default: str,
                 client_factory: Callable[[], object]):
        self._collection_default = collection_default
        self._client_factory = client_factory

    # ------------------------------------------------------------- helpers
    def _collection(self, collection: str | None) -> str:
        name = collection or self._collection_default
        validate_collection(name)
        return name

    def _dimension(self, client, collection: str) -> int:
        description = client.describe_collection(collection)
        for field in description.get("fields", []):
            if field.get("name") == "vector":
                return int(field.get("params", {}).get("dim") or 0)
        return 0

    # ---------------------------------------------------------------- port
    def ensure(self, collection: str, dimension: int) -> None:
        name = self._collection(collection)
        if dimension <= 0:
            raise ValidationError(f"collection dimension is {dimension}; it must be positive")
        client = self._client_factory()
        if client.has_collection(name):
            validate_dimension(self._dimension(client, name), dimension)
            return
        from pymilvus import DataType

        schema = client.create_schema(auto_id=False, enable_dynamic_field=False)
        schema.add_field("id", DataType.VARCHAR, is_primary=True, max_length=128)
        schema.add_field("doc_id", DataType.VARCHAR, max_length=64)
        schema.add_field("doc_name", DataType.VARCHAR, max_length=512)
        schema.add_field("chunk_index", DataType.INT64)
        schema.add_field("content", DataType.VARCHAR, max_length=65535)
        schema.add_field("vector", DataType.FLOAT_VECTOR, dim=dimension)
        schema.add_field("title", DataType.VARCHAR, max_length=512)
        schema.add_field("url", DataType.VARCHAR, max_length=1024)
        schema.add_field("page", DataType.INT64)
        schema.add_field("metadata", DataType.JSON)
        client.create_collection(collection_name=name, schema=schema)
        index_params = client.prepare_index_params()
        index_params.add_index(field_name="vector", index_type="AUTOINDEX",
                               metric_type="COSINE")
        client.create_index(collection_name=name, index_params=index_params)
        client.load_collection(name)
        logger.info("Milvus collection created name=%s dimension=%d", name, dimension)

    def describe(self, collection: str) -> dict:
        name = self._collection(collection)
        client = self._client_factory()
        if not client.has_collection(name):
            return {"name": name, "dimension": 0, "row_count": 0, "loaded": False}
        description = client.describe_collection(name)
        return {"name": name, "dimension": self._dimension(client, name),
                "row_count": 0,
                "loaded": bool(description.get("loaded", False)),
                "fields": [f.get("name") for f in description.get("fields", [])]}

    def upsert(self, collection: str, document_id: str, rows: list[VectorRow],
               *, replace: bool = False) -> int:
        name = self._collection(collection)
        validate_document_id(document_id)
        if not rows:
            return 0
        client = self._client_factory()
        dimension = len(rows[0].vector)
        supplied = {len(row.vector) for row in rows}
        if len(supplied) != 1:
            raise ValidationError(
                f"vectors in one write have mixed dimensions: {sorted(supplied)}")
        if client.has_collection(name):
            validate_dimension(self._dimension(client, name), dimension)
        else:
            self.ensure(name, dimension)
        payload = [self._row(name, document_id, index, row)
                   for index, row in enumerate(rows)]
        bytes_in = sum(len(row.content.encode("utf-8")) + len(row.vector) * 4
                       for row in rows)
        started = time.monotonic()
        try:
            client.upsert(collection_name=name, data=payload)
            if replace:
                # Upsert already replaced the rows written above; this drops the
                # stale tail left by an earlier, longer split.
                client.delete(collection_name=name,
                              filter=f'doc_id == "{document_id}" and '
                                     f"chunk_index >= {len(payload)}")
        except Exception as exc:
            self._audit("vectors.upsert", name, bytes_in, started, exc)
            raise
        self._audit("vectors.upsert", name, bytes_in, started)
        logger.info("Milvus vectors written collection=%s doc_id=%s rows=%d",
                    name, document_id, len(payload))
        return len(payload)

    def _audit(self, operation: str, target: str, bytes_in: int,
               started: float, error: Exception | None = None) -> None:
        """One row per operation; the port is where a caller cannot forget it."""
        from rag_workbench.audit.storage_ops import record_storage_op

        record_storage_op(
            backend="direct", operation=operation, target=target,
            bytes_in=bytes_in,
            latency_ms=int((time.monotonic() - started) * 1000),
            status="error" if error else "ok",
            error=str(error)[:2000] if error else "")

    def _row(self, collection: str, document_id: str, index: int,
             row: VectorRow) -> dict:
        record = {
            "id": f"{document_id}-{index}",
            "doc_id": document_id,
            "doc_name": row.doc_name,
            "chunk_index": index,
            "content": row.content,
            "vector": list(row.vector),
            "title": row.title,
            "url": row.url or None,
            "page": row.page,
            "metadata": {**row.metadata,
                         "section": row.section,
                         "embedding_model": row.embedding_model,
                         "chunk_index": index},
        }
        return {key: record[key] for key in ROW_FIELDS}

    def search(self, collection: str, vector: list[float], *,
               top_k: int = 5, filter: str | None = None,
               radius: float | None = None) -> list[VectorHit]:
        name = self._collection(collection)
        limit = validate_top_k(top_k)
        client = self._client_factory()
        if not client.has_collection(name):
            return []
        kwargs: dict = {"collection_name": name, "data": [list(vector)],
                        "limit": limit,
                        "output_fields": ["*"]}
        if filter:
            kwargs["filter"] = filter
        if radius is not None:
            kwargs["radius"] = radius
        result = client.search(**kwargs)
        hits = [self._hit(row) for row in (result[0] if result else [])]
        # The SDK's radius support varies by version; filtering here keeps the
        # result identical to the store path, which enforces it server-side.
        return _filter_by_radius(hits, radius)

    def _hit(self, row: dict) -> VectorHit:
        entity = row.get("entity", row) or {}
        score = float(row.get("distance", 0.0) or 0.0)
        metadata = entity.get("metadata") or {}
        return VectorHit(
            chunk_id=str(entity.get("id") or row.get("id") or ""),
            document_id=str(entity.get("doc_id") or ""),
            content=entity.get("content") or "",
            score=score,
            distance=round(1.0 - score, 6),
            title=entity.get("title") or "",
            url=entity.get("url") or "",
            page=entity.get("page"),
            chunk_index=int(entity.get("chunk_index") or 0),
            metadata=metadata if isinstance(metadata, dict) else {})

    def delete_document(self, collection: str, document_id: str) -> None:
        name = self._collection(collection)
        validate_document_id(document_id)
        client = self._client_factory()
        if not client.has_collection(name):
            return
        client.delete(collection_name=name, filter=f'doc_id == "{document_id}"')

    def document_chunks(self, collection: str,
                        document_id: str) -> list[VectorHit]:
        name = self._collection(collection)
        validate_document_id(document_id)
        client = self._client_factory()
        if not client.has_collection(name):
            return []
        rows = client.query(collection_name=name,
                            filter=f'doc_id == "{document_id}"',
                            output_fields=["*"])
        return [self._lookup_hit(row) for row in rows]

    def _lookup_hit(self, row: dict) -> VectorHit:
        """A stored row read back: there is no similarity score to report."""
        metadata = row.get("metadata") or {}
        return VectorHit(
            chunk_id=str(row.get("id") or ""),
            document_id=str(row.get("doc_id") or ""),
            content=row.get("content") or "",
            score=0.0,
            distance=None,
            title=row.get("title") or "",
            url=row.get("url") or "",
            page=row.get("page"),
            chunk_index=int(row.get("chunk_index") or 0),
            metadata=metadata if isinstance(metadata, dict) else {})

    def drop(self, collection: str) -> None:
        name = self._collection(collection)
        client = self._client_factory()
        if client.has_collection(name):
            client.drop_collection(name)


def _filter_by_radius(hits: list[VectorHit], radius: float | None) -> list[VectorHit]:
    """The direct SDK has no radius knob on every version; filter here."""
    if radius is None:
        return hits
    return [hit for hit in hits if hit.score >= radius]


def vectors(collection_default: str = "") -> DirectVectorAdapter:
    """The adapter wired to the configured Milvus endpoint."""
    from rag_workbench.config import settings
    from rag_workbench.core.settings_store import milvus_client

    return DirectVectorAdapter(
        collection_default=collection_default or settings.collection,
        client_factory=milvus_client)
