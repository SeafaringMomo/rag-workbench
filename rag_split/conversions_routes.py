"""Conversion routes: batch upload, preview, retry and download.

A conversion is the parsed artifact (unified JSON + Markdown) that
`rag_split.artifacts` stores -- local disk by default. Parsing runs on this
service's bounded conversion pool (`rag_split.conversions.pool`), so a process
with MinIO switched off never reaches a store.

Indexing a conversion was retired with the control plane's document table: this
service converts, `rag-ingest` writes vectors. So there is no `/index` route.
"""
from __future__ import annotations

import logging
import os
import tempfile
import uuid

from fastapi import APIRouter, BackgroundTasks, File, HTTPException, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field

from rag_core.config import settings
from rag_core.usage_store import (claim_conversion, create_conversion,
                                  get_conversion, list_conversions)
from rag_split import conversions
from rag_split.http import zip_headers

logger = logging.getLogger(__name__)

router = APIRouter()

CONVERSION_ALLOWED = {".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp",
                      ".gif", ".webp", ".docx", ".doc", ".txt", ".md", ".markdown",
                      ".xlsx", ".xls", ".csv", ".json", ".log", ".pptx", ".html", ".htm"}


class ConversionDownloadRequest(BaseModel):
    ids: list[str] = Field(min_length=1)


def guarded_retry(conversion_id: str) -> None:
    try:
        conversions.retry_conversion(conversion_id, already_claimed=True)
    except Exception:
        logger.exception("Conversion retry task failed conversion_id=%s", conversion_id)


@router.get("/v1/conversions")
async def conversions_list(batch_id: str | None = None, limit: int = 50):
    from rag_core.parsing import mineru_client
    return {"mineru_configured": bool(settings.mineru_url),
            "mineru_async": settings.mineru_async,
            "mineru_extensions": sorted(mineru_client.mineru_supported_extensions()),
            "items": list_conversions(limit=max(1, min(limit, 200)), batch_id=batch_id)}


@router.post("/v1/conversions")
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
            conversions.submit_conversion(conversion_id, temp_path, filename, payload,
                                          file.content_type or "application/octet-stream")
            temp_path = None
            accepted.append({"id": conversion_id, "filename": filename})
        except Exception as exc:
            logger.exception("Conversion upload failed filename=%s", filename)
            rejected.append({"filename": filename, "error": str(exc)[:300]})
        finally:
            if temp_path and os.path.exists(temp_path):
                os.unlink(temp_path)
    return {"batch_id": batch_id, "items": accepted, "rejected": rejected}


@router.get("/v1/conversions/{conversion_id}")
async def conversion_detail(conversion_id: str):
    conversion = get_conversion(conversion_id)
    if not conversion:
        raise HTTPException(404, "Conversion not found")
    return conversion


@router.get("/v1/conversions/{conversion_id}/preview")
async def conversion_preview_route(conversion_id: str, limit: int = 4000):
    """Markdown head + heading outline for the in-browser preview."""
    conversion = get_conversion(conversion_id)
    if not conversion:
        raise HTTPException(404, "Conversion not found")
    if not conversion.get("json_key"):
        raise HTTPException(409, "Conversion has no stored artifacts yet")
    limit = max(200, min(limit, 50000))
    try:
        return conversions.conversion_preview(conversion, limit=limit)
    except Exception as exc:
        logger.exception("Conversion preview failed conversion_id=%s", conversion_id)
        raise HTTPException(502, str(exc)) from exc


@router.post("/v1/conversions/{conversion_id}/retry")
async def conversion_retry(conversion_id: str):
    """Re-parse a failed conversion from its stored original."""
    conversion = get_conversion(conversion_id)
    if not conversion:
        raise HTTPException(404, "Conversion not found")
    if conversion["status"] in {"processing", "indexing"}:
        raise HTTPException(409, f"Conversion is {conversion['status']}, wait for it to finish")
    try:
        # Claim atomically so a double-clicked retry cannot queue two parses.
        if not claim_conversion(conversion_id, stage="received", message="排队重新解析"):
            raise HTTPException(409, f"Conversion is {conversion['status']}, wait for it to finish")
        conversions.pool().submit(guarded_retry, conversion_id)
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Conversion retry failed conversion_id=%s", conversion_id)
        raise HTTPException(502, str(exc)) from exc
    return {"id": conversion_id, "status": "processing"}


@router.get("/v1/conversions/{conversion_id}/download")
async def conversion_download(conversion_id: str):
    conversion = get_conversion(conversion_id)
    if not conversion:
        raise HTTPException(404, "Conversion not found")
    if not conversion.get("json_key"):
        raise HTTPException(409, "Conversion has no stored artifacts yet")
    try:
        payload = conversions.build_conversion_zip([conversion])
    except Exception as exc:
        logger.exception("Conversion zip failed conversion_id=%s", conversion_id)
        raise HTTPException(502, str(exc)) from exc
    stem = os.path.splitext(conversion["filename"])[0] or "converted"
    return Response(payload, media_type="application/zip",
                    headers=zip_headers(f"{stem}.zip"))


@router.post("/v1/conversions/download")
async def conversion_download_batch(req: ConversionDownloadRequest):
    selected = [get_conversion(cid) for cid in req.ids]
    selected = [item for item in selected if item and item.get("json_key")]
    if not selected:
        raise HTTPException(404, "No converted artifacts found for the selected conversions")
    try:
        payload = conversions.build_conversion_zip(selected)
    except Exception as exc:
        logger.exception("Batch conversion zip failed")
        raise HTTPException(502, str(exc)) from exc
    return Response(payload, media_type="application/zip",
                    headers=zip_headers("conversions.zip"))


@router.delete("/v1/conversions/{conversion_id}")
async def remove_conversion(conversion_id: str):
    try:
        conversions.delete_conversion(conversion_id)
        return {"success": True, "id": conversion_id}
    except KeyError as exc:
        raise HTTPException(404, "Conversion not found") from exc
    except Exception as exc:
        logger.exception("Conversion deletion failed conversion_id=%s", conversion_id)
        raise HTTPException(502, str(exc)) from exc
