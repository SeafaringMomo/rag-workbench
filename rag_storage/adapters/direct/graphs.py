"""The direct graph adapter, over the Neo4j driver.

The edge semantics are LightRAG's, and now the store's too: **undirected**. A
pair of entities has one relation however it was written, so the endpoints are
normalised to a canonical order before the MERGE. Writing the pair again from
the other side updates that one edge rather than creating a mirror.

`source`/`target` are kept as properties because LightRAG's citation code reads
them for display; they are informational, and no lookup depends on them.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Callable

from rag_storage.ports.errors import ValidationError
from rag_storage.ports.graphs import GraphEdge, GraphNode, GraphSearchResult

logger = logging.getLogger(__name__)

DEFAULT_EDGE_TYPE = "DIRECTED"


def canonical_pair(source: str, target: str) -> tuple[str, str]:
    """The order an undirected edge is stored in."""
    return (source, target) if source <= target else (target, source)


class DirectGraphAdapter:
    """`GraphPort` over a Neo4j driver, called synchronously."""

    def __init__(self, driver_factory: Callable[[], object],
                 database: str = "", workspace: str = ""):
        self._driver_factory = driver_factory
        self._database = database
        self._workspace = workspace

    # ------------------------------------------------------------- helpers
    @property
    def label(self) -> str:
        """The workspace as a node label; LightRAG's default is `base`."""
        return self._workspace or "base"

    def _quoted_label(self, workspace: str = "") -> str:
        # Backticks are escaped by doubling, the way Cypher does; a workspace
        # name is configuration, not user input, but a label injects by design
        # and this keeps it from injecting anything else.
        name = (workspace or self.label).replace("`", "``")
        return "`" + name + "`"

    def with_workspace(self, workspace: str) -> "DirectGraphAdapter":
        """A copy bound to another namespace, sharing the driver factory."""
        return DirectGraphAdapter(self._driver_factory, database=self._database,
                                  workspace=workspace)

    def _run(self, work):
        """Drive one async Neo4j call from this synchronous port."""
        return asyncio.run(work())

    def _check_entity(self, entity_id: str) -> None:
        if not entity_id or len(entity_id) > 255 \
                or any(ord(ch) < 32 for ch in entity_id) or "`" in entity_id:
            raise ValidationError(
                f"entity id {entity_id!r} is not legal; expected 1-255 characters "
                "without control characters or backticks")

    # ---------------------------------------------------------------- port
    def upsert_nodes(self, nodes: list[GraphNode]) -> int:
        if not nodes:
            return 0
        for node in nodes:
            self._check_entity(node.entity_id)
        label = self._quoted_label()
        payload = [{"entity_id": node.entity_id,
                    "properties": {**_properties(node), "entity_id": node.entity_id}}
                   for node in nodes]

        async def work() -> None:
            driver = self._driver_factory()
            async with driver.session(database=self._database) as session:
                async def tx(tx_):
                    await tx_.run(
                        f"UNWIND $nodes AS row "
                        f"MERGE (n:{label} {{entity_id: row.entity_id}}) "
                        f"SET n += row.properties", nodes=payload)
                await session.execute_write(tx)

        self._run(work)
        return len(payload)

    def upsert_edges(self, edges: list[GraphEdge]) -> int:
        if not edges:
            return 0
        for edge in edges:
            self._check_entity(edge.source)
            self._check_entity(edge.target)
        label = self._quoted_label()
        payload = []
        for edge in edges:
            low, high = canonical_pair(edge.source, edge.target)
            payload.append({
                "source": low, "target": high,
                "properties": {**_edge_properties(edge),
                               "source": edge.source, "target": edge.target,
                               "source_id": edge.source_id}})

        async def work() -> None:
            driver = self._driver_factory()
            async with driver.session(database=self._database) as session:
                async def tx(tx_):
                    # Undirected MERGE: one relation per pair, whichever side
                    # is named first.
                    await tx_.run(
                        f"UNWIND $edges AS row "
                        f"MATCH (source:{label} {{entity_id: row.source}}) "
                        f"MATCH (target:{label} {{entity_id: row.target}}) "
                        f"MERGE (source)-[r:{DEFAULT_EDGE_TYPE}]-(target) "
                        f"SET r += row.properties", edges=payload)
                await session.execute_write(tx)

        self._run(work)
        return len(payload)

    def get_node(self, entity_id: str) -> GraphNode | None:
        label = self._quoted_label()

        async def work():
            driver = self._driver_factory()
            async with driver.session(database=self._database) as session:
                result = await session.run(
                    f"MATCH (n:{label} {{entity_id: $id}}) RETURN n", id=entity_id)
                record = await result.single()
                return dict(record["n"]) if record else None

        found = self._run(work)
        if not found:
            return None
        return _node_from(found)

    def neighbors(self, entity_id: str,
                  limit: int = 100) -> list[tuple[GraphEdge, str]]:
        label = self._quoted_label()

        async def work():
            driver = self._driver_factory()
            async with driver.session(database=self._database) as session:
                result = await session.run(
                    f"MATCH (n:{label} {{entity_id: $id}})-[r]-(other) "
                    f"RETURN other.entity_id AS other, r AS rel LIMIT $limit",
                    id=entity_id, limit=int(limit))
                records = [record async for record in result]
                rows = []
                for record in records:
                    properties = dict(record["rel"])
                    low, high = canonical_pair(entity_id, record["other"])
                    rows.append((_edge_from(low, high, properties),
                                 _direction(properties, entity_id)))
                return rows

        return self._run(work)

    def subgraph(self, entity_id: str, depth: int = 1,
                 limit: int = 200) -> dict:
        label = self._quoted_label()
        hop = max(1, min(int(depth), 3))

        async def work():
            driver = self._driver_factory()
            async with driver.session(database=self._database) as session:
                result = await session.run(
                    f"MATCH path = (n:{label} {{entity_id: $id}})-[*1..{hop}]-(m) "
                    f"RETURN path LIMIT $limit", id=entity_id, limit=int(limit))
                nodes: dict[str, dict] = {}
                edges: dict[str, dict] = {}
                async for record in result:
                    for node in record["path"].nodes:
                        properties = dict(node)
                        nodes[properties.get("entity_id", "")] = properties
                    for rel in record["path"].relationships:
                        start = dict(rel.start_node).get("entity_id", "")
                        end = dict(rel.end_node).get("entity_id", "")
                        low, high = canonical_pair(start, end)
                        edges[f"{low}|{high}"] = _edge_from(
                            low, high, dict(rel)).__dict__
                return {"nodes": [{"id": key, "label": values.get("entity_id", key),
                                   "type": values.get("entity_type", ""),
                                   "properties": values}
                                  for key, values in nodes.items()],
                        "edges": list(edges.values()),
                        "truncated": False}

        return self._run(work)

    def whole_graph(self, limit: int = 400) -> dict:
        """Every entity and relation up to `limit`, in the canvas shape.

        The label is the adapter's own workspace; `with_workspace()` picks
        another for the graph page's selector.
        """
        label = self._quoted_label()
        wanted = max(1, int(limit))

        async def work() -> dict:
            driver = self._driver_factory()
            async with driver.session(database=self._database) as session:
                node_result = await session.run(
                    f"MATCH (n:{label}) RETURN n LIMIT $limit", limit=wanted + 1)
                nodes = []
                async for record in node_result:
                    properties = dict(record["n"])
                    nodes.append({
                        "id": str(properties.get("entity_id", "")),
                        "label": str(properties.get("entity_id", "")),
                        "type": properties.get("entity_type") or "UNKNOWN",
                        "properties": properties,
                    })
                edge_result = await session.run(
                    f"MATCH (a:{label})-[r:DIRECTED]-(b:{label}) "
                    f"WHERE a <> b AND elementId(a) < elementId(b) "
                    f"RETURN a.entity_id AS source, b.entity_id AS target, r "
                    f"LIMIT $limit", limit=wanted + 1)
                edges = []
                async for record in edge_result:
                    properties = dict(record["r"])
                    source, target = canonical_pair(record["source"], record["target"])
                    edges.append({
                        "id": f"{source}|{target}",
                        "source": source,
                        "target": target,
                        "description": properties.get("description", ""),
                        "keywords": properties.get("keywords", ""),
                        "weight": float(properties.get("weight", 1.0) or 1.0),
                    })
            return {"nodes": nodes[:wanted], "edges": edges[:wanted],
                    "truncated": len(nodes) > wanted or len(edges) > wanted}

        return self._run(work)

    def popular(self, limit: int = 60) -> list[str]:
        """Entity names ordered by degree, counted inside one workspace."""
        label = self._quoted_label()
        wanted = max(1, int(limit))

        async def work() -> list[str]:
            driver = self._driver_factory()
            async with driver.session(database=self._database) as session:
                result = await session.run(
                    f"MATCH (n:{label}) "
                    f"OPTIONAL MATCH (n)-[r:DIRECTED]-(m:{label}) "
                    f"RETURN n.entity_id AS id, count(DISTINCT r) AS degree "
                    f"ORDER BY degree DESC, id LIMIT $limit", limit=wanted)
                return [record["id"] async for record in result]

        return self._run(work)

    def workspaces(self) -> dict:
        """A Neo4j label scan: every namespace and its node count.

        The same query the store answers from `health`, so the selector offers
        the same names whichever backend serves the reads.
        """
        async def work() -> dict:
            driver = self._driver_factory()
            async with driver.session(database=self._database) as session:
                result = await session.run(
                    "MATCH (n) UNWIND labels(n) AS l "
                    "RETURN l AS workspace, count(*) AS c ORDER BY c DESC")
                rows = [{"workspace": record["workspace"], "c": record["c"]}
                        async for record in result]
            return rows

        rows = self._run(work())
        names = [row["workspace"] for row in rows if row.get("workspace")]
        return {"workspaces": names, "default": self.label,
                "counts": {row["workspace"]: row["c"] for row in rows
                           if row.get("workspace")}}

    def search(self, query: str, limit: int = 30) -> list[str]:
        """Entity ids matching `query`."""
        return self.search_page(query, limit=limit).hits

    def search_page(self, query: str, limit: int = 30) -> GraphSearchResult:
        """One row over the limit is fetched only to learn whether more matched.

        `LIMIT limit + 1` mirrors the store's own approach, so both backends
        report `truncated` on the same condition.
        """
        label = self._quoted_label()
        wanted = max(1, int(limit))

        async def work() -> GraphSearchResult:
            driver = self._driver_factory()
            async with driver.session(database=self._database) as session:
                result = await session.run(
                    f"MATCH (n:{label}) "
                    f"WHERE n.entity_id CONTAINS $q OR n.description CONTAINS $q "
                    f"RETURN n.entity_id AS id ORDER BY id LIMIT $limit",
                    q=query, limit=wanted + 1)
                ids = [record["id"] async for record in result]
            return GraphSearchResult(hits=ids[:wanted], truncated=len(ids) > wanted)

        return self._run(work)

    def delete_node(self, entity_id: str) -> bool:
        label = self._quoted_label()

        async def work() -> bool:
            driver = self._driver_factory()
            async with driver.session(database=self._database) as session:
                async def tx(tx_):
                    result = await tx_.run(
                        f"MATCH (n:{label} {{entity_id: $id}}) "
                        f"DETACH DELETE n RETURN count(n) AS removed", id=entity_id)
                    record = await result.single()
                    return bool(record and record["removed"])

                return await session.execute_write(tx)

        return self._run(work)

    def delete_edge(self, source: str, target: str) -> bool:
        label = self._quoted_label()
        low, high = canonical_pair(source, target)

        async def work() -> bool:
            driver = self._driver_factory()
            async with driver.session(database=self._database) as session:
                async def tx(tx_):
                    result = await tx_.run(
                        f"MATCH (a:{label} {{entity_id: $low}})"
                        f"-[r:{DEFAULT_EDGE_TYPE}]-"
                        f"(b:{label} {{entity_id: $high}}) "
                        f"WITH r, count(r) AS ignored LIMIT 1 "
                        f"DELETE r RETURN 1 AS removed", low=low, high=high)
                    record = await result.single()
                    return bool(record)

                return await session.execute_write(tx)

        return self._run(work)


