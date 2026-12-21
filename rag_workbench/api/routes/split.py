"""Split routes: upload → parse → chunk → stage, and the slice downloads.

An upload answers immediately with a job id; parsing and chunking run on a
bounded pool because MinerU calls and model-backed splitting are slow and
should not hold the request. Nothing here writes a vector store, so the page
works while Milvus, Neo4j and the MCP gateway are down.
"""
from __future__ import annotations

import asyncio
import os
import tempfile
import uuid
from concurrent.futures import ThreadPoolExecutor

from fastapi import (APIRouter, BackgroundTasks, File, Form, HTTPException,
                     UploadFile)
from fastapi.responses import Response
from pydantic import BaseModel, Field

from rag_workbench.api import runtime
from rag_workbench.api.routes.conversions import zip_headers
from rag_workbench.config import settings
from rag_workbench.proxy import jobs as jobs_proxy
from rag_workbench.proxy.client import ServiceError, split_client
from rag_workbench.proxy.dispatch import split_is_remote
from rag_workbench.shared.settings import RunSettings
from rag_workbench.core.usage_store import (add_job_item, create_job, get_job,
                                        list_jobs, update_job)
from rag_workbench.split_plane import split as split_service
from rag_workbench.shared import staging

router = APIRouter()

ALLOWED_EXTENSIONS = {".docx", ".txt", ".md", ".markdown", ".xlsx", ".xls",
                      ".csv", ".pptx", ".html", ".pdf", ".png", ".jpg",
                      ".jpeg", ".tif", ".tiff"}

# Splits are CPU- and network-bound (MinerU, model calls); a small pool keeps a
# batch from all hitting the provider at once.
split_pool = ThreadPoolExecutor(max_workers=max(1, settings.conversion_workers),
                                thread_name_prefix="split")


class QARequest(BaseModel):
    pairs_per_chunk: int | None = Field(default=None, ge=0, le=20)
    model: str | None = None


@router.get("/api/split/jobs")
async def split_jobs(limit: int = 30):
    return list_jobs(kind="split", limit=max(1, min(limit, 200)))


@router.get("/api/jobs")
async def all_jobs(response: Response, kind: str | None = None, limit: int = 30):
    """Jobs of every kind, merged from this process and the two services.

    The body stays a plain list -- the overview page renders it directly, and
    the shape is pinned by `test_web_ui.py`. Which services did not answer
    travels in `X-Unavailable-Services`: a header keeps one service's outage from
    turning the page into an error, without a breaking change to the list.
    """
    merged = await jobs_proxy.aggregate_async(kind, limit)
    if merged["unavailable"]:
        response.headers["X-Unavailable-Services"] = ",".join(merged["unavailable"])
    return merged["jobs"]


@router.get("/api/jobs/{job_id}")
async def job_detail(job_id: str):
    try:
        job = jobs_proxy.fetch_job(job_id)
    except ServiceError as exc:
        # The ledger that owns this id is down; the id is well-formed, so an
        # empty 404 would claim the job does not exist.
        raise HTTPException(502, str(exc)) from exc
    if not job:
        raise HTTPException(404, "Job not found")
    return job


def _remote_bytes(doc_id: str, suffix: str, filename: str) -> Response:
    """Fetch a zip from the split service and hand the bytes through."""
    import httpx

    try:
        with httpx.Client(base_url=settings.split_service_url,
                          timeout=settings.service_call_timeout,
                          headers={"X-Service-Token": settings.service_token}) as client:
            response = client.get(f"/v1/documents/{doc_id}/{suffix}")
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"rag-split unreachable: {exc}") from exc
    if response.status_code == 404:
        raise HTTPException(404, response.text[:300])
    if response.status_code >= 400:
        raise HTTPException(502, f"rag-split answered {response.status_code}")
    return Response(response.content, media_type="application/zip",
                    headers=zip_headers(filename))


def _remote(method: str, path: str, **request):
    """Call the split service, mapping its errors onto the local ones.

    A 404 from the service means the same thing a missing staging directory
    means locally; anything else is this process's problem to report as 502.
    """
    try:
        return split_client().request(method, path, **request)
    except ServiceError as exc:
        if exc.status == 404:
            raise HTTPException(404, str(exc)) from exc
        raise HTTPException(502, str(exc)) from exc


