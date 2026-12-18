"""Split one unified document with either engine's chunker.

Both the ingest path and the standalone "chunk only" mode go through here, so
the slices a user downloads are exactly the slices the chosen engine would
index:

* ``native`` — the workbench character chunker (``embedding.split_text``);
* ``lightrag`` — LightRAG's own token chunker, called with the same
  ``TiktokenTokenizer`` and the same limits LightRAG's pipeline applies. A
  re-implementation (regex, jieba, a second tiktoken setup) would drift and
  make the download a different document from the index.

Provenance (page / section) is recovered by locating each slice in the
flattened document text, so it works for both chunkers without caring which
one produced the offsets.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass

from rag_workbench.config import settings
from rag_workbench.parsing.document_parser import chunk_provenance, document_text
from rag_workbench.paths import TIKTOKEN_CACHE_DIR
from rag_workbench.services import lightrag_runtime
from rag_workbench.services.embedding import split_text

logger = logging.getLogger(__name__)

ENGINE_NATIVE = "native"
ENGINE_LIGHTRAG = "lightrag"

# LightRAG rejects a chunk smaller than this at every configuration ingress.
MIN_LIGHTRAG_CHUNK_TOKENS = 64

_tokenizer = None


@dataclass(frozen=True)
class Chunk:
    """One slice: the text plus what a citation and the UI need about it."""

    index: int
    content: str
    tokens: int | None = None
    page: int | None = None
    section: str | None = None
    # Character offsets into the document text. The fixed chunker may leave
    # them unset; semantic chunking always fills them, because its boundaries
    # are character positions and the slice body is cut from the original.
    start: int | None = None
    end: int | None = None

    def as_dict(self) -> dict:
        item = {"index": self.index, "content": self.content,
                "tokens": self.tokens, "page": self.page,
                "section": self.section}
        if self.start is not None:
            item["start"] = self.start
        if self.end is not None:
            item["end"] = self.end
        return item


def chunk_unit(engine: str) -> str:
    """The unit `chunk_size` / `chunk_overlap` are measured in for `engine`."""
    return "token" if (engine or "").strip().lower() == ENGINE_LIGHTRAG else "char"


def use_vendored_tokenizer_cache() -> str | None:
    """Point tiktoken at the encodings checked into this repository.

    `TiktokenTokenizer` loads `o200k_base` from OpenAI's blob storage on first
    use, so a machine without egress to `openaipublic.blob.core.windows.net`
    cannot chunk at all. `rag_workbench/vendor/tiktoken/` holds the file under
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


def chunk_document(engine: str, document: dict, chunk_size: int | None = None,
                   chunk_overlap: int | None = None, *,
                   method: str = "fixed", ai_options: dict | None = None,
                   progress=None) -> list[Chunk]:
    """Split `document`; empty when it has no text.

    `method` selects the splitter:

    * ``fixed`` — the engine's own window chunker (LightRAG's token chunker, or
      the workbench character chunker for historical `native` calls);
    * ``ai``    — boundary anchors proposed by an LLM, slices cut from the
      original text (see `rag_workbench.services.ai_chunking`).

    `ai` always measures in characters, so it only applies to the LightRAG
    engine path in practice; the parameter is still validated against `engine`
    so a caller cannot silently get a different unit.
    """
    unit_engine = (engine or "").strip().lower()
    text = document_text(document)
    if not text.strip():
        return []

    if (method or "fixed").strip().lower() == "ai":
        from rag_workbench.services import ai_chunking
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
def render_markdown(chunks: list[Chunk], manifest: dict) -> str:
    """A readable document whose slice boundaries survive a round trip.

    Each slice is preceded by an HTML comment holding its metadata: an editor
    shows the body without noise, and `parse_markdown` recovers the exact
    slices. The comment is the only structural marker, so a slice containing
    Markdown headings or horizontal rules cannot confuse the parser.
    """
    lines = [f"# {manifest.get('filename') or 'chunks'}", ""]
    summary = (f"引擎 {manifest.get('engine', '')} · "
               f"{manifest.get('chunk_size')} / {manifest.get('chunk_overlap')} "
               f"{'token' if manifest.get('chunk_unit') == 'token' else '字符'} · "
               f"{len(chunks)} 片 · {manifest.get('chars', 0)} 字符")
    lines += [f"> {summary}", ""]
    for chunk in chunks:
        lines.append(chunk_marker(chunk))
        lines.append(chunk.content)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def chunk_marker(chunk: Chunk) -> str:
    parts = [f"index={chunk.index}"]
    if chunk.tokens:
        parts.append(f"tokens={chunk.tokens}")
    if chunk.page is not None:
        parts.append(f"page={chunk.page}")
    if chunk.section:
        parts.append("section=" + json.dumps(chunk.section, ensure_ascii=False))
    return f"<!-- chunk {' '.join(parts)} -->"


_MARKER = "<!-- chunk "
_ATTRIBUTE = '([a-z_]+)=("(?:[^"\\\\]|\\\\.)*"|\\S+)'


def parse_markdown(markdown: str) -> list[dict]:
    """Recover slices from `render_markdown` output.

    Used by the round-trip test and by anyone feeding the readable document
    back into a tool: the HTML comments are the machine contract.
    """
    import re
    pattern = re.compile(rf"{re.escape(_MARKER)}(.*?)-->")
    chunks: list[dict] = []
    matches = list(pattern.finditer(markdown))
    for position, match in enumerate(matches):
        attributes = dict(re.findall(_ATTRIBUTE, match.group(1)))
        body_start = match.end()
        body_end = matches[position + 1].start() if position + 1 < len(matches) else len(markdown)
        content = markdown[body_start:body_end].strip("\n")
        chunk = {"index": int(attributes.get("index", position)),
                 "content": content,
                 "tokens": int(attributes["tokens"]) if "tokens" in attributes else None,
                 "page": int(attributes["page"]) if "page" in attributes else None,
                 "section": (json.loads(attributes["section"])
                             if "section" in attributes else None)}
        chunks.append(chunk)
    return chunks


def render_jsonl(chunks: list[Chunk]) -> str:
    return "".join(json.dumps(chunk.as_dict(), ensure_ascii=False) + "\n"
                   for chunk in chunks)
