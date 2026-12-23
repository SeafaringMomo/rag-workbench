"""Split one unified document with either engine's chunker.

Both the ingest path and the standalone "chunk only" mode go through here, so
the slices a user downloads are exactly the slices the chosen engine would
index. The chunkers themselves live below both planes in `rag_core.chunkers`:

* ``native`` — the workbench character chunker (`rag_core.chunkers.char`);
* ``lightrag`` — LightRAG's own token chunker (`rag_core.chunkers.token`).

Provenance (page / section) is recovered by locating each slice in the
flattened document text, so it works for both chunkers without caring which
one produced the offsets.
"""
from __future__ import annotations

from rag_core.chunkers.char import split_text
from rag_core.chunkers.token import (  # noqa: F401 - re-exported for callers
    lightrag_text, lightrag_tokenizer, require_lightrag_chunker, split_lightrag,
    use_vendored_tokenizer_cache)
from rag_core.chunkers.units import (ENGINE_LIGHTRAG, ENGINE_NATIVE,  # noqa: F401 - re-exported
                                     MIN_LIGHTRAG_CHUNK_TOKENS, chunk_unit)
from rag_core.parsing.document_parser import chunk_provenance, document_text
from rag_core.shared.chunks import (Chunk, parse_markdown,  # noqa: F401
                                    render_jsonl, render_markdown)


def chunk_document(engine: str, document: dict, chunk_size: int | None = None,
                   chunk_overlap: int | None = None, *,
                   method: str = "fixed", ai_options: dict | None = None,
                   progress=None) -> list[Chunk]:
    """Split `document`; empty when it has no text.

    `method` selects the splitter:

    * ``fixed`` — the engine's own window chunker (LightRAG's token chunker, or
      the workbench character chunker for historical `native` calls);
    * ``ai``    — boundary anchors proposed by an LLM, slices cut from the
      original text (see `split_plane.ai_chunking`).

    `ai` always measures in characters, so it only applies to the LightRAG
    engine path in practice; the parameter is still validated against `engine`
    so a caller cannot silently get a different unit.
    """
    unit_engine = (engine or "").strip().lower()
    text = document_text(document)
    if not text.strip():
        return []

    if (method or "fixed").strip().lower() == "ai":
        from rag_workbench.split_plane import ai_chunking
        return ai_chunking.chunk_semantic(
            document, text=text, options=ai_options, progress=progress,
            fallback_engine=unit_engine)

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


# --------------------------------------------------------------- rendering
