"""Vector storage over the rag-store `/v1` surface.

The request body is fixed: the gateway now rejects a field it does not define
(`extra="forbid"`), so anything this adapter sends must be one of the columns
`API.md` declares. That is the same set `VectorRow` carries, which is what makes
the two backends interchangeable rather than merely similar.

`pages` and `sections` are parallel lists to `chunks`; a row without a value
contributes `None`, which the gateway accepts and stores as null.
"""
from __future__ import annotations

import base64
import logging

from rag_workbench.adapters.store.client import StoreClient
from rag_workbench.audit.storage_ops import record_storage_op
from rag_workbench.ports.errors import UpstreamError
from rag_workbench.ports.validate import (validate_collection, validate_dimension,
                                          validate_document_id, validate_top_k)
from rag_workbench.ports.vectors import VectorHit, VectorRow

logger = logging.getLogger(__name__)


def encode_vector(vector: list[float]) -> str:
    """Little-endian float32, base64 -- the encoding the gateway accepts."""
    import numpy as np

    return base64.b64encode(np.asarray(vector, dtype="<f4").tobytes()).decode("ascii")


class StoreVectorAdapter:
    """`VectorPort` over the gateway's vector routes."""

    def __init__(self, client: StoreClient, collection_default: str):
        self._client = client
        self._collection_default = collection_default

    # ------------------------------------------------------------- helpers
    def _collection(self, collection: str | None) -> str:
        name = collection or self._collection_default
        validate_collection(name)
        return name

    @staticmethod
    def _path(collection: str) -> str:
        return f"/v1/vector/collections/{collection}"

    # ---------------------------------------------------------------- port
    def ensure(self, collection: str, dimension: int) -> None:
        name = self._collection(collection)
        if dimension <= 0:
            raise ValueError(f"collection dimension is {dimension}; it must be positive")
        self._client.request("POST", "/v1/vector/collections",
                             json={"collection": name, "dimension": dimension})

    def describe(self, collection: str) -> dict:
        name = self._collection(collection)
        try:
            return self._client.request("GET", self._path(name))
        except UpstreamError as exc:
            if exc.status == 404:
                return {"name": name, "dimension": 0, "row_count": 0,
                        "loaded": False}
            raise

    def upsert(self, collection: str, document_id: str, rows: list[VectorRow],
               *, replace: bool = False) -> int:
        name = self._collection(collection)
        validate_document_id(document_id)
        if not rows:
            return 0
        supplied = {len(row.vector) for row in rows}
        if len(supplied) != 1:
            raise UpstreamError(
                f"vectors in one write have mixed dimensions: {sorted(supplied)}")
        payload = {
            "collection": name,
            "chunks": [row.content for row in rows],
            "vectors": [encode_vector(row.vector) for row in rows],
            # Parallel to `chunks`: the gateway stores per-chunk provenance and
            # rejects a list of a different length.
            "pages": [row.page for row in rows],
            "sections": [row.section for row in rows],
            "title": rows[0].title,
            "url": rows[0].url,
            "doc_name": rows[0].doc_name,
            "embedding_model": rows[0].embedding_model,
            "replace": replace,
        }
        result = self._client.request(
            "PUT", f"{self._path(name)}/documents/{document_id}/chunks",
            json=payload)
        written = int(result.get("written") or len(rows))
        record_storage_op(backend="store", operation="vectors.upsert",
                          target=name,
                          bytes_in=sum(len(row.content.encode("utf-8"))
                                       + len(row.vector) * 4 for row in rows),
                          status="ok")
        logger.info("store vectors written collection=%s doc_id=%s rows=%d",
                    name, document_id, written)
        return written

    def search(self, collection: str, vector: list[float], *,
               top_k: int = 5, filter: str | None = None,
               radius: float | None = None) -> list[VectorHit]:
        name = self._collection(collection)
        limit = validate_top_k(top_k)
        body: dict = {"collection": name, "query_vector": encode_vector(vector),
                      "top_k": limit}
        if filter:
            body["filter"] = filter
        if radius is not None:
            body["radius"] = radius
        try:
            result = self._client.request("POST", "/v1/vector/chunks/search",
                                          json=body)
        except UpstreamError as exc:
            if exc.status == 404:
                return []
            raise
        return [_hit(item) for item in result.get("chunks", [])]

    def delete_document(self, collection: str, document_id: str) -> None:
        name = self._collection(collection)
        validate_document_id(document_id)
        try:
            self._client.request(
                "DELETE", f"{self._path(name)}/documents/{document_id}")
        except UpstreamError as exc:
            if exc.status != 404:
                raise

    def document_chunks(self, collection: str,
                        document_id: str) -> list[VectorHit]:
        name = self._collection(collection)
        validate_document_id(document_id)
        try:
            payload = self._client.request(
                "GET", f"{self._path(name)}/documents/{document_id}/chunks")
        except UpstreamError as exc:
            if exc.status == 404:
                return []
            raise
        return [_hit(item) for item in payload.get("chunks", [])]

    def drop(self, collection: str) -> None:
        name = self._collection(collection)
        try:
            self._client.request("DELETE", self._path(name))
        except UpstreamError as exc:
            if exc.status != 404:
                raise


def _hit(item: dict) -> VectorHit:
    distance = item.get("distance")
    metadata = item.get("metadata") or {}
    return VectorHit(
        chunk_id=str(item.get("chunk_id") or ""),
        document_id=str(item.get("document_id") or ""),
        content=item.get("content") or "",
        score=float(item.get("score") or 0.0),
        distance=float(distance) if distance is not None else None,
        title=item.get("title") or "",
        url=item.get("url") or "",
        page=item.get("page"),
        chunk_index=int(item.get("chunk_index") or 0),
        metadata=metadata if isinstance(metadata, dict) else {})


def check_radius(radius: float | None) -> None:
    """The gateway's radius is a cosine similarity floor in 0-1."""
    if radius is None:
        return
    if not 0.0 <= radius <= 1.0:
        raise ValueError(f"radius must be within 0-1, got {radius}")


def vectors(client: StoreClient, collection_default: str = "") -> StoreVectorAdapter:
    from rag_workbench.config import settings

    return StoreVectorAdapter(client=client,
                              collection_default=collection_default or settings.collection)
