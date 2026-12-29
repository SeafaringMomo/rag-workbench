"""Split one unified document with either engine's chunker.

Both the split page and the control plane's legacy "chunk only" path go through
the same fixed splitter, so the slices a user downloads are exactly the slices
the chosen engine would index. The splitters themselves live below both planes
in `rag_core.chunkers`:

* ``lightrag`` — LightRAG's own token chunker (`rag_core.chunkers.token`), the
  only engine this build indexes with. The workbench character chunker
  (`rag_core.chunkers.char`) is kept for `content_hash` and for
  `rag_core.chunkers.document`'s dispatch, but no engine selects it.

The fixed dispatch is `rag_core.chunkers.document.chunk_document`; this module
re-exports it and adds the AI method, which is a split-plane concern (it asks a
model for anchors).
"""
from __future__ import annotations

from rag_core.chunkers.char import split_text
from rag_core.chunkers.document import chunk_document as _chunk_fixed
from rag_core.chunkers.token import (  # noqa: F401 - re-exported for callers
    lightrag_text, lightrag_tokenizer, require_lightrag_chunker, split_lightrag,
    use_vendored_tokenizer_cache)
from rag_core.chunkers.units import (ENGINE_LIGHTRAG, ENGINE_NATIVE,  # noqa: F401 - re-exported
                                     MAX_ANCHOR_CHARS, MIN_ANCHOR_CHARS,
                                     MIN_LIGHTRAG_CHUNK_TOKENS, chunk_unit)
from rag_core.shared.chunks import (Chunk, parse_markdown,  # noqa: F401
                                    render_jsonl, render_markdown)


def chunk_document(engine: str, document: dict, chunk_size: int | None = None,
                   chunk_overlap: int | None = None, *,
                   method: str = "fixed", ai_options: dict | None = None,
                   progress=None) -> list[Chunk]:
    """Split `document`; empty when it has no text.

    `method` selects the splitter:

    * ``fixed`` — LightRAG's token window chunker;
    * ``ai``    — boundary anchors proposed by an LLM, slices cut from the
      original text (see `rag_split.ai_chunking`).

    `ai` always measures in characters, so it only applies to the LightRAG
    engine path in practice; the parameter is still validated against `engine`
    so a caller cannot silently get a different unit.
    """
    if (method or "fixed").strip().lower() == "ai":
        from rag_split import ai_chunking
        from rag_core.parsing.document_parser import document_text
        text = document_text(document)
        return ai_chunking.chunk_semantic(
            document, text=text, options=ai_options, progress=progress,
            fallback_engine=(engine or "").strip().lower())
    return _chunk_fixed(engine, document, chunk_size, chunk_overlap)
