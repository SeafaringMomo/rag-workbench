"""The key-value port.

LightRAG keeps its document and chunk KV locally (JSON files under its working
directory) and rag-store exposes no KV surface, so this port has one
implementation rather than two. It exists so the strategy layer does not reach
for `data/lightrag/` directly and so a future backend can be swapped in.
"""
from __future__ import annotations

from typing import Iterator, Protocol, runtime_checkable


@runtime_checkable
class KVPort(Protocol):
    """Namespace-scoped key-value storage."""

    def get(self, namespace: str, key: str) -> dict | None:
        ...

    def put(self, namespace: str, key: str, value: dict) -> None:
        ...

    def delete(self, namespace: str, key: str) -> None:
        ...

    def iter(self, namespace: str) -> Iterator[tuple[str, dict]]:
        ...
