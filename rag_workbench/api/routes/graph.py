"""Knowledge-graph endpoints backed by LightRAG.

The Graph page reads the graph the LightRAG engine actually built: popular
entities (by degree), a fuzzy label search, and a bounded subgraph around one
entity. A native-engine document contributes no graph, so an empty graph is a
normal answer rather than an error — the page explains that instead of showing
a failure.

Everything here is read-only. The LightRAG engine lives in `rag-ingest`, so
these routes are HTTP calls to that service: building an engine here would give
this process a second working directory and a second set of storage connections
for the same namespace.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Query

router = APIRouter()
logger = logging.getLogger(__name__)

# A graph read must not hang the request loop; the service blocks its caller
# while the store answers.
_GRAPH_TIMEOUT = 30


async def _call(method: str, path: str, **request) -> dict:
    """Ask `rag-ingest`, which owns the engine.

    The service call is blocking (`httpx` sync client), so it runs in a thread
    and is bounded: a graph read that hangs must not hold a request slot.
    """
    from rag_workbench.proxy.client import ServiceError, ingest_client

    def invoke() -> dict:
        return ingest_client().request(method, path, **request)

    try:
        return await asyncio.wait_for(asyncio.to_thread(invoke),
                                      timeout=_GRAPH_TIMEOUT)
    except asyncio.TimeoutError:
        raise HTTPException(504, "Knowledge graph query timed out") from None
    except ServiceError as exc:
        # The service answered 503 when LightRAG is unavailable; keep that.
        status = 503 if exc.status == 503 else 502
        raise HTTPException(status, str(exc)) from exc


@router.post("/api/graph/labels/popular")
async def popular_labels(limit: int = Query(60, ge=1, le=1000)):
    """Most connected entities first, so the page opens on something useful."""
    return await _call("POST", "/v1/graph/labels/popular", json={"limit": limit})


@router.post("/api/graph/labels/search")
async def search_labels(q: str = Query(..., max_length=200),
                        limit: int = Query(30, ge=1, le=100)):
    return await _call("POST", "/v1/graph/labels/search",
                       json={"query": q, "limit": limit})


@router.post("/api/graph/subgraph")
async def subgraph(label: str = Query(..., min_length=1, max_length=200),
                   max_depth: int = Query(2, ge=1, le=5),
                   max_nodes: int = Query(200, ge=1, le=2000)):
    """Nodes and edges around `label`; `*` means the whole graph.

    The response normalizes LightRAG's Pydantic objects into the plain shape the
    canvas renders, so the frontend never depends on LightRAG internals:
    `{nodes: [{id, label, type, properties}], edges: [{id, source, target,
    description, weight}], truncated, label}`.
    """
    return await _call("POST", "/v1/graph/subgraph",
                       json={"label": label, "max_depth": max_depth,
                             "max_nodes": max_nodes})
