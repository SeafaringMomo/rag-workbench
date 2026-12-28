"""The graph storage port.

Edges are **undirected**, matching LightRAG's `BaseGraphStorage` and the store's
own change to `MERGE (lo)-[r:DIRECTED]-(hi)`. `source` and `target` name the two
endpoints; they do not imply a direction, and `delete_edge` accepts them in
either order.

`neighbors()` returns the edge together with the direction as stored, because
LightRAG's citation code reads that field. The direction is informational -- a
lookup never depends on it.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable


@dataclass(frozen=True)
class GraphNode:
    """One entity."""

    entity_id: str
    entity_type: str = ""
    description: str = ""
    source_id: str = ""
    file_path: str = ""
    extra: dict = field(default_factory=dict)


@dataclass(frozen=True)
class GraphEdge:
    """One relation between two entities. Undirected."""

    source: str
    target: str
    description: str = ""
    keywords: str = ""
    weight: float = 1.0
    source_id: str = ""
    extra: dict = field(default_factory=dict)


@dataclass(frozen=True)
class GraphSearchResult:
    """One page of entity-name matches.

    `hits` holds the entity ids in the store's own order. `truncated` is the
    only signal that more matched: the store reports the returned count as
    `total`, so `total == len(hits)` always holds and cannot answer that.
    """

    hits: list[str] = field(default_factory=list)
    truncated: bool = False


@runtime_checkable
class GraphPort(Protocol):
    """Entity and relation storage, plus the traversals the graph page needs."""

    def upsert_nodes(self, nodes: list[GraphNode]) -> int:
        """Merge by `entity_id`; returns how many were written."""
        ...

    def upsert_edges(self, edges: list[GraphEdge]) -> int:
        """Merge undirected edges; a repeated pair updates the existing edge."""
        ...

    def get_node(self, entity_id: str) -> GraphNode | None:
        """The entity, or None when it does not exist."""
        ...

    def neighbors(self, entity_id: str,
                  limit: int = 100) -> list[tuple[GraphEdge, str]]:
        """Incident edges with their stored direction."""
        ...

    def subgraph(self, entity_id: str, depth: int = 1,
                 limit: int = 200) -> dict:
        """A bounded neighbourhood: `{"nodes": [...], "edges": [...],
        "truncated": bool}`.

        The shape the graph canvas renders: `nodes` are `{id, label, type,
        properties}` and `edges` are `{id, source, target, description,
        keywords, weight}`. Both backends answer the same shape so the service
        layer never sees which storage served it.
        """
        ...

    def whole_graph(self, limit: int = 400) -> dict:
        """Every entity and relation up to `limit`, in the same shape as
        `subgraph`.

        This is the graph page's「全图」. The store has no unbounded entry point
        by design (`docs/RAG-STORE-FEEDBACK.md` S4: a boundless subgraph grows
        without limit), so this pages the node and edge listings and assembles
        the same `{nodes, edges, truncated}` shape. The namespace is whatever
        the adapter was built for (`with_workspace()` picks another).
        """
        ...

    def with_workspace(self, workspace: str) -> "GraphPort":
        """A copy bound to another namespace, sharing connections.

        A copy rather than a rebind: the runtime holds one adapter and two
        concurrent requests may name different workspaces (the graph page's
        selector), so mutating the shared one would let a request read the
        other's namespace. Both adapters answer the same calls, so the caller
        gets the same shape.
        """
        ...

    def workspaces(self) -> dict:
        """`{workspaces: [...], counts: {...}}`, for the graph page's selector.

        A picker needs the namespaces that actually exist: with
        `?workspace=<unknown>` the gateway answers `200` and an empty graph
        (`docs/RAG-STORE-FEEDBACK.md` S6), so a free-text namespace field turns
        a typo into "the graph is empty". Both backends answer this shape so the
        service never branches on which storage it is talking to.
        """
        ...

    def popular(self, limit: int = 60) -> list[str]:
        """Entity names ordered by degree, most connected first.

        The graph page's opening view. A backend that can order by degree asks
        the store to; one that cannot counts edges itself, so the two agree on
        what the list means even when their costs differ.
        """
        ...

    def search(self, query: str, limit: int = 30) -> list[str]:
        """Entity ids whose name or description contains `query`."""
        ...

    def search_page(self, query: str, limit: int = 30) -> "GraphSearchResult":
        """The same search, reporting whether the store had more to give.

        `total` is the number of hits returned, not the number that matched --
        a caller that needs "are there more" reads `truncated`, never `total`.
        """
        ...

    def delete_node(self, entity_id: str) -> bool:
        """Remove the entity and every incident edge."""
        ...

    def delete_edge(self, source: str, target: str) -> bool:
        """Remove one undirected edge, leaving both nodes.

        Idempotent: False when the edge did not exist.
        """
        ...
