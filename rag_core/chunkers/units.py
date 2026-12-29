"""Which unit a chunker measures `chunk_size` in.

LightRAG chunks tokens and is the only engine this build indexes with; the
character chunker is kept for `content_hash` and for the dispatch in
`document.py`, which a legacy `native` caller can still reach. A caller that
mixed the two units would change a document's index without changing any
setting.
"""
from __future__ import annotations

ENGINE_NATIVE = "native"
ENGINE_LIGHTRAG = "lightrag"

# LightRAG rejects a chunk smaller than this at every configuration ingress.
MIN_LIGHTRAG_CHUNK_TOKENS = 64

# The AI splitter's anchor bounds (characters). An anchor shorter than the
# minimum cannot be located unambiguously; one longer than the maximum is a
# rewrite risk rather than a quote. Defined here so both the split service and
# the control plane's settings validation agree on them.
MIN_ANCHOR_CHARS = 8
MAX_ANCHOR_CHARS = 80


def chunk_unit(engine: str) -> str:
    """The unit `chunk_size` / `chunk_overlap` are measured in for `engine`."""
    return "token" if (engine or "").strip().lower() == ENGINE_LIGHTRAG else "char"
