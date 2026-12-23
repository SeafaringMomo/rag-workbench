"""Conversion routes: batch upload, preview, retry, indexing and download.

A conversion is the parsed artifact (unified JSON + Markdown) stored in MinIO;
indexing it is a separate step, so a document can be inspected before it is
embedded. Parsing runs on the bounded `runtime.conversion_pool`.
"""
from __future__ import annotations

import os
import re
import tempfile
import threading
import uuid
from urllib.parse import quote

from fastapi import APIRouter, BackgroundTasks, File, HTTPException, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field

from rag_workbench.api import runtime
from rag_core.config import settings
from rag_core.usage_store import (claim_conversion, create_conversion,
                                        create_ingest_task, get_conversion,
                                        get_setting, list_conversions)
from rag_workbench.services.conversions import (conversion_preview, delete_conversion,
                                            index_conversion, retry_conversion)
from rag_workbench.services.documents import build_conversion_zip

router = APIRouter()

CONVERSION_ALLOWED = {".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp",
                      ".gif", ".webp", ".docx", ".doc", ".txt", ".md", ".markdown",
                      ".xlsx", ".xls", ".csv", ".json", ".log", ".pptx", ".html", ".htm"}


class ConversionIndexRequest(BaseModel):
    chunk_size: int = Field(ge=100, le=20000)
    chunk_overlap: int = Field(ge=0, le=10000)
    # Which pipeline indexes the converted document. `lightrag=True` is the
    # older spelling; `engine` wins when both are sent.
    engine: str = Field(default="", pattern="^(native|lightrag)?$")
    lightrag: bool = False


class ConversionDownloadRequest(BaseModel):
    ids: list[str] = Field(min_length=1)


def zip_headers(filename: str) -> dict:
    """Attachment headers that survive non-ASCII names (RFC 5987)."""
    fallback = re.sub(r"[^\x20-\x7e]", "_", filename) or "converted.zip"
    return {"Content-Disposition":
            f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename)}"}


def guarded_retry(conversion_id: str) -> None:
    try:
        retry_conversion(conversion_id, already_claimed=True)
    except Exception:
        runtime.logger.exception("Conversion retry task failed conversion_id=%s", conversion_id)


@router.get("/api/conversions")
async def conversions(batch_id: str | None = None, limit: int = 50):
    from rag_core.parsing import mineru_client
    return {"mineru_configured": bool(settings.mineru_url),
            "mineru_async": settings.mineru_async,
            "mineru_extensions": sorted(mineru_client.mineru_supported_extensions()),
            "items": list_conversions(limit=max(1, min(limit, 200)), batch_id=batch_id)}


@router.post("/api/conversions")
async def upload_conversions(
    files: list[UploadFile] = File(...),
    background_tasks: BackgroundTasks = None,
):
    """Batch-convert files to the unified JSON/Markdown artifacts."""
    if not files:
        raise HTTPException(422, "No files uploaded")
    batch_id = uuid.uuid4().hex
    limit_bytes = settings.max_upload_mb * 1024 * 1024
    accepted, rejected = [], []
    for file in files:
        filename = os.path.basename(file.filename or "upload")
        ext = os.path.splitext(filename)[1].lower()
        if ext not in CONVERSION_ALLOWED:
            rejected.append({"filename": filename, "error": f"Unsupported file type: {ext}"})
            continue
        payload = await file.read(limit_bytes + 1)
        if len(payload) > limit_bytes:
            rejected.append({"filename": filename,
                             "error": f"Maximum upload size is {settings.max_upload_mb} MB"})
            continue
        conversion_id = uuid.uuid4().hex
        temp_path = None
        try:
            os.makedirs(settings.upload_dir, exist_ok=True)
            with tempfile.NamedTemporaryFile(delete=False, suffix=ext,
                                             dir=settings.upload_dir) as temp:
                temp.write(payload)
                temp_path = temp.name
            create_conversion(conversion_id, batch_id, filename)
            runtime.submit_conversion(conversion_id, temp_path, filename, payload,
                                      file.content_type or "application/octet-stream")
            temp_path = None
            accepted.append({"id": conversion_id, "filename": filename})
        except Exception as exc:
            runtime.logger.exception("Conversion upload failed filename=%s", filename)
            rejected.append({"filename": filename, "error": str(exc)[:300]})
        finally:
            if temp_path and os.path.exists(temp_path):
                os.unlink(temp_path)
    return {"batch_id": batch_id, "items": accepted, "rejected": rejected}


@router.get("/api/conversions/{conversion_id}")
async def conversion_detail(conversion_id: str):
    conversion = get_conversion(conversion_id)
    if not conversion:
        raise HTTPException(404, "Conversion not found")
    return conversion


@router.get("/api/conversions/{conversion_id}/preview")
async def conversion_preview_route(conversion_id: str, limit: int = 4000):
    """Markdown head + heading outline for the in-browser preview."""
    conversion = get_conversion(conversion_id)
    if not conversion:
        raise HTTPException(404, "Conversion not found")
    if not conversion.get("json_key"):
        raise HTTPException(409, "Conversion has no stored artifacts yet")
    limit = max(200, min(limit, 50000))
    try:
        return conversion_preview(conversion, limit=limit)
    except Exception as exc:
        runtime.logger.exception("Conversion preview failed conversion_id=%s", conversion_id)
        raise HTTPException(502, str(exc)) from exc


