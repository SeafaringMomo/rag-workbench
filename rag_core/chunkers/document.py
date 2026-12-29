"""Turn a parsed document into slices with the engine's own chunker.

Both planes need the same slices: the split plane produces what a user
downloads, and the control plane's legacy "chunk only" path stages what ingest
would index. The dispatch therefore lives here, in the contract layer, so
neither plane has to reach the other to chunk a document. The AI splitter, which
*is* a split-plane concern, is layered on top in `rag_split.chunking`.

Provenance (page / section) is recovered by locating each slice in the flattened
document text, so it works for both chunkers without caring which one produced
the offsets.
"""
from __future__ import annotations

from rag_core.chunkers.char import split_text
from rag_core.chunkers.token import split_lightrag
from rag_core.chunkers.units import ENGINE_LIGHTRAG
from rag_core.parsing.document_parser import chunk_provenance, document_text
from rag_core.shared.chunks import Chunk


def chunk_document(engine: str, document: dict, chunk_size: int | None = None,
                   chunk_overlap: int | None = None) -> list[Chunk]:
    """Split `document` with the fixed window chunker for `engine`.

    Empty when it has no text. LightRAG measures in tokens and the character
    chunker in characters; the caller passes the size in that engine's own unit.
    Only `lightrag` is selected by the pipeline — the character branch survives
    for a caller that names it explicitly.
    """
    unit_engine = (engine or "").strip().lower()
    text = document_text(document)
    if not text.strip():
        return []

    if unit_engine == ENGINE_LIGHTRAG:
        raw = split_lightrag(text, chunk_size, chunk_overlap)
        contents = [item["content"] for item in raw]
        tokens = [int(item.get("tokens") or 0) for item in raw]
    else:
        contents = split_text(text, chunk_size, chunk_overlap)
        tokens = [None] * len(contents)

    provenance = chunk_provenance(document, contents)
    return [Chunk(index=index, content=content, tokens=tokens[index],
                  page=(provenance[index] or {}).get("page"),
                  section=(provenance[index] or {}).get("section"))
            for index, content in enumerate(contents)]
