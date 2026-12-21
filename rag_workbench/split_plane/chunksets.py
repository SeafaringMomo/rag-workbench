"""The intermediate chunk set: slices stored before they are indexed.

A chunk set is the standalone artifact that makes "chunk now, index later" a
real two-step flow. It lives in the chosen engine's bucket (one engine owns its
storage), under `chunksets/<doc_id>/`:

* ``chunks.md``      — readable document, one HTML-comment marker per slice;
* ``chunks.jsonl``   — the same slices for programs;
* ``text.txt``       — the exact text the chunker consumed, so indexing later
  re-chunks the same input instead of re-parsing the original;
* ``manifest.json``  — engine, unit, limits, model and counts.

Writing it never touches Milvus or LightRAG, so a document can be inspected and
downloaded before any index exists. `materialize` reads it back and continues
the ingest from there, which is also why a failed index can be retried without
re-parsing the original.
"""
from __future__ import annotations

import io
import json
import logging
import os
import zipfile
from datetime import datetime, timezone

from rag_workbench.core.object_store import get_bytes, put_bytes, remove_file
from rag_workbench.split_plane.chunking import Chunk, render_jsonl, render_markdown

logger = logging.getLogger(__name__)

SCHEMA_ID = "rag.chunkset"
SCHEMA_VERSION = "1.0"


def chunkset_keys(doc_id: str) -> dict[str, str]:
    base = f"chunksets/{doc_id}"
    return {"jsonl": f"{base}/chunks.jsonl", "markdown": f"{base}/chunks.md",
            "text": f"{base}/text.txt", "manifest": f"{base}/manifest.json",
            "prefix": f"{base}/"}


def build_manifest(*, doc_id: str, filename: str, engine: str, chunk_unit: str,
                   chunk_size: int, chunk_overlap: int, chunks: list[Chunk],
                   chars: int, embedding_model: str, bucket: str,
                   object_key: str) -> dict:
    return {
        "schema": SCHEMA_ID,
        "schema_version": SCHEMA_VERSION,
        "doc_id": doc_id,
        "filename": filename,
        "engine": engine,
        "chunk_unit": chunk_unit,
        "chunk_size": int(chunk_size),
        "chunk_overlap": int(chunk_overlap),
        "chunk_count": len(chunks),
        "chars": int(chars),
        "tokens": sum(int(chunk.tokens or 0) for chunk in chunks) or None,
        "embedding_model": embedding_model,
        "bucket": bucket,
        "object_key": object_key,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }


def save_chunkset(*, doc_id: str, chunks: list[Chunk], manifest: dict,
                  bucket: str, text: str = "") -> str:
    """Write the artifacts; returns the object-store prefix.

    `text` is the exact string the chunker consumed. Storing it is what lets a
    later index step run the engine's own chunker again without downloading and
    re-parsing the original (and without the two parses disagreeing).
    """
    keys = chunkset_keys(doc_id)
    put_bytes(render_jsonl(chunks).encode("utf-8"), keys["jsonl"],
              "application/x-ndjson", bucket)
    put_bytes(render_markdown(chunks, manifest).encode("utf-8"), keys["markdown"],
              "text/markdown; charset=utf-8", bucket)
    put_bytes(text.encode("utf-8"), keys["text"], "text/plain; charset=utf-8", bucket)
    put_bytes(json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"),
              keys["manifest"], "application/json", bucket)
    logger.info("Chunk set saved doc_id=%s chunks=%d bucket=%s",
                doc_id, len(chunks), bucket)
    return keys["prefix"]


def load_manifest(doc_id: str, bucket: str) -> dict:
    return json.loads(get_bytes(chunkset_keys(doc_id)["manifest"], bucket).decode("utf-8"))


def load_chunks(doc_id: str, bucket: str) -> list[Chunk]:
    """Read the slices back in chunk order."""
    payload = get_bytes(chunkset_keys(doc_id)["jsonl"], bucket).decode("utf-8")
    chunks = []
    for line in payload.splitlines():
        line = line.strip()
        if not line:
            continue
        item = json.loads(line)
        chunks.append(Chunk(index=int(item.get("index", len(chunks))),
                            content=item.get("content") or "",
                            tokens=item.get("tokens"),
                            page=item.get("page"),
                            section=item.get("section")))
    return chunks


def load_text(doc_id: str, bucket: str) -> str:
    """The text the chunker consumed, as stored with the chunk set."""
    return get_bytes(chunkset_keys(doc_id)["text"], bucket).decode("utf-8")


def build_zip(doc_id: str, bucket: str, filename: str = "") -> bytes:
    """The download: readable Markdown, JSONL and manifest in one archive."""
    keys = chunkset_keys(doc_id)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for key, name in ((keys["markdown"], "chunks.md"),
                          (keys["jsonl"], "chunks.jsonl"),
                          (keys["text"], "text.txt"),
                          (keys["manifest"], "manifest.json")):
            try:
                archive.writestr(name, get_bytes(key, bucket))
            except Exception as exc:
                logger.warning("Chunk set artifact missing key=%s error=%s", key, exc)
                if name in {"chunks.md", "chunks.jsonl"}:
                    raise
    return buffer.getvalue()


def remove_chunkset(doc_id: str, bucket: str) -> None:
    """Drop the artifacts; a missing set is not an error (already gone)."""
    for key in chunkset_keys(doc_id).values():
        if key.endswith("/"):
            continue
        try:
            remove_file(key, bucket)
        except Exception as exc:
            logger.debug("Chunk set removal skipped key=%s bucket=%s error=%s",
                         key, bucket, exc)
