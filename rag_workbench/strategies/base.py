"""An index strategy: what a document becomes in the stores.

A document is indexed by exactly one strategy, which decides both the storage
destination and the shape written there. The workbench used to make this choice
with an `if engine == ...` chain inside `services/ingest.py`; a strategy
implements it behind one method so a new destination is a new file plus one
registration line, with no change to the dispatcher.

`engine` is the historical name (`native` / `lightrag`) and is what the
`documents.engine` column records -- the column answers "which index holds this
document", which is coarser than "which strategy produced it": one engine may
have several strategies.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Protocol, runtime_checkable

from rag_workbench.shared.settings import RunSettings


@dataclass(frozen=True)
class IndexRequest:
    """Everything a strategy needs, and nothing it has to look up.

    Assembled by the dispatcher from the staged chunk set, so a strategy never
    reads staging itself: that keeps a strategy testable with plain data and
    keeps the "one document, one read" ordering in a single place.
    """

    doc_id: str
    filename: str
    chunks: list[str]
    text: str
    manifest: dict
    # `ingest_plane.ingest.Targets` -- typed loosely because this module sits below
    # both planes and must not import either one.
    targets: Any
    run: RunSettings
    # The resolved ingest profile and whether the graph is written. A strategy
    # needs them to configure its storages; the dispatcher knows them first.
    profile: str = "full"
    skip_kg: bool = False
    # Where to write, when the caller knows better than the engine defaults.
    # Empty means "use the engine's configured collection / bucket".
    collection_name: str = ""
    bucket: str = ""
    provenance: list[dict] = field(default_factory=list)


@dataclass(frozen=True)
class IndexResult:
    """What actually happened, for the job item and the document row."""

    doc_id: str
    indexed: bool
    chunks: int
    profile: str
    collection: str = ""


@runtime_checkable
class IndexStrategy(Protocol):
    """One destination for one document."""

    name: str
    engine: str

    def index(self, request: IndexRequest,
              progress: Callable[[str, str], None] | None = None) -> IndexResult:
        """Write the document; raise on failure so the dispatcher records it."""
        ...