def _properties(node: GraphNode) -> dict:
    properties = {
        "entity_type": node.entity_type,
        "description": node.description,
        "source_id": node.source_id,
        "file_path": node.file_path,
    }
    properties.update(node.extra or {})
    return {key: value for key, value in properties.items() if value not in ("", None)}


def _edge_properties(edge: GraphEdge) -> dict:
    properties = {
        "description": edge.description,
        "keywords": edge.keywords,
        "weight": edge.weight,
    }
    properties.update(edge.extra or {})
    return properties


def _node_from(properties: dict) -> GraphNode:
    return GraphNode(
        entity_id=properties.get("entity_id", ""),
        entity_type=properties.get("entity_type", ""),
        description=properties.get("description", ""),
        source_id=properties.get("source_id", ""),
        file_path=properties.get("file_path", ""))


def _edge_from(source: str, target: str, properties: dict) -> GraphEdge:
    return GraphEdge(
        source=source, target=target,
        description=properties.get("description", ""),
        keywords=properties.get("keywords", ""),
        weight=float(properties.get("weight", 1.0) or 1.0),
        source_id=properties.get("source_id", ""))


def _direction(properties: dict, entity_id: str) -> str:
    """The direction the edge was written in, from `entity_id`'s side."""
    stored_source = properties.get("source", "")
    stored_target = properties.get("target", "")
    if not stored_source or not stored_target:
        return "both"
    if stored_source == entity_id:
        return "out"
    if stored_target == entity_id:
        return "in"
    return "both"


def graphs(database: str = "", workspace: str = "") -> DirectGraphAdapter:
    """The adapter wired to the configured Neo4j endpoint."""
    import os

    from rag_core.config import settings

    def driver():
        from neo4j import AsyncGraphDatabase
        uri = os.getenv("NEO4J_URI", "")
        if not uri:
            raise RuntimeError(
                "NEO4J_URI is not set; the direct graph backend needs it")
        return AsyncGraphDatabase.driver(
            uri, auth=(os.getenv("NEO4J_USERNAME", "neo4j"),
                       os.getenv("NEO4J_PASSWORD", "")))

    return DirectGraphAdapter(driver_factory=driver,
                              database=database or os.getenv("NEO4J_DATABASE", ""),
                              workspace=workspace or settings.lightrag_workspace)