async def _submit_remote_split(*, file, payload: bytes, filename: str, ext: str,
                               doc_id: str, chunker: str, size: int, overlap: int,
                               ai_options: dict | None, use_mineru: bool,
                               qa_pairs: int, qa_model: str,
                               mineru_options: dict | None, mineru_backend: str,
                               mineru_parse_method: str, mineru_fallback,
                               ai_model: str, ai_window_chars, ai_max_chars,
                               ai_min_chars, ai_fallback_fixed) -> dict:
    """Create the row here, run the split there.

    The control plane owns `documents`, so the row and its sha256 exist before the
    bytes leave: a split that never answers still has a document whose state can
    be reconciled, instead of a file the user uploaded and cannot see.
    """
    import hashlib
    from datetime import datetime, timezone

    from rag_workbench.core.object_keys import document_key
    from rag_workbench.core.usage_store import connection

    digest = hashlib.sha256(payload).hexdigest()
    now = datetime.now(timezone.utc).isoformat()
    with connection() as db:
        db.execute(
            "INSERT INTO documents(id,name,status,sha256,created_at,object_key)"
            " VALUES(?,?,?,?,?,?)",
            (doc_id, filename, "splitting", digest, now,
             document_key(doc_id, filename)))
    data = {"doc_id": doc_id, "chunker": chunker, "qa_pairs": str(qa_pairs),
            "use_mineru": str(use_mineru).lower()}
    for key, value in {
        "chunk_size": size, "chunk_overlap": overlap,
        "ai_model": ai_model, "ai_window_chars": ai_window_chars,
        "ai_max_chars": ai_max_chars, "ai_min_chars": ai_min_chars,
        "mineru_backend": mineru_backend,
        "mineru_parse_method": mineru_parse_method, "qa_model": qa_model,
    }.items():
        if value not in (None, ""):
            data[key] = str(value)
    if ai_fallback_fixed is not None:
        data["ai_fallback_fixed"] = str(ai_fallback_fixed).lower()
    if mineru_fallback is not None:
        data["mineru_fallback"] = str(mineru_fallback).lower()
    try:
        submitted = split_client().request(
            "POST", "/v1/jobs",
            files={"file": (filename, payload,
                            file.content_type or "application/octet-stream")},
            data=data)
    except ServiceError as exc:
        # 4xx: the service refused the file, so the row is wrong -- remove it.
        # 5xx or a timeout: the row stays, marked, because the split may have
        # started and the user must still see the document.
        if exc.status is not None and 400 <= exc.status < 500:
            with connection() as db:
                db.execute("DELETE FROM documents WHERE id=?", (doc_id,))
        else:
            with connection() as db:
                db.execute(
                    "UPDATE documents SET status='split_failed',error=? WHERE id=?",
                    (str(exc)[:2000], doc_id))
        raise HTTPException(502, str(exc)) from exc
    return {"job_id": submitted.get("job_id"), "document_id": doc_id,
            "filename": filename, "status": "queued", "chunker": chunker}


