"""The vector storage port.

`VectorRow` carries exactly the columns rag-store declares. That is not an
accident of the store's schema: the direct runtime writes the same nine fields,
so switching `STORAGE_BACKEND` cannot silently drop a column. The row's `id`,
`doc_id` and `chunk_index` are not here because `upsert()` supplies them --
`id` is derived from `<document_id>-<index>` on both backends.

`VectorHit` carries both `score` and `distance`. The store returns
`distance = 1 - score` for callers that compare the way LightRAG does; the
direct runtime computes it from the cosine score. Keeping both means a caller
picks one direction and it stays the same either way.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable


@dataclass(frozen=True)
class VectorRow:
    """One chunk to write. The nine columns both backends store."""

    content: str
    vector: list[float]
    page: int | None = None
    section: str | None = None
    title: str = ""
    url: str = ""
    doc_name: str = ""
    embedding_model: str = ""
    metadata: dict = field(default_factory=dict)


@dataclass(frozen=True)
class VectorHit:
    """One retrieval result."""

    chunk_id: str
    document_id: str
    content: str
    score: float
    # `None` when the row was read back rather than retrieved by similarity:
    # the store returns `distance: null` there, and inventing a number would
    # make a lookup look like a match.
    distance: float | None = None
    title: str = ""
    url: str = ""
    page: int | None = None
    chunk_index: int = 0
    metadata: dict = field(default_factory=dict)


@runtime_checkable
class VectorPort(Protocol):
    """Collection lifecycle, chunk writes and similarity search."""

    def ensure(self, collection: str, dimension: int) -> None:
        """Create the collection when missing; a dimension mismatch raises."""
        ...

    def describe(self, collection: str) -> dict:
        """Name, dimension, row count and whether it is loaded."""
        ...

    def upsert(self, collection: str, document_id: str, rows: list[VectorRow],
               *, replace: bool = False) -> int:
        """Write a document's chunks; `replace` drops stale trailing rows."""
        ...

    def search(self, collection: str, vector: list[float], *,
               top_k: int = 5, filter: str | None = None,
               radius: float | None = None) -> list[VectorHit]:
        """Nearest chunks; `radius` drops hits below that cosine similarity."""
        ...

    def delete_document(self, collection: str, document_id: str) -> None:
        ...

    def document_chunks(self, collection: str,
                        document_id: str) -> list[VectorHit]:
        """The rows written for one document.

        Used by the re-chunk path to carry page/section over from the previous
        split. `distance` is `None` here: this is a lookup, not a match.
        """
        ...

    def drop(self, collection: str) -> None:
        """Delete the collection and its rows; irreversible."""
        ...
