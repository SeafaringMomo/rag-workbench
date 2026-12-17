"""Graph storage over the rag-store `/v1` surface.

Edges are undirected on the gateway too: it normalises the endpoints and merges
one relation per pair, so `delete_edge` may name them in either order.
`GET /v1/graph/nodes/{id}` answers 404 for a missing entity, which this adapter
turns into `None` -- "not there" is an answer, not a failure.
"""
from __future__ import annotations

import logging

from rag_workbench.adapters.store.client import StoreClient
from rag_workbench.ports.errors import UpstreamError
from rag_workbench.ports.graphs import GraphEdge, GraphNode, GraphSearchResult

logger = logging.getLogger(__name__)


class StoreGraphAdapter:
    """`GraphPort` over the gateway's graph routes."""

    def __init__(self, client: StoreClient):
        self._client = client

    # ---------------------------------------------------------------- port
    def upsert_nodes(self, nodes: list[GraphNode]) -> int:
        if not nodes:
            return 0
        result = self._client.request("POST", "/v1/graph/nodes", json={
            "nodes": [_node_body(node) for node in nodes]})
        written = int(result.get("nodes_written") or 0)
        logger.info("store graph nodes written=%d", written)
        return written

    def upsert_edges(self, edges: list[GraphEdge]) -> int:
        if not edges:
            return 0
        result = self._client.request("POST", "/v1/graph/edges", json={
            "edges": [_edge_body(edge) for edge in edges]})
        return int(result.get("edges_written") or 0)

    def get_node(self, entity_id: str) -> GraphNode | None:
        try:
            payload = self._client.request("GET", f"/v1/graph/nodes/{entity_id}")
        except UpstreamError as exc:
            if exc.status == 404:
                return None
            raise
        return GraphNode(
            entity_id=payload.get("entity_id", ""),
            entity_type=payload.get("entity_type", ""),
            description=payload.get("description", ""),
            source_id=payload.get("source_id", ""),
            file_path=payload.get("file_path", ""),
            extra=payload.get("extra") or {})

    def neighbors(self, entity_id: str,
                  limit: int = 100) -> list[tuple[GraphEdge, str]]:
        try:
            payload = self._client.request(
                "GET", f"/v1/graph/nodes/{entity_id}/neighbors",
                params={"limit": limit})
        except UpstreamError as exc:
            if exc.status == 404:
                return []
            raise
        result: list[tuple[GraphEdge, str]] = []
        for item in payload.get("neighbors", []):
            edge = item.get("edge") or {}
            result.append((
                GraphEdge(
                    source=edge.get("source", ""),
                    target=edge.get("target", ""),
                    description=edge.get("description", ""),
                    keywords=edge.get("keywords", ""),
                    weight=float(edge.get("weight", 1.0) or 1.0),
                    source_id=edge.get("source_id", ""),
                    extra=edge.get("extra") or {}),
                str(item.get("direction") or "both")))
        return result

    def subgraph(self, entity_id: str, depth: int = 1,
                 limit: int = 200) -> dict:
        try:
            return self._client.request(
                "GET", f"/v1/graph/nodes/{entity_id}/subgraph",
                params={"depth": max(1, min(int(depth), 3)), "limit": limit})
        except UpstreamError as exc:
            if exc.status == 404:
                return {"nodes": [], "edges": [], "truncated": False}
            raise

    def search(self, query: str, limit: int = 30) -> list[str]:
        """Entity ids matching `query`, in the store's own order."""
        return self.search_page(query, limit=limit).hits

    def search_page(self, query: str, limit: int = 30) -> GraphSearchResult:
        """The gateway answers `hits[]` plus a `truncated` flag.

        Only the ids are kept: `GraphPort.search` is what LightRAG's
        `search_labels` needs, and it works on names. `truncated` is carried
        because the store's `total` is the returned count, so it cannot say
        whether more matched.
        """
        payload = self._client.request("GET", "/v1/graph/search",
                                       params={"q": query, "limit": limit})
        return GraphSearchResult(
            hits=[str(hit.get("entity_id") or "")
                  for hit in payload.get("hits", []) if hit.get("entity_id")],
            truncated=bool(payload.get("truncated", False)))

    def delete_node(self, entity_id: str) -> bool:
        try:
            payload = self._client.request(
                "DELETE", f"/v1/graph/nodes/{entity_id}")
        except UpstreamError as exc:
            if exc.status == 404:
                return False
            raise
        return int(payload.get("removed") or 0) > 0

    def delete_edge(self, source: str, target: str) -> bool:
        """Undirected: either endpoint order removes the same edge."""
        payload = self._client.request("DELETE", "/v1/graph/edges",
                                       params={"source": source, "target": target})
        return int(payload.get("removed") or 0) > 0


def _node_body(node: GraphNode) -> dict:
    body = {"entity_id": node.entity_id,
            "entity_type": node.entity_type,
            "description": node.description,
            "source_id": node.source_id,
            "file_path": node.file_path}
    if node.extra:
        body["extra"] = node.extra
    return body


def _edge_body(edge: GraphEdge) -> dict:
    body = {"source": edge.source, "target": edge.target,
            "description": edge.description, "keywords": edge.keywords,
            "weight": edge.weight, "source_id": edge.source_id}
    if edge.extra:
        body["extra"] = edge.extra
    return body


def graphs(client: StoreClient) -> StoreGraphAdapter:
    return StoreGraphAdapter(client=client)
