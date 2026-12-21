"""The split plane: parse a document and cut it into slices.

Everything that turns an uploaded file into a staged chunk set lives here, and
nothing in it writes to a store: a split works while Milvus, Neo4j and the
gateway are all down. The only storage-shaped dependency is the vendored
LightRAG's own tokenizer, which is a chunker, not a destination.

This package imports `shared` and its own modules, and never `ingest_plane`.
`tests/test_layout.py` asserts that statically, because a split plane that
reached into ingest would couple "can I split" to "is the graph service up".

The modules are still under `services/` for now; Task 7 of
`docs/plans/2026-12-21-p6-p8-strategies-and-layers.md` moves the files and
turns `services/*` into shims, so the two steps stay separately revertible.
"""
from __future__ import annotations

from rag_workbench.services import (ai_chunking, chunking, chunksets, qa,
                                    split, staging)

__all__ = ["ai_chunking", "chunking", "chunksets", "qa", "split", "staging"]
