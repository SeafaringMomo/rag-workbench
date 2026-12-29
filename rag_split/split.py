"""The split step: parse a document, slice it, stage it.

Splitting is deliberately independent of every database. A document arrives as
bytes, is parsed (locally or by MinerU), sliced by the chosen chunker, and
written under ``data/staging/<doc_id>/``. Nothing here reaches Milvus, Neo4j,
MinIO or the MCP gateway, so the split page works while the gateway is down and
an operator can inspect the slices before paying for index time.

Indexing is a separate service (the ingest plane) that reads the
staged chunk set; it never re-parses the original.
"""
from __future__ import annotations

import logging
import os
import uuid
from datetime import datetime, timezone

from rag_core.config import settings
from rag_core.chunkers.char import content_hash
from rag_core.shared.settings import RunSettings, resolve
from rag_core.usage_store import (add_job_item, connection, record_job_step,
                                        update_job, update_job_item)
from rag_split import ai_chunking, chunking, qa
from rag_core.shared import staging

logger = logging.getLogger(__name__)

SPLITTER_FIXED = "fixed"
SPLITTER_AI = "ai"
SPLITTERS = (SPLITTER_FIXED, SPLITTER_AI)

DEFAULT_LIGHTRAG_UNIT = "token"


class SplitError(ValueError):
    """The request cannot be split as asked (bad limits, bad file, bad options)."""


def validate_limits(*, chunker: str, chunk_size: int, chunk_overlap: int) -> None:
    """Reject limits before a byte is read from the upload.

    The fixed chunker's limits are tokens and obey LightRAG's floor; the AI
    chunker's are character caps with a different meaning, so they are validated
    against its own bounds instead of pretending to be the same numbers.
    """
    if chunker == SPLITTER_AI:
        if chunk_size < ai_chunking.MIN_ANCHOR_CHARS * 4:
            raise SplitError("AI 切分的单片上限过小")
        if chunk_overlap < 0:
            raise SplitError("AI 切分不使用重叠，请填 0")
        return
    if chunk_size < chunking.MIN_LIGHTRAG_CHUNK_TOKENS or chunk_size > 20000:
        raise SplitError(
            f"固定切分的单片长度必须在 {chunking.MIN_LIGHTRAG_CHUNK_TOKENS} 到 20000 token 之间")
    if chunk_overlap < 0 or chunk_overlap >= chunk_size:
        raise SplitError("切分重叠必须非负且小于单片长度")


