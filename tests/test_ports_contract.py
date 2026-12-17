"""The ports are protocols, and their data classes are the shared subset.

A field added to `VectorRow` beyond what rag-store declares would be accepted
by the direct runtime and dropped by the store runtime -- a difference that only
shows up after a backend switch. The exact-set assertion is what prevents that.
"""
from __future__ import annotations

import dataclasses

import pytest

from rag_workbench.ports import StorageRuntime
from rag_workbench.ports.graphs import GraphEdge, GraphNode, GraphPort
from rag_workbench.ports.kv import KVPort
from rag_workbench.ports.objects import ObjectInfo, ObjectPort, ObjectRef, ObjectStat
from rag_workbench.ports.vectors import VectorHit, VectorPort, VectorRow


def test_every_port_is_a_runtime_checkable_protocol() -> None:
    for port in (ObjectPort, VectorPort, GraphPort, KVPort, StorageRuntime):
        assert getattr(port, "_is_protocol", False), port


def test_vector_row_carries_only_the_shared_columns() -> None:
    names = {f.name for f in dataclasses.fields(VectorRow)}

    # The rag-store collection schema; anything else would be dropped there.
    assert names == {"content", "vector", "page", "section", "title", "url",
                     "doc_name", "embedding_model", "metadata"}


def test_vector_hit_carries_both_score_directions() -> None:
    names = {f.name for f in dataclasses.fields(VectorHit)}

    assert {"score", "distance"} <= names


def test_a_read_back_hit_may_not_have_a_distance() -> None:
    hit = VectorHit(chunk_id="d1-0", document_id="d1", content="x", score=0.0)

    assert hit.distance is None


def test_a_vector_row_is_immutable() -> None:
    row = VectorRow(content="x", vector=[0.1])

    with pytest.raises(dataclasses.FrozenInstanceError):
        row.content = "y"


def test_graph_edge_carries_the_lightrag_properties() -> None:
    names = {f.name for f in dataclasses.fields(GraphEdge)}

    assert {"source", "target", "description", "keywords", "weight",
            "source_id", "extra"} <= names


def test_graph_port_exposes_delete_edge() -> None:
    """The store added DELETE /v1/graph/edges; neither runtime may omit it."""
    assert hasattr(GraphPort, "delete_edge")


def test_vector_port_accepts_a_radius() -> None:
    import inspect

    signature = inspect.signature(VectorPort.search)

    assert "radius" in signature.parameters
    assert signature.parameters["radius"].default is None


def test_the_object_ports_pass_a_bucket_and_key_together() -> None:
    ref = ObjectRef(bucket="b1", key="documents/d1/a.md")

    assert (ref.bucket, ref.key) == ("b1", "documents/d1/a.md")


def test_object_dataclasses_are_immutable() -> None:
    with pytest.raises(dataclasses.FrozenInstanceError):
        ObjectStat(bucket="b", key="k", size=1).size = 2
    with pytest.raises(dataclasses.FrozenInstanceError):
        ObjectInfo(key="k").key = "other"
    with pytest.raises(dataclasses.FrozenInstanceError):
        GraphNode(entity_id="A").entity_id = "B"
