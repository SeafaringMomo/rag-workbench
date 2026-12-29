"""The split service (:8101): parse, chunk and stage a document.

Everything that turns an uploaded file into a staged chunk set lives here, and
nothing in it writes to a store: a split works while Milvus, Neo4j and the
gateway are all down. Its settings live in its own ledger, so the split page is
fully usable with the control plane down.

This package imports `rag_core` and its own modules; it never imports
`rag_ingest` or `rag_workbench` (the control plane). `tests/control/test_layout.py`
asserts the split-ingest direction statically today; Task 9 generalises the scan
to all five packages.
"""
from __future__ import annotations

from rag_split import ai_chunking, artifacts, chunking, jobs, qa, settings, split

APP_NAME = "rag-split"

__all__ = ["ai_chunking", "artifacts", "chunking", "jobs", "qa", "settings", "split"]