def split_document(*, job_id: str, doc_id: str, filename: str, path: str,
                   raw: bytes, content_type: str = "",
                   chunker: str = SPLITTER_FIXED,
                   chunk_size: int | None = None,
                   chunk_overlap: int | None = None,
                   ai_options: dict | None = None,
                   use_mineru: bool = False,
                   mineru_options: dict | None = None,
                   qa_pairs: int = 0, qa_model: str | None = None,
                   snapshot: RunSettings | None = None,
                   progress=None) -> dict:
    """Parse and slice one uploaded file; returns the document row's shape.

    The caller owns the job: this function records its steps and item status,
    and raises on failure after recording it, so a batch runner can continue
    with the other documents.
    """
    from rag_core.parsing.convert import parse_document

    # One snapshot for the whole job: a settings save mid-run must not change
    # the token size between the first document and the last.
    snapshot = resolve(snapshot)
    chunker = _normalise_chunker(chunker)
    size, overlap = _limits(chunker, chunk_size, chunk_overlap, snapshot)
    validate_limits(chunker=chunker, chunk_size=size, chunk_overlap=overlap)

    def step(key: str, status: str, message: str = "") -> None:
        record_job_step(job_id, key, status, message, doc_id)
        if progress:
            progress(key, status, message)

    update_job_item(job_id, doc_id, status="running", message="正在解析")
    step("parse", "processing", "正在解析文档")

    # Keep the original next to its slices: the download archive and a later
    # re-split both need it, and it is the only durable copy when MinIO is
    # unavailable.
    if raw:
        staging.save_source(doc_id, filename, raw)

    parse_engine = "mineru" if use_mineru else "local"
    try:
        document = parse_document(
            path, filename, raw, progress=_parse_progress(progress),
            force_mineru=use_mineru, mineru_options=mineru_options,
            snapshot=snapshot)
    except Exception as exc:
        step("parse", "failed", str(exc)[:300])
        update_job_item(job_id, doc_id, status="failed", error=str(exc)[:2000])
        raise

    from rag_core.parsing import document_parser
    text = document_parser.document_text(document)
    if not text.strip():
        error = "No text was extracted from the uploaded document"
        step("parse", "failed", error)
        update_job_item(job_id, doc_id, status="failed", error=error)
        raise SplitError(error)
    converter = (document.get("source") or {}).get("converter", "")
    step("parse", "completed", f"已通过 {converter or '本地解析'} 解析，{len(text)} 字符")

    if use_mineru and converter == "mineru":
        _capture_mineru(doc_id, document)

    step("split", "processing", "正在切分")
    semantic = None
    try:
        if chunker == SPLITTER_AI:
            semantic = ai_chunking.split_semantic(
                document, text=text, options=ai_options, run=snapshot,
                progress=lambda key, message: step(key, "processing", message))
            slices = semantic.chunks
        else:
            slices = chunking.chunk_document(
                "lightrag", document, size, overlap, method=SPLITTER_FIXED)
    except Exception as exc:
        step("split", "failed", str(exc)[:300])
        update_job_item(job_id, doc_id, status="failed", error=str(exc)[:2000])
        raise
    if not slices:
        error = "No text was extracted from the uploaded document"
        step("split", "failed", error)
        update_job_item(job_id, doc_id, status="failed", error=error)
        raise SplitError(error)

    manifest = staging.build_manifest(
        doc_id=doc_id, filename=filename,
        # The manifest names the concrete splitter, not the UI's mode: "ai" is
        # what the page asked for, "llm_semantic" is what produced the slices.
        chunker=("llm_semantic" if semantic else chunker),
        chunk_unit=chunking.chunk_unit("lightrag"), chunk_size=size,
        chunk_overlap=overlap, chunks=slices, chars=len(text),
        embedding_model=settings.embedding_model,
        parse_engine=parse_engine,
        extra=semantic.manifest_fields() if semantic else None)
    stored_text = chunking.lightrag_text(text)
    staging.save_chunkset(doc_id=doc_id, chunks=slices, manifest=manifest,
                          text=stored_text)
    step("split", "completed", f"已切分为 {len(slices)} 片")
    update_job_item(job_id, doc_id, done=len(slices), total=len(slices),
                    message=f"已切分 {len(slices)} 片")

    qa_pairs_written = 0
    if qa_pairs > 0:
        step("qa", "processing", f"正在生成问答对（每片至多 {qa_pairs} 对）")
        try:
            run = qa.generate_for_document(
                doc_id, pairs_per_chunk=qa_pairs, model=qa_model, chunks=slices,
                filename=filename, run=snapshot,
                progress=lambda key, message: step(key, "processing", message))
            qa_pairs_written = len(run.pairs)
            status = "partial" if run.failed_chunks else "completed"
            step("qa", status, f"已生成 {qa_pairs_written} 对"
                               + (f"，{len(run.failed_chunks)} 片失败"
                                  if run.failed_chunks else ""))
        except Exception as exc:
            # QA is an add-on: a failure must not discard a usable chunk set.
            logger.exception("QA generation failed doc_id=%s", doc_id)
            step("qa", "failed", str(exc)[:300])
    else:
        step("qa", "skipped", "未启用问答对")

    digest = content_hash(raw) if raw else ""
    now = datetime.now(timezone.utc).isoformat()
    with connection() as db:
        existing = db.execute("SELECT id FROM documents WHERE id=?", (doc_id,)).fetchone()
        if existing:
            db.execute(
                "UPDATE documents SET name=?,object_key='',sha256=?,status='chunked',"
                "chunks=?,chunk_size=?,chunk_overlap=?,embedding_model='',"
                "collection_name='',engine='lightrag',bucket='',chunkset_key=?,"
                "chunker=?,parse_engine=?,staging_key=?,qa_pairs=?,error=NULL "
                "WHERE id=?",
                (filename, digest, len(slices), size, overlap,
                 staging.document_key(doc_id), chunker, parse_engine,
                 staging.document_key(doc_id), qa_pairs_written, doc_id))
        else:
            db.execute(
                "INSERT INTO documents(id,name,object_key,sha256,status,chunks,"
                "created_at,chunk_size,chunk_overlap,embedding_model,"
                "collection_name,engine,bucket,chunkset_key,chunker,parse_engine,"
                "staging_key,qa_pairs) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (doc_id, filename, "", digest, "chunked", len(slices), now,
                 size, overlap, "", "", "lightrag", "",
                 staging.document_key(doc_id), chunker, parse_engine,
                 staging.document_key(doc_id), qa_pairs_written))

    update_job_item(job_id, doc_id, status="completed",
                    message=f"已切分 {len(slices)} 片"
                            + (f"，{qa_pairs_written} 对问答" if qa_pairs_written else ""))
    logger.info("Document split doc_id=%s chunker=%s chunks=%d qa=%d parse=%s",
                doc_id, chunker, len(slices), qa_pairs_written, parse_engine)
    return {
        "id": doc_id, "name": filename, "status": "chunked",
        "chunks": len(slices), "chunk_size": size, "chunk_overlap": overlap,
        "chunk_unit": chunking.chunk_unit("lightrag"), "chunker": chunker,
        "parse_engine": parse_engine, "qa_pairs": qa_pairs_written,
        "filename": filename,
        "manifest": manifest,
    }


def remove_document(doc_id: str) -> None:
    """Delete the staged copy and the row (index cleanup is the ingest side)."""
    staging.remove_document(doc_id)
    with connection() as db:
        db.execute("DELETE FROM documents WHERE id=?", (doc_id,))


