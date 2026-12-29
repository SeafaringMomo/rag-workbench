"""Local staging area: the chunk set lives on disk before it is indexed.

Splitting is a step of its own and must not depend on any database: a chunk set
is written under ``data/staging/<doc_id>/`` and indexing later reads it from
there. That keeps "split now, index later" usable while Milvus, Neo4j or the
MCP gateway are down, and it is the only copy that has to exist for the
download and the QA generation to work.

Layout::

    data/staging/<doc_id>/
        source.<ext>        the uploaded original
        chunks.jsonl        slices for programs
        chunks.md           readable slices, one HTML-comment marker each
        text.txt            the exact text the chunker consumed
        manifest.json       chunker, limits, model, counts, provenance
        qa/                 generated question/answer pairs (optional)
        parse/              MinerU raw bundle (optional)

``chunksets`` owns MinIO; this module owns the local copy. They deliberately
share the artifact schema so a chunk set can be moved between them.
"""
from __future__ import annotations

import contextlib
import contextvars

import json
import logging
import os
import shutil
import zipfile
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from rag_core.config import settings
from rag_core.shared.chunks import Chunk, render_jsonl, render_markdown

logger = logging.getLogger(__name__)

SCHEMA_ID = "rag.chunkset"
# 1.2 adds `artifacts.json`, the per-artifact hashes the ingest side verifies.
SCHEMA_VERSION = "1.2"
ARTIFACTS_SCHEMA = "rag.chunkset.artifacts"

ARTIFACTS = ("chunks.jsonl", "chunks.md", "text.txt", "manifest.json")


class StagingError(RuntimeError):
    """The staged document is missing or unreadable."""


# ------------------------------------------------------------------- paths
def staging_root() -> Path:
    """The staging root for this thread, or the configured one.

    A job body captures its root when it is submitted (`bind_root`) and runs
    with it. Without that a job that outlives its submitter resolves whatever
    `settings` says *now*: a test that patches the root and returns would have
    its pool thread write into the deployment's real `data/staging`, and a
    settings change mid-job would split one document across two roots.
    """
    bound = _ROOT.get()
    return Path(bound) if bound else Path(settings.staging_dir)


_ROOT = contextvars.ContextVar("staging_root", default="")


@contextlib.contextmanager
def bind_root(root: str):
    """Run this block against `root`, whatever `settings` says meanwhile."""
    token = _ROOT.set(str(root))
    try:
        yield
    finally:
        _ROOT.reset(token)


def document_dir(doc_id: str) -> Path:
    # A doc_id is a uuid hex from the ingest path; reject anything that could
    # escape the staging root if a caller ever passes a hand-made value.
    if not doc_id or "/" in doc_id or "\\" in doc_id or doc_id in {".", ".."}:
        raise StagingError(f"invalid document id {doc_id!r}")
    return staging_root() / doc_id


def document_key(doc_id: str) -> str:
    """The path relative to the staging root, recorded on the document row."""
    return doc_id


def ensure_document_dir(doc_id: str) -> Path:
    path = document_dir(doc_id)
    path.mkdir(parents=True, exist_ok=True)
    return path


# ------------------------------------------------------------------ writing
def save_source(doc_id: str, filename: str, payload: bytes) -> Path:
    directory = ensure_document_dir(doc_id)
    suffix = os.path.splitext(filename)[1].lower() or ".bin"
    target = directory / f"source{suffix}"
    target.write_bytes(payload)
    return target


def source_path(doc_id: str) -> Path | None:
    """The staged original, whatever extension it was stored under."""
    directory = document_dir(doc_id)
    if not directory.is_dir():
        return None
    for entry in sorted(directory.glob("source.*")):
        if entry.is_file():
            return entry
    return None


