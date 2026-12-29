"""Knowledge-graph endpoints, forwarded to `rag-ingest`.

The Graph page reads the graph the LightRAG engine actually built: popular
entities (by degree), a fuzzy label search, and a bounded subgraph around one
entity. A document indexed without graph extraction contributes no graph, so an empty graph is a
normal answer rather than an error.

Everything here is read-only. The LightRAG engine lives in `rag-ingest`, so
these routes are HTTP calls to that service: building an engine here would give
this process a second working directory and a second set of storage connections
for the same namespace.
"""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException, Query

from rag_core.proxy.client import ServiceError, ingest_client

router = APIRouter()

# A graph read must not hang the request loop; the service blocks its caller
# while the store answers. It is deliberately longer than a warm read needs
# (measured: <1s once the engine exists) because the *first* graph call after
# `rag-ingest` starts also builds the engine: the pool constructs a LightRAG
# instance, probes the embedding dimension and opens Milvus/Neo4j. Measured at
# ~30s on this deployment, so a 30s ceiling turned the graph page's first load
# into a guaranteed 504. Two minutes is still bounded and still well under
# `SERVICE_CALL_TIMEOUT` (the ingest path's 30 minutes).
_GRAPH_TIMEOUT = 120


async def _call(method: str, path: str, **request) -> dict:
    """Ask `rag-ingest`, which owns the engine.

    The service call is blocking (`httpx` sync client), so it runs in a thread
    and is bounded: a graph read that hangs must not hold a request slot.
    """
    def invoke() -> dict:
        return ingest_client().request(method, path, **request)

    try:
        return await asyncio.wait_for(asyncio.to_thread(invoke),
                                      timeout=_GRAPH_TIMEOUT)
    except asyncio.TimeoutError:
        raise HTTPException(504, "Knowledge graph query timed out") from None
    except ServiceError as exc:
        # A 4xx the service chose (a bad label) is a client error: carry it
        # through with its detail. A 503 means LightRAG is unavailable; keep
        # that. Anything else (5xx, timeout, no answer) is the service's fault
        # and becomes a 502, never a bare 500.
        if exc.status in {400, 409, 422}:
            raise HTTPException(exc.status, exc.detail or str(exc)) from exc
        status = 503 if exc.status == 503 else 502
        raise HTTPException(status, str(exc)) from exc


@router.post("/api/graph/labels/popular")
async def popular_labels(limit: int = Query(60, ge=1, le=1000),
                         workspace: str = Query("", max_length=64)):
    """Most connected entities first, so the page opens on something useful."""
    body = {"limit": limit}
    if workspace:
        body["workspace"] = workspace
    return await _call("POST", "/v1/graph/labels/popular", json=body)


@router.post("/api/graph/labels/search")
async def search_labels(q: str = Query(..., max_length=200),
                        limit: int = Query(30, ge=1, le=100),
                        workspace: str = Query("", max_length=64)):
    body = {"query": q, "limit": limit}
    if workspace:
        body["workspace"] = workspace
    return await _call("POST", "/v1/graph/labels/search", json=body)


@router.post("/api/graph/subgraph")
async def subgraph(label: str = Query(..., min_length=1, max_length=200),
                   max_depth: int = Query(2, ge=1, le=5),
                   max_nodes: int = Query(200, ge=1, le=2000),
                   workspace: str = Query("", max_length=64)):
    """Nodes and edges around `label`; `*` means the whole graph.

    The service normalizes the graph into the plain shape the canvas renders,
    so the frontend never depends on LightRAG internals:
    `{nodes: [{id, label, type, properties}], edges: [{id, source, target,
    description, weight}], truncated, label}`.

    `workspace` picks the namespace the graph page's selector names; empty
    means the deployment's own (`LIGHTRAG_WORKSPACE`), so an older caller is
    unchanged and an unset workspace does not appear in the forwarded body.
    """
    body = {"label": label, "max_depth": max_depth, "max_nodes": max_nodes}
    if workspace:
        body["workspace"] = workspace
    return await _call("POST", "/v1/graph/subgraph", json=body)


@router.get("/api/graph/workspaces")
async def graph_workspaces():
    """The namespaces the graph page's selector offers, own one first.

    A `503` from the service (Neo4j unreachable) is carried through as `503` by
    `_call`, so the page can say "cannot list" instead of showing an empty
    selector that looks like "there is nothing to show".
    """
    return await _call("GET", "/v1/graph/workspaces")
