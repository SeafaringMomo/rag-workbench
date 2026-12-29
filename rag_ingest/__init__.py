"""The ingest service (:8102): index a staged chunk set and answer over it.

This package owns the engine stack -- the strategies, the LightRAG engine, the
model bridge and the ingest dispatcher -- and nothing in it produces a chunk
set: slices arrive from `rag_core.shared.staging`, written by the split service.
Keeping that direction one-way is what lets a document be split on one host and
ingested on another.

It imports `rag_core` and `rag_storage`; it never imports `rag_split` or
`rag_workbench` (the control plane). Task 9 pins that scan for every package.
"""
from __future__ import annotations

from rag_ingest import (chat, embedding, ingest, jobs, prefetch, routes, settings,
                        strategies)

APP_NAME = "rag-ingest"

__all__ = ["chat", "embedding", "ingest", "jobs", "prefetch", "routes",
           "settings", "strategies"]
