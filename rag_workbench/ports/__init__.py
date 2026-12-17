"""Storage ports: the only way the service layer reaches a backend.

A caller asks for a port, never for a client. Which adapters the four ports are
bound to is decided once, in `rag_workbench.runtime`.
"""
from __future__ import annotations

from typing import Protocol, runtime_checkable

from rag_workbench.ports import errors, validate
from rag_workbench.ports.graphs import (GraphEdge, GraphNode, GraphPort,
                                        GraphSearchResult)
from rag_workbench.ports.kv import KVPort
from rag_workbench.ports.objects import ObjectInfo, ObjectPort, ObjectRef, ObjectStat
from rag_workbench.ports.vectors import VectorHit, VectorPort, VectorRow


@runtime_checkable
class StorageRuntime(Protocol):
    """The four ports, bound to one backend configuration."""

    def objects(self) -> ObjectPort:
        ...

    def vectors(self) -> VectorPort:
        ...

    def graphs(self) -> GraphPort:
        ...

    def kv(self) -> KVPort:
        ...


__all__ = [
    "errors", "validate",
    "GraphEdge", "GraphNode", "GraphPort", "GraphSearchResult",
    "KVPort",
    "ObjectInfo", "ObjectPort", "ObjectRef", "ObjectStat",
    "StorageRuntime", "VectorHit", "VectorPort", "VectorRow",
]