def refresh_qa(*, job_id: str, doc_id: str, pairs_per_chunk: int | None = None,
               model: str | None = None, snapshot: RunSettings | None = None,
               progress=None) -> dict:
    """Regenerate QA pairs for an already staged document."""
    snapshot = resolve(snapshot)
    step = lambda key, status, message="": record_job_step(  # noqa: E731
        job_id, key, status, message, doc_id)
    update_job_item(job_id, doc_id, status="running", message="正在生成问答对")
    step("qa", "processing", "正在生成问答对")
    try:
        run = qa.generate_for_document(
            doc_id, pairs_per_chunk=pairs_per_chunk, model=model, run=snapshot,
            progress=lambda key, message: step(key, "processing", message))
    except Exception as exc:
        step("qa", "failed", str(exc)[:300])
        update_job_item(job_id, doc_id, status="failed", error=str(exc)[:2000])
        raise
    with connection() as db:
        db.execute("UPDATE documents SET qa_pairs=? WHERE id=?",
                   (len(run.pairs), doc_id))
    status = "partial" if run.failed_chunks else "completed"
    step("qa", status, f"已生成 {len(run.pairs)} 对")
    update_job_item(job_id, doc_id, status=status,
                    message=f"已生成 {len(run.pairs)} 对",
                    done=len(run.pairs))
    return {"doc_id": doc_id, "pairs": len(run.pairs),
            "failed_chunks": run.failed_chunks}


def estimate(text: str, *, chunker: str, chunk_size: int | None = None,
             chunk_overlap: int | None = None, ai_options: dict | None = None,
             qa_pairs: int = 0, snapshot: RunSettings | None = None) -> dict:
    """Cost preview for a document of this size, without calling a model."""
    snapshot = resolve(snapshot)
    if chunker == SPLITTER_AI:
        sizing = (ai_options or {})
        window = int(sizing.get("window_chars") or snapshot.ai_chunking.window_chars)
        calls = ai_chunking.estimate_calls(text, window)
        max_chars = int(sizing.get("max_chars") or snapshot.ai_chunking.max_chars)
        chunks = max(1, (len(text) + max_chars - 1) // max_chars)
    else:
        size, _ = _limits(SPLITTER_FIXED, chunk_size, chunk_overlap, snapshot)
        calls = 0
        chunks = max(1, len(text) // max(1, int(size * 1.5)))
    return {"chunk_estimate": chunks, "llm_calls": calls + (chunks * qa_pairs
                                                            if qa_pairs else 0),
            "chunking_calls": calls,
            "qa_calls": chunks * qa_pairs if qa_pairs else 0}


# ------------------------------------------------------------------ helpers
def _normalise_chunker(value: str | None) -> str:
    chunker = (value or SPLITTER_FIXED).strip().lower()
    if chunker not in SPLITTERS:
        raise SplitError(f"unknown chunker {value!r}; expected 'fixed' or 'ai'")
    return chunker


def _limits(chunker: str, chunk_size: int | None, chunk_overlap: int | None,
            snapshot: RunSettings | None = None) -> tuple[int, int]:
    snapshot = resolve(snapshot)
    if chunker == SPLITTER_AI:
        size = int(chunk_size or snapshot.ai_chunking.max_chars)
        overlap = int(chunk_overlap or 0)
        return size, overlap
    size = int(chunk_size or snapshot.chunking.token_size)
    overlap = int(chunk_overlap if chunk_overlap is not None
                  else snapshot.chunking.overlap)
    return size, overlap


def _parse_progress(progress):
    if not progress:
        return None

    def report(message: str) -> None:
        progress("parse", message)
    return report


def _capture_mineru(doc_id: str, document: dict) -> None:
    """Store MinerU's raw output for download; failure is not fatal."""
    try:
        source = document.get("source") or {}
        staging.save_parse_bundle(
            doc_id,
            markdown=document.get("markdown") or "",
            content_list=source.get("content_list") or [],
            # The parsed document carries the images MinerU returned, as
            # `{name, data_uri}`. `options` is the caller's MinerU *request*, which
            # never holds image bytes — reading it here is why `images/` was
            # always missing from the bundle.
            images=_decode_images(document.get("images")),
            # MinerU's layout/model JSON, carried through so the download matches
            # what its own UI exports rather than being a strict subset.
            middle_json=source.get("middle_json") or "",
            model_output=source.get("model_output") or "")
    except Exception:
        logger.warning("MinerU bundle capture failed doc_id=%s", doc_id, exc_info=True)


def _decode_images(entries: list[dict] | None) -> dict[str, bytes]:
    """Turn the document's `{name, data_uri}` images into name -> bytes.

    A `data:` URI is unpacked; anything else is skipped rather than written as a
    corrupt file.
    """
    import base64

    images: dict[str, bytes] = {}
    for entry in entries or []:
        name = (entry or {}).get("name")
        uri = (entry or {}).get("data_uri") or ""
        if not name or not uri.startswith("data:"):
            continue
        _, _, payload = uri.partition(",")
        try:
            images[name] = base64.b64decode(payload)
        except (ValueError, TypeError):
            logger.warning("Skipping undecodable image in the parse bundle name=%s", name)
    return images


def new_doc_id() -> str:
    return uuid.uuid4().hex
