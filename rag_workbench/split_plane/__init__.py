"""The split plane: parse a document and cut it into slices.

Everything that turns an uploaded file into a staged chunk set lives here, and
nothing in it writes to a store: a split works while Milvus, Neo4j and the
gateway are all down. The only storage-shaped dependency is the vendored
LightRAG's own tokenizer, which is a chunker, not a destination.

This package imports `shared` and its own modules, and never `ingest_plane`.
`tests/test_layout.py` asserts that statically, because a split plane that
reached into ingest would couple "can I split" to "is the graph service up".

"""
from __future__ import annotations

from rag_workbench.split_plane import (ai_chunking, chunking, chunksets, qa,
                                       split)
from rag_workbench.shared import staging

__all__ = ["ai_chunking", "chunking", "chunksets", "qa", "split", "staging"]
