"""Graph storage over the rag-store `/v1` surface.

Edges are undirected on the gateway too: it normalises the endpoints and merges
one relation per pair, so `delete_edge` may name them in either order.
`GET /v1/graph/nodes/{id}` answers 404 for a missing entity, which this adapter
turns into `None` -- "not there" is an answer, not a failure.

Every read passes `?workspace=`, because the gateway's default namespace is its
own `NEO4J_WORKSPACE` (usually `base`) and the workbench writes `lightrag`: an
omitted parameter reads a different, empty graph and says `200` while doing it
(`docs/RAG-STORE-FEEDBACK.md` S6). The adapter therefore carries the workspace
it was built for and never leaves the parameter to a default.

Reads are attached to the gateway's *query-parameter* form
(`/v1/graph/node?entity_id=...`), not the path form. An `entity_id` may contain
`/` (LightRAG derives it from a document name: 13 of 268 here), and the path
form cannot address those (`docs/RAG-STORE-FEEDBACK.md` S3).
"""
from __future__ import annotations

import logging
from urllib.parse import quote

from rag_storage.adapters.store.client import StoreClient
from rag_storage.ports.errors import UpstreamError
from rag_storage.ports.graphs import GraphEdge, GraphNode, GraphSearchResult

logger = logging.getLogger(__name__)


class StoreGraphAdapter:
    """`GraphPort` over the gateway's graph routes."""

    def __init__(self, client: StoreClient, workspace: str = ""):
        self._client = client
        # Empty means "whatever the gateway is configured for"; a caller that
        # names one (the graph page's picker) gets exactly that namespace.
        self._workspace = (workspace or "").strip()

    def _params(self, **extra) -> dict:
        """The workspace on every read, plus whatever this call adds."""
        params = dict(extra)
        if self._workspace:
            params["workspace"] = self._workspace
        return params

    def with_workspace(self, workspace: str) -> "StoreGraphAdapter":
        """A copy bound to another namespace, sharing the client.

        A copy rather than a rebind: the runtime holds one adapter and two
        concurrent requests may name different workspaces, so mutating the
        shared one would let a request read the other's namespace.
        """
        return StoreGraphAdapter(self._client, workspace)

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
            payload = self._client.request(
                "GET", "/v1/graph/node", params=self._params(entity_id=entity_id))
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
                "GET", "/v1/graph/node/neighbors",
                params=self._params(entity_id=entity_id, limit=limit))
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
            payload = self._client.request(
                "GET", "/v1/graph/node/subgraph",
                params=self._params(entity_id=entity_id,
                                    depth=max(1, min(int(depth), 3)),
                                    limit=limit))
        except UpstreamError as exc:
            if exc.status == 404:
                return {"nodes": [], "edges": [], "truncated": False}
            raise
        return _canvas(payload)

    def whole_graph(self, limit: int = 400) -> dict:
        """Page the node and edge listings into the canvas shape.

        The store has no unbounded subgraph on purpose (S4), so「全图」is the two
        listings assembled here. `limit` bounds the nodes; the edges are fetched
        with the same bound because a graph whose edges outnumber its nodes
        cannot be drawn from a subset of them anyway, and `truncated` says the
        cut happened.
        """
        params = self._params(limit=max(1, min(int(limit), 1000)))
        nodes_payload = self._client.request("GET", "/v1/graph/nodes", params=params)
        edges_payload = self._client.request("GET", "/v1/graph/edges", params=params)
        return _canvas(nodes_payload, edges_payload,
                       truncated=bool(nodes_payload.get("truncated")
                                      or edges_payload.get("truncated")))

    def popular(self, limit: int = 60) -> list[str]:
        """The store orders by degree itself, so this is one bounded listing."""
        params = self._params(limit=max(1, min(int(limit), 1000)), order="degree")
        payload = self._client.request("GET", "/v1/graph/nodes", params=params)
        return [str(node.get("entity_id") or "")
                for node in payload.get("nodes") or [] if node.get("entity_id")]

    def workspaces(self) -> dict:
        """The gateway's own list, from `/v1/graph/health`.

        `health` reports every namespace the gateway can see plus its counts;
        asking it is cheaper than a per-label scan and is the same view the
        reads use, so the selector cannot offer a namespace the reads do not
        reach.
        """
        payload = self._client.request("GET", "/v1/graph/health")
        names = [str(name) for name in payload.get("workspaces") or [] if name]
        return {"workspaces": names,
                "default": str(payload.get("workspace") or ""),
                "counts": {}}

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
        payload = self._client.request(
            "GET", "/v1/graph/search",
            params=self._params(q=query, limit=limit))
        return GraphSearchResult(
            hits=[str(hit.get("entity_id") or "")
                  for hit in payload.get("hits", []) if hit.get("entity_id")],
            truncated=bool(payload.get("truncated", False)))

    def delete_node(self, entity_id: str) -> bool:
        try:
            payload = self._client.request(
                "DELETE", "/v1/graph/node", params=self._params(entity_id=entity_id))
        except UpstreamError as exc:
            if exc.status == 404:
                return False
            raise
        return int(payload.get("removed") or 0) > 0

    def delete_edge(self, source: str, target: str) -> bool:
        """Undirected: either endpoint order removes the same edge."""
        payload = self._client.request("DELETE", "/v1/graph/edges",
                                       params=self._params(source=source,
                                                           target=target))
        return int(payload.get("removed") or 0) > 0


def _canvas(nodes_payload: dict, edges_payload: dict | None = None, *,
            truncated: bool | None = None) -> dict:
    """The graph canvas's shape, from the gateway's listing fields.

    `nodes` are `{id, label, type, properties}` and `edges` are `{id, source,
    target, description, keywords, weight}` -- the same shape the LightRAG
    engine's `_normalize_graph` produces, so the service layer can swap
    backends without the page noticing.
    """
    nodes = []
    for node in nodes_payload.get("nodes") or []:
        entity_id = str(node.get("entity_id") or "")
        nodes.append({
            "id": entity_id,
            # The canvas draws `label` under each dot, so it must be the entity's
            # name -- not `labels[0]`, which is the Neo4j workspace label
            # (`lightrag`) and made every node read "lightrag" on the canvas.
            "label": entity_id,
            "type": node.get("entity_type") or "UNKNOWN",
            "properties": {k: v for k, v in node.items()
                           if k not in {"labels"}},
        })
    edges = []
    for edge in (edges_payload or {}).get("edges") or []:
        source = str(edge.get("source") or "")
        target = str(edge.get("target") or "")
        edges.append({
            "id": f"{source}|{target}",
            "source": source,
            "target": target,
            "description": edge.get("description", ""),
            "keywords": edge.get("keywords", ""),
            "weight": float(edge.get("weight", 1.0) or 1.0),
        })
    if truncated is None:
        truncated = bool((edges_payload or {}).get("truncated")
                         or nodes_payload.get("truncated"))
    return {"nodes": nodes, "edges": edges, "truncated": bool(truncated)}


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


def graphs(client: StoreClient, workspace: str = "") -> StoreGraphAdapter:
    return StoreGraphAdapter(client=client, workspace=workspace)
