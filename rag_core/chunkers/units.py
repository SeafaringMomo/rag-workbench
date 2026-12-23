"""Which unit each engine measures `chunk_size` in.

The native collection chunks characters; LightRAG chunks tokens. A caller that
mixed them would change a document's index without changing any setting.
"""
from __future__ import annotations

ENGINE_NATIVE = "native"
ENGINE_LIGHTRAG = "lightrag"

# LightRAG rejects a chunk smaller than this at every configuration ingress.
MIN_LIGHTRAG_CHUNK_TOKENS = 64


def chunk_unit(engine: str) -> str:
    """The unit `chunk_size` / `chunk_overlap` are measured in for `engine`."""
    return "token" if (engine or "").strip().lower() == ENGINE_LIGHTRAG else "char"