@router.post("/api/conversions/{conversion_id}/retry")
async def conversion_retry(conversion_id: str):
    """Re-parse a failed conversion from the original stored in MinIO."""
    conversion = get_conversion(conversion_id)
    if not conversion:
        raise HTTPException(404, "Conversion not found")
    if conversion["status"] in {"processing", "indexing"}:
        raise HTTPException(409, f"Conversion is {conversion['status']}, wait for it to finish")
    try:
        # Claim atomically so a double-clicked retry cannot queue two parses.
        if not claim_conversion(conversion_id, stage="received", message="排队重新解析"):
            raise HTTPException(409, f"Conversion is {conversion['status']}, wait for it to finish")
        runtime.conversion_pool.submit(guarded_retry, conversion_id)
    except HTTPException:
        raise
    except Exception as exc:
        runtime.logger.exception("Conversion retry failed conversion_id=%s", conversion_id)
        raise HTTPException(502, str(exc)) from exc
    return {"id": conversion_id, "status": "processing"}


@router.post("/api/conversions/{conversion_id}/index")
async def conversion_index(conversion_id: str, req: ConversionIndexRequest,
                           background_tasks: BackgroundTasks = None):
    """Chunk + embed an already-converted document (no re-parse)."""
    from rag_core import engines
    conversion = get_conversion(conversion_id)
    if not conversion:
        raise HTTPException(404, "Conversion not found")
    if conversion["status"] not in {"converted", "index_failed", "indexed"}:
        raise HTTPException(409, f"Conversion is {conversion['status']}, wait for conversion to finish")
    try:
        engine = (engines.ENGINE_LIGHTRAG if req.lightrag
                  else engines.normalize_engine(req.engine or settings.default_engine))
    except engines.EngineError as exc:
        raise HTTPException(422, str(exc)) from exc
    # The two fields are the chosen engine's unit: characters for native,
    # tokens for LightRAG. The check applies to whichever engine runs.
    if req.chunk_overlap >= req.chunk_size:
        raise HTTPException(422, "chunk_overlap must be smaller than chunk_size")
    task_id = uuid.uuid4().hex
    create_ingest_task(task_id, conversion["filename"])
    embedding_model = get_setting("embedding_model", settings.embedding_model)

    def job():
        try:
            index_conversion(conversion_id, req.chunk_size, req.chunk_overlap,
                             task_id=task_id, embedding_model=embedding_model,
                             engine=engine)
        except Exception:
            runtime.logger.exception("Conversion indexing failed conversion_id=%s",
                                     conversion_id)

    # Indexing embeds locally/remotely and writes to Milvus; it is not MinerU
    # bound, so give it its own thread rather than queueing behind conversions.
    threading.Thread(target=job, name=f"index-{task_id[:8]}", daemon=True).start()
    return {"task_id": task_id, "conversion_id": conversion_id, "status": "processing",
            "embedding_model": embedding_model, "engine": engine,
            "collection_name": engines.collection_name(engine),
            "bucket": engines.minio_bucket(engine)}


@router.get("/api/conversions/{conversion_id}/download")
async def conversion_download(conversion_id: str):
    conversion = get_conversion(conversion_id)
    if not conversion:
        raise HTTPException(404, "Conversion not found")
    if not conversion.get("json_key"):
        raise HTTPException(409, "Conversion has no stored artifacts yet")
    try:
        payload = build_conversion_zip([conversion])
    except Exception as exc:
        runtime.logger.exception("Conversion zip failed conversion_id=%s", conversion_id)
        raise HTTPException(502, str(exc)) from exc
    stem = os.path.splitext(conversion["filename"])[0] or "converted"
    return Response(payload, media_type="application/zip",
                    headers=zip_headers(f"{stem}.zip"))


@router.post("/api/conversions/download")
async def conversion_download_batch(req: ConversionDownloadRequest):
    selected = [get_conversion(cid) for cid in req.ids]
    selected = [item for item in selected if item and item.get("json_key")]
    if not selected:
        raise HTTPException(404, "No converted artifacts found for the selected conversions")
    try:
        payload = build_conversion_zip(selected)
    except Exception as exc:
        runtime.logger.exception("Batch conversion zip failed")
        raise HTTPException(502, str(exc)) from exc
    return Response(payload, media_type="application/zip",
                    headers=zip_headers("conversions.zip"))


@router.delete("/api/conversions/{conversion_id}")
async def remove_conversion(conversion_id: str):
    try:
        delete_conversion(conversion_id)
        return {"success": True, "id": conversion_id}
    except KeyError as exc:
        raise HTTPException(404, "Conversion not found") from exc
    except Exception as exc:
        runtime.logger.exception("Conversion deletion failed conversion_id=%s", conversion_id)
        raise HTTPException(502, str(exc)) from exc