@router.post("/api/split/jobs")
async def create_split_job(
    file: UploadFile = File(...),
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
    filename = os.path.basename(file.filename or "upload")
    ext = os.path.splitext(filename)[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(415, f"Unsupported file type: {ext}")
    if chunker not in split_service.SPLITTERS:
        raise HTTPException(422, f"unknown chunker {chunker!r}")
    if qa_pairs < 0 or qa_pairs > settings.qa_max_pairs_per_chunk:
        raise HTTPException(
            422, f"问答对数量必须在 0 到 {settings.qa_max_pairs_per_chunk} 之间")

    payload = await file.read(settings.max_upload_mb * 1024 * 1024 + 1)
    if len(payload) > settings.max_upload_mb * 1024 * 1024:
        raise HTTPException(413, f"Maximum upload size is {settings.max_upload_mb} MB")

    ai_options = None
    if chunker == split_service.SPLITTER_AI:
        ai_options = {key: value for key, value in {
            "model": ai_model or None,
            "window_chars": ai_window_chars,
            "max_chars": ai_max_chars,
            "min_chars": ai_min_chars,
        }.items() if value is not None}
        # An explicit inline choice wins; absent means "use the settings page".
        if ai_fallback_fixed is not None:
            ai_options["fallback_fixed"] = ai_fallback_fixed

    size, overlap = split_service._limits(chunker, chunk_size, chunk_overlap)
    try:
        split_service.validate_limits(chunker=chunker, chunk_size=size,
                                      chunk_overlap=overlap)
    except split_service.SplitError as exc:
        raise HTTPException(422, str(exc)) from exc

    mineru_options = {key: value for key, value in {
        "backend": mineru_backend or None,
        "parse_method": mineru_parse_method or None,
        "fallback": mineru_fallback,
    }.items() if value not in (None, "")}

    doc_id = split_service.new_doc_id()
    if split_is_remote():
        return await _submit_remote_split(
            file=file, payload=payload, filename=filename, ext=ext, doc_id=doc_id,
            chunker=chunker, size=size, overlap=overlap, ai_options=ai_options,
            use_mineru=use_mineru, qa_pairs=qa_pairs, qa_model=qa_model,
            mineru_options=mineru_options, mineru_backend=mineru_backend,
            mineru_parse_method=mineru_parse_method, mineru_fallback=mineru_fallback,
            ai_model=ai_model, ai_window_chars=ai_window_chars,
            ai_max_chars=ai_max_chars, ai_min_chars=ai_min_chars,
            ai_fallback_fixed=ai_fallback_fixed)

    job_id = uuid.uuid4().hex
    params = {"filename": filename, "chunker": chunker, "chunk_size": size,
              "chunk_overlap": overlap, "use_mineru": use_mineru,
              "qa_pairs": qa_pairs, "ai_options": ai_options or {},
              "mineru_options": mineru_options}
    create_job(job_id, "split", params)
    add_job_item(job_id, doc_id, filename)
    update_job(job_id, status="running", message="已接收文件")

    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=ext,
                                         dir=settings.upload_dir) as temp:
            temp.write(payload)
            temp_path = temp.name
    except Exception as exc:
        update_job(job_id, status="failed", error=str(exc)[:2000])
        raise HTTPException(502, str(exc)) from exc

    # The background task owns the temp file until it finishes. The snapshot is
    # taken here, at submit time, so a settings save while the job is queued
    # cannot change the numbers it runs with.
    background_tasks.add_task(
        run_split_job, job_id, doc_id, temp_path, filename, payload,
        file.content_type or "application/octet-stream", chunker, size, overlap,
        ai_options, use_mineru, qa_pairs, qa_model or None,
        mineru_options, RunSettings.snapshot())
    return {"job_id": job_id, "document_id": doc_id, "filename": filename,
            "status": "queued", "chunker": chunker}


def run_split_job(job_id: str, doc_id: str, path: str, filename: str,
                  payload: bytes, content_type: str, chunker: str, size: int,
                  overlap: int, ai_options: dict | None, use_mineru: bool,
                  qa_pairs: int, qa_model: str | None,
                  mineru_options: dict | None = None,
                  snapshot: RunSettings | None = None) -> None:
    """Pool body of a split; the temp file is removed whatever happens."""
    from rag_workbench.core import usage_scope

    def job():
        # `ThreadPoolExecutor.submit` does not copy the caller's context, so the
        # scope is set inside the task. Without it every model call here would
        # be recorded as `other` and the split page's token total would be zero.
        with usage_scope.scoped(usage_scope.DOMAIN_SPLIT, job_id):
            try:
                split_service.split_document(
                    job_id=job_id, doc_id=doc_id, filename=filename, path=path,
                    raw=payload, content_type=content_type, chunker=chunker,
                    chunk_size=size, chunk_overlap=overlap, ai_options=ai_options,
                    use_mineru=use_mineru, mineru_options=mineru_options,
                    qa_pairs=qa_pairs, qa_model=qa_model, snapshot=snapshot)
                update_job(job_id, status="completed", message="切分完成")
            except Exception as exc:
                runtime.logger.exception("Split job failed job_id=%s", job_id)
                update_job(job_id, status="failed", error=str(exc)[:2000],
                           message="切分失败")
            finally:
                if os.path.exists(path):
                    os.unlink(path)
                _close_job(job_id)

    split_pool.submit(job)


def _close_job(job_id: str) -> None:
    """Mark a job partial when any item failed, completed when none did."""
    job = get_job(job_id)
    if not job:
        return
    items = job.get("items") or []
    failed = [item for item in items if item["status"] == "failed"]
    if failed and len(failed) == len(items):
        return  # already failed
    if failed:
        update_job(job_id, status="partial",
                   message=f"{len(failed)} 个文档失败")


@router.get("/api/split/documents/{doc_id}/chunks")
async def chunks(doc_id: str, offset: int = 0, limit: int = 100):
    if split_is_remote():
        return _remote("GET", f"/v1/documents/{doc_id}/chunks",
                       params={"offset": offset, "limit": limit})
    try:
        manifest = staging.load_manifest(doc_id)
        slices = staging.load_chunks(doc_id)
    except staging.StagingError as exc:
        raise HTTPException(404, str(exc)) from exc
    offset = max(0, offset)
    limit = max(1, min(limit, 500))
    return {"manifest": manifest, "total": len(slices), "offset": offset,
            "limit": limit,
            "chunks": [chunk.as_dict() for chunk in slices[offset:offset + limit]]}


@router.get("/api/split/documents/{doc_id}/chunks.zip")
async def chunks_zip(doc_id: str):
    if split_is_remote():
        return _remote_bytes(doc_id, "chunks.zip", f"{doc_id}-chunks.zip")
    try:
        manifest = staging.load_manifest(doc_id)
        payload = staging.build_zip(doc_id, manifest.get("filename", ""))
    except staging.StagingError as exc:
        raise HTTPException(404, str(exc)) from exc
    stem = os.path.splitext(manifest.get("filename") or "chunks")[0] or "chunks"
    return Response(payload, media_type="application/zip",
                    headers=zip_headers(f"{stem}-chunks.zip"))


@router.get("/api/split/documents/{doc_id}/parse.zip")
async def parse_zip(doc_id: str):
    if split_is_remote():
        return _remote_bytes(doc_id, "parse.zip", f"{doc_id}-parse.zip")
    try:
        payload = staging.build_parse_zip(doc_id)
    except staging.StagingError as exc:
        raise HTTPException(404, str(exc)) from exc
    return Response(payload, media_type="application/zip",
                    headers=zip_headers(f"{doc_id}-parse.zip"))


@router.delete("/api/split/documents/{doc_id}")
async def remove_document(doc_id: str):
    """Delete a staged document. An indexed one is refused (use ingest delete)."""
    from rag_workbench.core.usage_store import connection
    with connection() as db:
        row = db.execute("SELECT status FROM documents WHERE id=?", (doc_id,)).fetchone()
    # This decision stays here even when the split runs remotely: the row is
    # this process's, and the service cannot know whether the document is indexed.
    if row and row["status"] == "ready":
        raise HTTPException(409, "已入库的文档请从入库页删除")
    if split_is_remote():
        _remote("DELETE", f"/v1/documents/{doc_id}")
        with connection() as db:
            db.execute("DELETE FROM documents WHERE id=?", (doc_id,))
        return {"success": True, "id": doc_id}
    split_service.remove_document(doc_id)
    return {"success": True, "id": doc_id}


@router.post("/api/split/documents/{doc_id}/qa")
async def regenerate_qa(doc_id: str, req: QARequest,
                        background_tasks: BackgroundTasks = None):
    """Generate (or regenerate) question/answer pairs for a staged document."""
    if split_is_remote():
        return _remote("POST", f"/v1/documents/{doc_id}/qa",
                       json=req.model_dump(exclude_none=True))
    if not staging.has_chunkset(doc_id):
        raise HTTPException(404, "Document has no staged chunk set")
    job_id = uuid.uuid4().hex
    create_job(job_id, "qa", {"doc_id": doc_id,
                              "pairs_per_chunk": req.pairs_per_chunk})
    add_job_item(job_id, doc_id)
    update_job(job_id, status="running", message="正在生成问答对")
    background_tasks.add_task(run_qa_job, job_id, doc_id, req,
                              RunSettings.snapshot())
    return {"job_id": job_id, "document_id": doc_id, "status": "queued"}


def run_qa_job(job_id: str, doc_id: str, req: QARequest,
               snapshot: RunSettings | None = None) -> None:
    def job():
        try:
            result = split_service.refresh_qa(
                job_id=job_id, doc_id=doc_id,
                pairs_per_chunk=req.pairs_per_chunk, model=req.model,
                snapshot=snapshot)
            update_job(job_id, status="completed",
                       message=f"已生成 {result['pairs']} 对",
                       result={"pairs": result["pairs"]})
        except Exception as exc:
            runtime.logger.exception("QA job failed job_id=%s", job_id)
            update_job(job_id, status="failed", error=str(exc)[:2000])

    split_pool.submit(job)


@router.get("/api/split/documents/{doc_id}/qa")
async def qa_pairs(doc_id: str, offset: int = 0, limit: int = 100):
    if split_is_remote():
        return _remote("GET", f"/v1/documents/{doc_id}/qa",
                       params={"offset": offset, "limit": limit})
    from rag_workbench.split_plane import qa
    pairs = qa.load_pairs(doc_id)
    offset = max(0, offset)
    limit = max(1, min(limit, 500))
    return {"total": len(pairs), "offset": offset, "limit": limit,
            "pairs": pairs[offset:offset + limit]}


@router.get("/api/split/documents/{doc_id}/qa.zip")
async def qa_zip(doc_id: str):
    if split_is_remote():
        return _remote_bytes(doc_id, "qa.zip", f"{doc_id}-qa.zip")
    from rag_workbench.split_plane import qa
    try:
        payload = qa.build_zip(doc_id)
    except Exception as exc:
        raise HTTPException(404, str(exc)) from exc
    return Response(payload, media_type="application/zip",
                    headers=zip_headers(f"{doc_id}-qa.zip"))


@router.post("/api/split/estimate")
async def estimate(req: dict):
    """Cost preview: how many chunks and model calls a text of this size costs."""
    text = str(req.get("text") or "")
    chunker = str(req.get("chunker") or "fixed")
    return split_service.estimate(
        text, chunker=chunker, chunk_size=req.get("chunk_size"),
        chunk_overlap=req.get("chunk_overlap"),
        ai_options=req.get("ai_options"),
        qa_pairs=int(req.get("qa_pairs") or 0))


@router.get("/api/split/staging")
async def staging_usage():
    """Disk footprint of the staging area, for the overview page."""
    if split_is_remote():
        return _remote("GET", "/v1/staging")
    return await asyncio.to_thread(staging.usage)
