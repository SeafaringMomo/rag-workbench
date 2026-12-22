"""The split service's `/v1` surface.

These handlers are the split page's own work, exposed where `rag-split` can
serve them. The control plane's `/api/split/*` routes call the same functions
when it runs everything in one process and proxy to these when it does not, so
the two deployments cannot drift: there is one implementation and one set of
field names.

The only differences from the control plane's routes are the job id prefixes
(`sp_` for a split, `qa_` for a question/answer run) and that a job's document id
is supplied by the caller: the control plane created the row and computed its
sha256, and this process must not invent a second identity for the same file.
"""
from __future__ import annotations

import os
import tempfile
import uuid

from fastapi import (APIRouter, BackgroundTasks, File, Form, HTTPException,
                     UploadFile)
from fastapi.responses import Response
from pydantic import BaseModel, Field

from rag_workbench.config import settings
from rag_workbench.core.usage_store import (add_job_item, create_job, get_job,
                                           list_jobs, update_job)
from rag_workbench.shared import staging
from rag_workbench.shared.settings import RunSettings
from rag_workbench.split_plane import jobs as split_jobs
from rag_workbench.split_plane import qa, split as split_service

router = APIRouter()

ALLOWED_EXTENSIONS = {".docx", ".txt", ".md", ".markdown", ".xlsx", ".xls",
                      ".csv", ".pptx", ".html", ".pdf", ".png", ".jpg",
                      ".jpeg", ".tif", ".tiff"}


class QARequest(BaseModel):
    pairs_per_chunk: int | None = Field(default=None, ge=0, le=20)
    model: str | None = None


def _zip(payload: bytes, filename: str) -> Response:
    from rag_workbench.api.routes.conversions import zip_headers
    return Response(payload, media_type="application/zip",
                    headers=zip_headers(filename))


def _limits(chunker: str, size: int | None, overlap: int | None):
    size, overlap = split_service._limits(chunker, size, overlap)
    try:
        split_service.validate_limits(chunker=chunker, chunk_size=size,
                                      chunk_overlap=overlap)
    except split_service.SplitError as exc:
        raise HTTPException(422, str(exc)) from exc
    return size, overlap


# ------------------------------------------------------------------ health
@router.get("/v1/healthz")
async def healthz():
    return {"status": "ok"}


# -------------------------------------------------------------------- jobs
@router.get("/v1/jobs")
async def jobs(kind: str | None = None, limit: int = 30):
    return {"jobs": list_jobs(kind=kind, limit=max(1, min(limit, 200)))}


@router.get("/v1/jobs/{job_id}")
async def job(job_id: str):
    found = get_job(job_id)
    if not found:
        raise HTTPException(404, "Job not found")
    return found


@router.post("/v1/jobs")
async def create_job_endpoint(
    file: UploadFile = File(...),
    doc_id: str = Form(...),
    chunker: str = Form("fixed"),
    chunk_size: int | None = Form(None),
    chunk_overlap: int | None = Form(None),
    ai_model: str = Form(""),
    ai_window_chars: int | None = Form(None),
    ai_max_chars: int | None = Form(None),
    ai_min_chars: int | None = Form(None),
    ai_fallback_fixed: bool | None = Form(None),
    use_mineru: bool = Form(False),
    mineru_backend: str = Form(""),
    mineru_parse_method: str = Form(""),
    mineru_fallback: bool | None = Form(None),
    qa_pairs: int = Form(0, ge=0, le=20),
    qa_model: str = Form(""),
    background_tasks: BackgroundTasks = None,
):
    """Accept one upload and answer with a job id; the split runs in the pool."""
    filename = os.path.basename(file.filename or "upload")
    ext = os.path.splitext(filename)[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(415, f"Unsupported file type: {ext}")
    if chunker not in split_service.SPLITTERS:
        raise HTTPException(422, f"unknown chunker {chunker!r}")

    payload = await file.read(settings.max_upload_mb * 1024 * 1024 + 1)
    if len(payload) > settings.max_upload_mb * 1024 * 1024:
        raise HTTPException(413, f"Maximum upload size is {settings.max_upload_mb} MB")

    ai_options = None
    if chunker == split_service.SPLITTER_AI:
        ai_options = {key: value for key, value in {
            "model": ai_model or None, "window_chars": ai_window_chars,
            "max_chars": ai_max_chars, "min_chars": ai_min_chars,
        }.items() if value is not None}
        if ai_fallback_fixed is not None:
            ai_options["fallback_fixed"] = ai_fallback_fixed

    size, overlap = _limits(chunker, chunk_size, chunk_overlap)

    mineru_options = {key: value for key, value in {
        "backend": mineru_backend or None,
        "parse_method": mineru_parse_method or None,
        "fallback": mineru_fallback,
    }.items() if value not in (None, "")}

    job_id = f"sp_{uuid.uuid4().hex}"
    params = {"filename": filename, "chunker": chunker, "chunk_size": size,
              "chunk_overlap": overlap, "use_mineru": use_mineru,
              "qa_pairs": qa_pairs, "ai_options": ai_options or {},
              "mineru_options": mineru_options}
    create_job(job_id, "split", params)
    add_job_item(job_id, doc_id, filename)
    update_job(job_id, status="running", message="已接收文件")

    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=ext,
                                         dir=settings.upload_dir) as temp:
            temp.write(payload)
            temp_path = temp.name
    except Exception as exc:
        update_job(job_id, status="failed", error=str(exc)[:2000])
        raise HTTPException(502, str(exc)) from exc

    background_tasks.add_task(
        split_jobs.run_split_job, job_id=job_id, doc_id=doc_id,
        path=temp_path, filename=filename, payload=payload,
        content_type=file.content_type or "application/octet-stream",
        chunker=chunker, size=size, overlap=overlap, ai_options=ai_options,
        use_mineru=use_mineru, qa_pairs=qa_pairs, qa_model=qa_model or None,
        mineru_options=mineru_options, snapshot=RunSettings.snapshot(),
        # Resolved here, on the caller's thread: the pool thread may outlive
        # this request and must not read a settings value that changed since.
        staging_root=str(staging.staging_root()))
    return {"job_id": job_id, "document_id": doc_id, "filename": filename,
            "status": "queued", "chunker": chunker}