def build_manifest(*, doc_id: str, filename: str, chunker: str, chunk_unit: str,
                   chunk_size: int, chunk_overlap: int, chunks: list[Chunk],
                   chars: int, embedding_model: str = "", engine: str = "lightrag",
                   parse_engine: str = "", extra: dict | None = None) -> dict:
    manifest = {
        "schema": SCHEMA_ID,
        "schema_version": SCHEMA_VERSION,
        "doc_id": doc_id,
        "filename": filename,
        "engine": engine,
        "chunker": chunker,
        "chunk_unit": chunk_unit,
        "chunk_size": int(chunk_size),
        "chunk_overlap": int(chunk_overlap),
        "chunk_count": len(chunks),
        "chars": int(chars),
        "tokens": sum(int(chunk.tokens or 0) for chunk in chunks) or None,
        "embedding_model": embedding_model,
        "parse_engine": parse_engine,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    if extra:
        manifest.update({key: value for key, value in extra.items()
                         if key not in manifest})
    return manifest


def name_chunks(doc_id: str, chunks: list[Chunk], manifest: dict) -> list[Chunk]:
    """Give each slice the identifiers a LightRAG export of it would carry.

    `id` / `chunk_order_index` / `file_path` / `full_doc_id` are LightRAG's own
    names for a slice. A download that omits them cannot be diffed against an
    export from that tool, and a citation naming a chunk has no id to resolve
    against. They are assigned here, at write time, because only here are the
    document id and the original filename both known — the chunkers produce
    slices before either exists.

    The id shape matches LightRAG's: `<full_doc_id>-chunk-<index, 3 digits>`.
    """
    filename = manifest.get("filename") or ""
    named: list[Chunk] = []
    for chunk in chunks:
        # `index` is authoritative; a set written before this existed keeps the
        # order it already had rather than being renumbered.
        order = chunk.index if chunk.order_index is None else chunk.order_index
        named.append(replace(
            chunk,
            chunk_id=chunk.chunk_id or f"{doc_id}-chunk-{order:03d}",
            order_index=order,
            file_path=chunk.file_path if chunk.file_path is not None else filename,
            full_doc_id=chunk.full_doc_id or doc_id))
    return named


def save_chunkset(*, doc_id: str, chunks: list[Chunk], manifest: dict,
                  text: str = "") -> str:
    """Write the slice artifacts; returns the staging key recorded on the row."""
    directory = ensure_document_dir(doc_id)
    chunks = name_chunks(doc_id, chunks, manifest)
    (directory / "chunks.jsonl").write_text(render_jsonl(chunks), encoding="utf-8")
    (directory / "chunks.md").write_text(render_markdown(chunks, manifest),
                                         encoding="utf-8")
    (directory / "text.txt").write_text(text, encoding="utf-8")
    (directory / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    # Hashes are written here, at staging time, not computed on download: the
    # manifest cannot hash itself, so the digests live in a file of their own,
    # and the ingest side checks the bytes it received against what was written.
    _write_artifacts(doc_id, directory)
    logger.info("Staged chunk set doc_id=%s chunks=%d dir=%s",
                doc_id, len(chunks), directory)
    return document_key(doc_id)


def _write_artifacts(doc_id: str, directory: Path) -> None:
    import hashlib

    entries = {}
    for name in ARTIFACTS:
        path = directory / name
        if not path.is_file():
            continue
        payload = path.read_bytes()
        entries[name] = {"sha256": hashlib.sha256(payload).hexdigest(),
                         "bytes": len(payload)}
    (directory / "artifacts.json").write_text(
        json.dumps({"schema": ARTIFACTS_SCHEMA, "schema_version": "1.0",
                    "doc_id": doc_id, "artifacts": entries},
                   ensure_ascii=False, indent=2), encoding="utf-8")


# ------------------------------------------------------------------ reading
def load_manifest(doc_id: str) -> dict:
    path = document_dir(doc_id) / "manifest.json"
    if not path.is_file():
        raise StagingError(f"no staged chunk set for {doc_id}")
    return json.loads(path.read_text(encoding="utf-8"))


def load_chunks(doc_id: str) -> list[Chunk]:
    path = document_dir(doc_id) / "chunks.jsonl"
    if not path.is_file():
        raise StagingError(f"no staged chunk set for {doc_id}")
    chunks: list[Chunk] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        item = json.loads(line)
        chunks.append(Chunk(index=int(item.get("index", len(chunks))),
                            content=item.get("content") or "",
                            tokens=item.get("tokens"),
                            page=item.get("page"),
                            section=item.get("section"),
                            start=item.get("start"),
                            end=item.get("end")))
    return chunks


def load_text(doc_id: str) -> str:
    path = document_dir(doc_id) / "text.txt"
    if not path.is_file():
        raise StagingError(f"no staged chunk set for {doc_id}")
    return path.read_text(encoding="utf-8")


def has_chunkset(doc_id: str) -> bool:
    directory = document_dir(doc_id)
    return all((directory / name).is_file() for name in ARTIFACTS)


# -------------------------------------------------------------- downloads
def read_artifact(doc_id: str, name: str) -> bytes:
    path = document_dir(doc_id) / name
    if not path.is_file():
        raise StagingError(f"{name} is not staged for {doc_id}")
    return path.read_bytes()


def build_zip(doc_id: str, filename: str = "") -> bytes:
    """The download: readable Markdown, JSONL, the chunker input and manifest."""
    import io

    directory = document_dir(doc_id)
    if not directory.is_dir():
        raise StagingError(f"no staged chunk set for {doc_id}")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name in ARTIFACTS:
            path = directory / name
            if path.is_file():
                archive.write(path, arcname=name)
        # Include the original when it is staged, so the archive is self-contained.
        original = source_path(doc_id)
        if original is not None:
            archive.write(original, arcname=f"source{original.suffix}")
        parse = directory / "parse" / "parse.zip"
        if parse.is_file():
            archive.write(parse, arcname="parse.zip")
    return buffer.getvalue()


def build_handoff_zip(doc_id: str) -> bytes:
    """The package `rag-split` hands to `rag-ingest`.

    As `build_zip`, plus `artifacts.json`: the ingest side can only verify what
    it receives against a digest written before transfer, and the digest must not
    live in a file it also covers.
    """
    import io

    directory = document_dir(doc_id)
    if not directory.is_dir():
        raise StagingError(f"no staged chunk set for {doc_id}")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name in ARTIFACTS + ("artifacts.json",):
            path = directory / name
            if path.is_file():
                archive.write(path, arcname=name)
        original = source_path(doc_id)
        if original is not None:
            archive.write(original, arcname=f"source{original.suffix}")
        parse = directory / "parse" / "parse.zip"
        if parse.is_file():
            archive.write(parse, arcname="parse.zip")
    return buffer.getvalue()


def build_parse_zip(doc_id: str) -> bytes:
    path = document_dir(doc_id) / "parse" / "parse.zip"
    if not path.is_file():
        raise StagingError(f"no MinerU parse bundle staged for {doc_id}")
    return path.read_bytes()


# ------------------------------------------------------------------ MinerU
def parse_dir(doc_id: str) -> Path:
    return ensure_document_dir(doc_id) / "parse"


def save_parse_bundle(doc_id: str, *, markdown: str, content_list: list[dict],
                      images: dict[str, bytes] | None = None,
                      middle_json: str = "", model_output: str = "") -> Path:
    """Store MinerU's raw output so the user can download and inspect it.

    The bundle is a convenience, never an input: indexing reads the chunk set.

    `middle_json` and `model_output` are the layout/model JSON that MinerU's own
    UI exports. They are written only when the service returned them, and they
    are what makes this download comparable to that UI's export — without them
    the same document downloaded here was visibly smaller.
    """
    directory = parse_dir(doc_id)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "markdown.md").write_text(markdown or "", encoding="utf-8")
    (directory / "content_list.json").write_text(
        json.dumps(content_list or [], ensure_ascii=False, indent=2), encoding="utf-8")
    extras: list[tuple[Path, str]] = []
    for name, payload in (("middle.json", middle_json),
                          ("model_output.json", model_output)):
        if not payload:
            continue
        target = directory / name
        target.write_text(payload, encoding="utf-8")
        extras.append((target, name))
    for name, payload in (images or {}).items():
        image_dir = directory / "images"
        image_dir.mkdir(exist_ok=True)
        (image_dir / os.path.basename(name)).write_bytes(payload)
    bundle = directory / "parse.zip"
    with zipfile.ZipFile(bundle, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.write(directory / "markdown.md", arcname="markdown.md")
        archive.write(directory / "content_list.json", arcname="content_list.json")
        for target, arcname in extras:
            archive.write(target, arcname=arcname)
        for image in sorted((directory / "images").glob("*")) if (directory / "images").is_dir() else []:
            archive.write(image, arcname=f"images/{image.name}")
    return bundle


# ----------------------------------------------------------------- removal
def remove_document(doc_id: str) -> None:
    """Drop the staged copy; a missing directory is not an error."""
    try:
        directory = document_dir(doc_id)
    except StagingError:
        return
    if directory.is_dir():
        shutil.rmtree(directory, ignore_errors=True)
        logger.info("Staging removed doc_id=%s", doc_id)


def usage() -> dict:
    """Disk footprint of the staging area, for the overview page."""
    root = staging_root()
    if not root.is_dir():
        return {"path": str(root), "documents": 0, "bytes": 0}
    documents = 0
    total = 0
    for entry in root.iterdir():
        if entry.is_dir():
            documents += 1
            for path in entry.rglob("*"):
                if path.is_file():
                    total += path.stat().st_size
    return {"path": str(root), "documents": documents, "bytes": total}
