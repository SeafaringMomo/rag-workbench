"""LightRAG's own token chunker, its tokenizer and its offline cache.

The split plane downloads what the ingest path indexes, so this calls LightRAG
itself — same ``TiktokenTokenizer``, same limits, same pre-chunk normalisation.
A re-implementation (regex, jieba, a second tiktoken setup) would drift and make
the download a different document from the index.
"""
from __future__ import annotations

import logging
import os

from rag_core.config import settings
from rag_core import lightrag_runtime
from rag_core.paths import TIKTOKEN_CACHE_DIR
from rag_core.chunkers.units import MIN_LIGHTRAG_CHUNK_TOKENS  # noqa: F401 - re-exported

logger = logging.getLogger(__name__)

_tokenizer = None


def use_vendored_tokenizer_cache() -> str | None:
    """Point tiktoken at the encodings checked into this repository.

    `TiktokenTokenizer` loads `o200k_base` from OpenAI's blob storage on first
    use, so a machine without egress to `openaipublic.blob.core.windows.net`
    cannot chunk at all. `rag_core/vendor/tiktoken/` holds the file under
    tiktoken's own cache key, so a copy of this folder works offline.

    An explicit `TIKTOKEN_CACHE_DIR` / `DATA_GYM_CACHE_DIR` wins: an operator
    who configured tiktoken's cache meant it. LightRAG's own
    `~/.tiktoken_cache` adoption is left alone -- it only acts when nothing is
    configured, so it also loses to an explicit value.

    Returns the directory adopted, or None when one was already configured.
    """
    if (os.environ.get("TIKTOKEN_CACHE_DIR")
            or os.environ.get("DATA_GYM_CACHE_DIR")):
        return None
    if not TIKTOKEN_CACHE_DIR.is_dir():
        return None
    os.environ["TIKTOKEN_CACHE_DIR"] = str(TIKTOKEN_CACHE_DIR)
    logger.info("tiktoken cache: %s", TIKTOKEN_CACHE_DIR)
    return str(TIKTOKEN_CACHE_DIR)


def lightrag_tokenizer():
    """The tokenizer LightRAG itself constructs by default, cached.

    Loading a tiktoken encoding is not free and the encoding is immutable, so
    one instance serves every chunk-only request in the process.
    """
    global _tokenizer
    if _tokenizer is None:
        lightrag_runtime.ensure_importable()
        use_vendored_tokenizer_cache()
        from lightrag.utils import TiktokenTokenizer
        _tokenizer = TiktokenTokenizer()
    return _tokenizer


def lightrag_text(text: str) -> str:
    """The text LightRAG actually chunks for a raw insert.

    LightRAG strips control characters and outer whitespace at enqueue before
    its chunker runs; chunking a differently-normalised string would shift or
    merge slices, so the download would stop matching the index.
    """
    lightrag_runtime.ensure_importable()
    try:
        from lightrag.utils import strip_control_characters
    except ImportError:
        return text.strip()
    return strip_control_characters(text).strip()


def require_lightrag_chunker() -> None:
    """Fail early when the token chunker is needed but LightRAG is absent."""
    try:
        lightrag_runtime.ensure_importable()
    except lightrag_runtime.LightRAGRuntimeError as exc:
        raise ValueError(
            "LightRAG is not available; clone its checkout under the project "
            "root or install the `lightrag-hku` package") from exc


def split_lightrag(text: str, chunk_size: int | None = None,
                   chunk_overlap: int | None = None) -> list[dict]:
    """LightRAG's fixed-token slices: `[{content, tokens, order}, ...]`.

    The limits are **tokens**, not characters. They come from the request or
    fall back to the workbench's LightRAG token settings.
    """
    require_lightrag_chunker()
    size = int(settings.lightrag_chunk_token_size if chunk_size is None else chunk_size)
    overlap = int(settings.lightrag_chunk_overlap_token_size
                  if chunk_overlap is None else chunk_overlap)
    if size < MIN_LIGHTRAG_CHUNK_TOKENS or size > 20000:
        raise ValueError(
            f"chunk_size must be between {MIN_LIGHTRAG_CHUNK_TOKENS} and 20000 tokens")
    if overlap < 0 or overlap >= size:
        raise ValueError("chunk_overlap must be non-negative and smaller than chunk_size")
    lightrag_runtime.ensure_importable()
    from lightrag.chunker.token_size import chunking_by_fixed_token
    return chunking_by_fixed_token(
        lightrag_tokenizer(), lightrag_text(text), size,
        chunk_overlap_token_size=overlap, _emit_source_span=True)