# --------------------------------------------------------------- artifacts
@router.get("/v1/documents/{doc_id}/chunks")
async def chunks(doc_id: str, offset: int = 0, limit: int = 100):
    try:
        manifest = staging.load_manifest(doc_id)
        slices = staging.load_chunks(doc_id)
    except staging.StagingError as exc:
        raise HTTPException(404, str(exc)) from exc
    offset, limit = max(0, offset), max(1, min(limit, 500))
    return {"manifest": manifest, "total": len(slices), "offset": offset,
            "limit": limit,
            "chunks": [chunk.as_dict() for chunk in slices[offset:offset + limit]]}


@router.get("/v1/documents/{doc_id}/chunks.zip")
async def chunks_zip(doc_id: str):
    try:
        manifest = staging.load_manifest(doc_id)
        payload = staging.build_zip(doc_id, manifest.get("filename", ""))
    except staging.StagingError as exc:
        raise HTTPException(404, str(exc)) from exc
    stem = os.path.splitext(manifest.get("filename") or "chunks")[0] or "chunks"
    return _zip(payload, f"{stem}-chunks.zip")


@router.get("/v1/documents/{doc_id}/parse.zip")
async def parse_zip(doc_id: str):
    try:
        payload = staging.build_parse_zip(doc_id)
    except staging.StagingError as exc:
        raise HTTPException(404, str(exc)) from exc
    return _zip(payload, f"{doc_id}-parse.zip")


@router.get("/v1/documents/{doc_id}/chunkset.zip")
async def chunkset_zip(doc_id: str):
    """The handoff package `rag-ingest` verifies before it writes anything."""
    try:
        payload = staging.build_handoff_zip(doc_id)
    except staging.StagingError as exc:
        raise HTTPException(404, str(exc)) from exc
    return _zip(payload, f"{doc_id}-chunkset.zip")


@router.delete("/v1/documents/{doc_id}")
async def remove_document(doc_id: str):
    """Delete the staging directory; whether to refuse is the control plane's call."""
    if not staging.has_chunkset(doc_id) and staging.source_path(doc_id) is None:
        raise HTTPException(404, "Document has no staged content")
    staging.remove_document(doc_id)
    return {"document_id": doc_id, "status": "deleted"}


# ----------------------------------------------------------------- QA pairs
@router.post("/v1/documents/{doc_id}/qa")
async def regenerate_qa(doc_id: str, req: QARequest,
                        background_tasks: BackgroundTasks = None):
    if not staging.has_chunkset(doc_id):
        raise HTTPException(404, "Document has no staged chunk set")
    job_id = f"qa_{uuid.uuid4().hex}"
    create_job(job_id, "qa", {"doc_id": doc_id,
                              "pairs_per_chunk": req.pairs_per_chunk})
    add_job_item(job_id, doc_id)
    update_job(job_id, status="running", message="正在生成问答对")
    background_tasks.add_task(split_jobs.run_qa_job, job_id=job_id,
                              doc_id=doc_id,
                              pairs_per_chunk=req.pairs_per_chunk,
                              model=req.model,
                              snapshot=RunSettings.snapshot(),
                              staging_root=str(staging.staging_root()))
    return {"job_id": job_id, "document_id": doc_id, "status": "queued"}


@router.get("/v1/documents/{doc_id}/qa")
async def qa_pairs(doc_id: str, offset: int = 0, limit: int = 100):
    pairs = qa.load_pairs(doc_id)
    offset, limit = max(0, offset), max(1, min(limit, 500))
    return {"total": len(pairs), "offset": offset, "limit": limit,
            "pairs": pairs[offset:offset + limit]}


@router.get("/v1/documents/{doc_id}/qa.zip")
async def qa_zip(doc_id: str):
    try:
        payload = qa.build_zip(doc_id)
    except Exception as exc:
        raise HTTPException(404, str(exc)) from exc
    return _zip(payload, f"{doc_id}-qa.zip")


# ------------------------------------------------------------------ misc
@router.post("/v1/estimate")
async def estimate(req: dict):
    text = str(req.get("text") or "")
    chunker = str(req.get("chunker") or "fixed")
    return split_service.estimate(
        text, chunker=chunker, chunk_size=req.get("chunk_size"),
        chunk_overlap=req.get("chunk_overlap"),
        ai_options=req.get("ai_options"),
        qa_pairs=int(req.get("qa_pairs") or 0))


@router.get("/v1/staging")
async def staging_usage():
    import asyncio
    return await asyncio.to_thread(staging.usage)


@router.get("/v1/usage/summary")
async def usage_summary():
    from rag_workbench.core.usage_store import usage_summary as summary
    return summary()
