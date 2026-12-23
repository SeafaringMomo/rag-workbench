"""The workbench character chunker.

A window chunker measured in characters, with the same boundary preference and
overlap every native ingest has always used. Both the split plane and the
vector writer reach it here so the downloaded slices are the indexed slices.
"""
from __future__ import annotations

import hashlib
import re

from rag_core.config import settings


def split_text(text: str, chunk_size: int | None = None,
               chunk_overlap: int | None = None) -> list[str]:
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if not text:
        return []
    size = chunk_size if chunk_size is not None else settings.chunk_size
    requested_overlap = chunk_overlap if chunk_overlap is not None else settings.chunk_overlap
    if size < 100 or size > 20000:
        raise ValueError("chunk_size must be between 100 and 20000 characters")
    if requested_overlap < 0 or requested_overlap >= size:
        raise ValueError("chunk_overlap must be non-negative and smaller than chunk_size")
    overlap = min(requested_overlap, size // 2)
    chunks, start = [], 0
    while start < len(text):
        end = min(len(text), start + size)
        if end < len(text):
            boundary = max(text.rfind("\n", start, end), text.rfind("。", start, end), text.rfind(" ", start, end))
            if boundary > start + size // 2:
                end = boundary + 1
        chunks.append(text[start:end].strip())
        if end >= len(text):
            break
        start = max(start + 1, end - overlap)
    return [c for c in chunks if c]


def content_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
