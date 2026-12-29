"""The slice format the two planes hand to each other.

A chunk set is an agreed artifact: the split plane writes
`chunks.jsonl` / `chunks.md`, the ingest plane reads them, and a user downloads
them. The type and its two renderers are the contract, so they live below both
planes rather than in either one -- a shared format imported from the splitter
would make the ingest side depend on the splitter.

`Chunk` does not know which chunker made it. A character chunker and a token
chunker both produce these fields; `chunkers.units.chunk_unit(engine)` says which unit
`tokens` is in.
"""
from __future__ import annotations

import json
from dataclasses import dataclass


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
    # LightRAG's own slice identifiers, filled when the set is written so the
    # download uses the same names the index does. A citation that names a chunk
    # by `id` has to resolve in both places, and `full_doc_id` is what the
    # graph's `source_id` values point at. `None` means "not assigned yet": the
    # chunker produces slices before a document id exists.
    chunk_id: str | None = None
    order_index: int | None = None
    file_path: str | None = None
    full_doc_id: str | None = None

    def as_dict(self) -> dict:
        item = {"index": self.index, "content": self.content,
                "tokens": self.tokens, "page": self.page,
                "section": self.section}
        if self.chunk_id is not None:
            item["id"] = self.chunk_id
        if self.order_index is not None:
            item["chunk_order_index"] = self.order_index
        if self.file_path is not None:
            item["file_path"] = self.file_path
        if self.full_doc_id is not None:
            item["full_doc_id"] = self.full_doc_id
        if self.start is not None:
            item["start"] = self.start
        if self.end is not None:
            item["end"] = self.end
        return item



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
