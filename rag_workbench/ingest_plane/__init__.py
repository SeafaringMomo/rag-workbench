"""The ingest plane: write a staged document into an index and answer from it.

This package owns the destinations -- the strategies and the engine cache -- and
the retrieval that reads them back. It may import `shared`, `ports` and
`strategies`; it must never import `split_plane`, because a document that was
split on one host may be ingested on another, and the ingest side has no business
knowing how the slices were produced.

The split plane may not import this package either; `tests/test_layout.py`
asserts both directions statically.
"""
from __future__ import annotations

from rag_workbench.ingest_plane import chat, ingest

__all__ = ["chat", "ingest"]
