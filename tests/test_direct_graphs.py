"""The direct graph adapter keeps LightRAG's undirected edge semantics.

A pair of entities has one relation however it was written. The fake below
models a Neo4j session closely enough to see whether the adapter normalises
endpoints, uses an undirected MERGE, and deletes the one edge that exists.
"""
from __future__ import annotations

import pytest

from rag_workbench.adapters.direct.graphs import DirectGraphAdapter, canonical_pair
from rag_workbench.ports.errors import ValidationError
from rag_workbench.ports.graphs import GraphEdge, GraphNode


class FakeResult:
    def __init__(self, records):
        self._records = records

    def __aiter__(self):
        async def gen():
            for record in self._records:
                yield record
        return gen()

    async def single(self):
        return self._records[0] if self._records else None


class FakeTx:
    def __init__(self, store):
        self.store = store

    async def run(self, query, **params):
        return FakeResult(self.store.apply(query, params))


class FakeSession:
    def __init__(self, store):
        self.store = store

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def execute_write(self, fn):
        return fn(FakeTx(self.store))

    async def run(self, query, **params):
        return FakeResult(self.store.apply(query, params))


class FakeDriver:
    def __init__(self):
        self.nodes: dict[str, dict] = {}
        self.edges: dict[frozenset, dict] = {}
        self.queries: list[tuple[str, dict]] = []

    def session(self, database=None):
        return FakeSession(self)

    # ------------------------------------------------------ query handling
    def apply(self, query: str, params: dict):
        self.queries.append((query, params))
        if "MERGE (n:" in query:
            for row in params.get("nodes", []):
                stored = self.nodes.setdefault(row["entity_id"], {})
                stored.update(row.get("properties", {}))
            return []
        if "MERGE (source)" in query:
            for row in params.get("edges", []):
                key = frozenset((row["source"], row["target"]))
                stored = self.edges.setdefault(key, {})
                stored.update(row.get("properties", {}))
            return []
        if "DELETE r" in query:
            key = frozenset((params["low"], params["high"]))
            existed = key in self.edges
            self.edges.pop(key, None)
            return [{"removed": 1}] if existed else []
        if "DETACH DELETE" in query:
            existed = params["id"] in self.nodes
            self.nodes.pop(params["id"], None)
            for key in [k for k in self.edges if params["id"] in k]:
                self.edges.pop(key, None)
            return [{"removed": 1}] if existed else []
        if "CONTAINS $q" in query:
            matched = [{"id": name} for name in sorted(self.nodes)
                       if params["q"] in name]
            return matched[:params["limit"]]
        return []


@pytest.fixture()
def driver():
    return FakeDriver()


@pytest.fixture()
def adapter(driver):
    return DirectGraphAdapter(driver_factory=lambda: driver, database="neo4j",
                              workspace="lightrag")


def test_canonical_pair_is_order_independent() -> None:
    assert canonical_pair("B", "A") == canonical_pair("A", "B") == ("A", "B")


def test_upsert_nodes_merges_by_entity_id(adapter, driver) -> None:
    adapter.upsert_nodes([GraphNode("A", description="甲"), GraphNode("B")])
    adapter.upsert_nodes([GraphNode("A", description="乙")])

    assert set(driver.nodes) == {"A", "B"}
    assert driver.nodes["A"]["description"] == "乙"


def test_the_workspace_becomes_the_node_label(adapter, driver) -> None:
    adapter.upsert_nodes([GraphNode("A")])

    assert "`lightrag`" in driver.queries[-1][0]


def test_an_empty_workspace_uses_lightrag_default_label(driver) -> None:
    adapter = DirectGraphAdapter(driver_factory=lambda: driver, workspace="")

    adapter.upsert_nodes([GraphNode("A")])

    assert "`base`" in driver.queries[-1][0]


def test_upsert_edges_uses_an_undirected_merge(adapter, driver) -> None:
    adapter.upsert_nodes([GraphNode("A"), GraphNode("B")])

    adapter.upsert_edges([GraphEdge("A", "B", description="边")])

    assert "MERGE (source)-[r:DIRECTED]-(target)" in driver.queries[-1][0]


def test_both_directions_reach_one_edge(adapter, driver) -> None:
    adapter.upsert_nodes([GraphNode("A"), GraphNode("B")])

    adapter.upsert_edges([GraphEdge("A", "B", weight=1.0)])
    adapter.upsert_edges([GraphEdge("B", "A", weight=2.0)])

    assert len(driver.edges) == 1
    assert next(iter(driver.edges.values()))["weight"] == 2.0


def test_delete_edge_removes_one_edge_and_keeps_the_nodes(adapter, driver) -> None:
    adapter.upsert_nodes([GraphNode("A"), GraphNode("B")])
    adapter.upsert_edges([GraphEdge("A", "B")])

    assert adapter.delete_edge("B", "A") is True
    assert driver.edges == {}
    assert set(driver.nodes) == {"A", "B"}


def test_delete_edge_is_idempotent(adapter, driver) -> None:
    adapter.upsert_nodes([GraphNode("A"), GraphNode("B")])
    adapter.upsert_edges([GraphEdge("A", "B")])

    adapter.delete_edge("A", "B")

    assert adapter.delete_edge("A", "B") is False


def test_delete_node_detaches_its_edges(adapter, driver) -> None:
    adapter.upsert_nodes([GraphNode("A"), GraphNode("B")])
    adapter.upsert_edges([GraphEdge("A", "B")])

    assert adapter.delete_node("A") is True
    assert driver.edges == {}
    assert set(driver.nodes) == {"B"}


def test_an_entity_id_with_a_backtick_is_rejected(adapter) -> None:
    with pytest.raises(ValidationError, match="entity id"):
        adapter.upsert_nodes([GraphNode("A`B")])


def test_an_empty_entity_id_is_rejected(adapter) -> None:
    with pytest.raises(ValidationError, match="entity id"):
        adapter.upsert_nodes([GraphNode("")])


def test_direction_reports_the_side_the_edge_was_written_from() -> None:
    from rag_workbench.adapters.direct.graphs import _direction

    assert _direction({"source": "A", "target": "B"}, "A") == "out"
    assert _direction({"source": "A", "target": "B"}, "B") == "in"
    assert _direction({}, "A") == "both"


def test_search_reports_truncation_only_when_more_matched(adapter, driver) -> None:
    """`LIMIT limit + 1` is fetched so both backends agree on `truncated`."""
    adapter.upsert_nodes([GraphNode("P1"), GraphNode("P2"), GraphNode("P3")])

    page = adapter.search_page("P", limit=2)

    assert page.hits == ["P1", "P2"]
    assert page.truncated is True


def test_search_is_not_truncated_when_every_match_fits(adapter) -> None:
    adapter.upsert_nodes([GraphNode("P1"), GraphNode("P2")])

    page = adapter.search_page("P", limit=5)

    assert page.hits == ["P1", "P2"]
    assert page.truncated is False


def test_search_returns_ids_in_a_stable_order(adapter) -> None:
    """The store orders by entity_id; a repeat call must answer the same."""
    adapter.upsert_nodes([GraphNode("Zeta"), GraphNode("Alpha")])

    assert adapter.search("a") == adapter.search("a")
