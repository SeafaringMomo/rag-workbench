"""Batch document conversion: parse to unified JSON/Markdown artifacts.

A conversion is a standalone artifact (unified JSON + Markdown) that can be
downloaded as a ZIP. It used to be stored in MinIO and optionally indexed; both
changed: the artifacts now go through `rag_split.artifacts` (local disk by
default, MinIO only when `SPLIT_MINIO_ENABLED` is on), and indexing a conversion
was retired (D5) -- converting is this service's work, writing vectors is
`rag-ingest`'s.

The conversion records live in the *split* ledger, because this module runs in
the split process and `usage_store` writes to the ledger `rag_split.app`
configures at startup.
"""
from __future__ import annotations

import base64
import io
import json
import logging
import mimetypes
import os
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor

from rag_core.config import settings
from rag_core.object_keys import artifact_key, conversion_original_key
from rag_core.parsing.convert import parse_document
from rag_core.parsing.document_parser import document_text, dump_json
from rag_core.usage_store import (claim_conversion, create_conversion,
                                  get_conversion, list_conversions,
                                  update_conversion)
from rag_split import artifacts

logger = logging.getLogger(__name__)

_pool: ThreadPoolExecutor | None = None
_pool_lock = threading.Lock()


def pool() -> ThreadPoolExecutor:
    """The bounded conversion pool (one per process, created on first use).

    Bounded rather than unbounded: a batch of 20 PDFs would otherwise all hit
    MinerU at once and queue upstream, and the service's own worker count is the
    only place that decision is made.
    """
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = ThreadPoolExecutor(max_workers=max(1, settings.conversion_workers),
                                       thread_name_prefix="convert")
        return _pool


def shutdown() -> None:
    global _pool
    with _pool_lock:
        pool, _pool = _pool, None
    if pool is not None:
        pool.shutdown(wait=False, cancel_futures=True)


def submit_conversion(conversion_id: str, path: str, filename: str, payload: bytes,
                      content_type: str) -> None:
    """Queue a conversion and remove its temp file whatever the outcome."""
    def job() -> None:
        try:
            run_conversion(conversion_id, path, filename, payload, content_type)
        except Exception:
            logger.exception("Conversion task failed conversion_id=%s", conversion_id)
        finally:
            if os.path.exists(path):
                os.unlink(path)
    pool().submit(job)


def recover_stale_conversions() -> list[str]:
    """Fail conversions interrupted by a restart so they can be retried.

    The pool is in-process; whatever was in flight when the process died will
    never finish, and a row stuck at `processing` blocks retry (and the stale
    guard in `retry_conversion`). Returns the ids it settled, which is the seam
    a test uses.
    """
    stale = [row for row in list_conversions(limit=500)
             if row["status"] in {"processing", "indexing"}]
    for conversion in stale:
        if conversion["status"] == "indexing" and conversion.get("json_key"):
            update_conversion(conversion["id"], status="converted", stage="index_failed",
                              message="服务重启，入库中断，可重新入库",
                              error="服务重启，入库未完成")
        else:
            update_conversion(conversion["id"], status="failed", stage="failed",
                              message="服务重启，转换中断，可重试", error="服务重启，任务未完成")
    if stale:
        logger.warning("Recovered %d interrupted conversions", len(stale))
    return [conversion["id"] for conversion in stale]


def original_object_key(conversion_id: str, filename: str) -> str:
    return conversion_original_key(conversion_id, filename)


def conversion_object_keys(doc_id: str, filename: str) -> tuple[str, str]:
    """Object keys for the unified JSON and the flattened Markdown."""
    return (artifact_key(doc_id, filename, ".json"),
            artifact_key(doc_id, filename, ".md"))


def save_conversion_artifacts(doc_id: str, filename: str,
                              document: dict) -> tuple[str, str, int]:
    """Persist unified JSON + Markdown. Returns (json_key, md_key, bytes)."""
    json_key, md_key = conversion_object_keys(doc_id, filename)
    payload = dump_json(document)
    artifacts.put_bytes(payload, json_key, "application/json")
    artifacts.put_bytes((document.get("markdown") or "").encode("utf-8"), md_key,
                        "text/markdown")
    logger.info("Conversion artifacts saved doc_id=%s json_key=%s bytes=%d",
                doc_id, json_key, len(payload))
    return json_key, md_key, len(payload)


def load_conversion_json(conversion: dict) -> dict:
    """Read a stored unified document JSON back."""
    return json.loads(artifacts.get_bytes(conversion["json_key"]).decode("utf-8"))


def build_conversion_zip(conversions: list[dict]) -> bytes:
    """Bundle stored Markdown/JSON (and extracted images) into one ZIP."""
    buffer = io.BytesIO()
    used_names: set[str] = set()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for conversion in conversions:
            base = os.path.splitext(os.path.basename(conversion["filename"]))[0] or conversion["id"]
            folder = base
            suffix = 2
            while folder in used_names:
                folder = f"{base}-{suffix}"
                suffix += 1
            used_names.add(folder)
            for key, member in ((conversion.get("md_key"), f"{base}.md"),
                                (conversion.get("json_key"), f"{base}.json")):
                if not key:
                    continue
                try:
                    archive.writestr(f"{folder}/{member}", artifacts.get_bytes(key))
                except Exception as exc:
                    logger.warning("Conversion artifact missing key=%s error=%s", key, exc)
            # Images are embedded in the JSON as data URIs; export them as files too.
            try:
                document = load_conversion_json(conversion)
            except Exception:
                continue
            for image in document.get("images") or []:
                data_uri = image.get("data_uri") or ""
                if ";base64," not in data_uri:
                    continue
                header, encoded = data_uri.split(";base64,", 1)
                ext = ".jpg" if "jpeg" in header or "jpg" in header else ".png"
                name = os.path.basename(image.get("name") or f"image{ext}")
                if not os.path.splitext(name)[1]:
                    name += ext
                try:
                    archive.writestr(f"{folder}/images/{name}", base64.b64decode(encoded))
                except Exception:
                    continue
    return buffer.getvalue()


def run_conversion(conversion_id: str, path: str, filename: str, raw: bytes,
                   content_type: str) -> dict:
    """Parse one uploaded file and store the unified artifacts.

    Stages mirror the record's `stage` column so the UI can poll progress.
    """
    try:
        update_conversion(conversion_id, stage="saving_original", message="正在保存原文件")
        key = original_object_key(conversion_id, filename)
        artifacts.put_bytes(raw, key, content_type or "application/octet-stream")

        update_conversion(conversion_id, stage="parsing", message="正在解析文档")

        def report(task: dict) -> None:
            # MinerU reports queue position and processing state while we poll.
            queued = task.get("queued_ahead")
            status = task.get("status") or ""
            if status == "processing":
                message = "MinerU 正在解析"
            elif isinstance(queued, int) and queued > 0:
                message = f"MinerU 排队中，前方 {queued} 个任务"
            else:
                message = "已提交 MinerU，等待开始"
            update_conversion(conversion_id, stage="parsing", message=message)

        document = parse_document(path, filename, raw, progress=report)
        converter = (document.get("source") or {}).get("converter", "")
        if not document_text(document):
            raise ValueError("No text was extracted from the document")

        update_conversion(conversion_id, stage="writing", message="正在生成 JSON 与 Markdown")
        json_key, md_key, size = save_conversion_artifacts(conversion_id, filename, document)
        meta = document.get("metadata") or {}
        update_conversion(
            conversion_id,
            status="converted",
            stage="converted",
            message=f"已转换：{meta.get('page_count', 0)} 页 / {meta.get('block_count', 0)} 块 / "
                    f"{meta.get('char_count', 0)} 字符",
            converter=converter,
            object_key=key,
            json_key=json_key,
            md_key=md_key,
            sha256=(document.get("source") or {}).get("sha256", ""),
            page_count=int(meta.get("page_count", 0)),
            block_count=int(meta.get("block_count", 0)),
            char_count=int(meta.get("char_count", 0)),
            image_count=int(meta.get("image_count", 0)),
            error="",
        )
        logger.info("Conversion completed id=%s filename=%s converter=%s pages=%d bytes=%d",
                    conversion_id, filename, converter, meta.get("page_count", 0), size)
        return get_conversion(conversion_id) or {}
    except Exception as exc:
        logger.exception("Conversion failed id=%s filename=%s", conversion_id, filename)
        update_conversion(conversion_id, status="failed", stage="failed",
                          message="转换失败，可重试", error=str(exc)[:2000])
        raise


def retry_conversion(conversion_id: str, *, already_claimed: bool = False) -> dict:
    """Re-run a failed conversion from its stored original file.

    The original is read back through `artifacts` -- local first -- so a retry
    needs neither the browser to re-upload nor MinIO to be reachable. Artifacts
    are overwritten in place (same keys).
    """
    conversion = get_conversion(conversion_id)
    if not conversion:
        raise KeyError(conversion_id)
    if not already_claimed and not claim_conversion(conversion_id, stage="received",
                                                    message="重新解析中"):
        raise ValueError("Conversion is already running")
    key = conversion.get("object_key") or original_object_key(conversion_id, conversion["filename"])
    os.makedirs(settings.upload_dir, exist_ok=True)
    suffix = os.path.splitext(conversion["filename"])[1]
    temp_path = os.path.join(settings.upload_dir, f"retry-{conversion_id}{suffix}")
    payload = artifacts.get_bytes(key)
    try:
        with open(temp_path, "wb") as handle:
            handle.write(payload)
        return run_conversion(conversion_id, temp_path, conversion["filename"], payload,
                              mimetypes.guess_type(conversion["filename"])[0]
                              or "application/octet-stream")
    finally:
        if os.path.exists(temp_path):
            os.unlink(temp_path)


def conversion_preview(conversion: dict, limit: int = 4000) -> dict:
    """Markdown + block outline for the in-browser preview panel."""
    document = load_conversion_json(conversion)
    markdown = document.get("markdown") or ""
    outline = []
    for page in document.get("pages") or []:
        for block in page.get("blocks") or []:
            if block.get("type") == "title" and block.get("text"):
                outline.append({"level": int(block.get("level") or 1),
                                "text": block["text"],
                                "page_idx": page.get("page_idx", 0)})
    return {"markdown": markdown[:limit], "truncated": len(markdown) > limit,
            "total_chars": len(markdown), "outline": outline[:100],
            "page_count": (document.get("metadata") or {}).get("page_count", 0)}


def delete_conversion(conversion_id: str) -> None:
    """Remove the conversion record and its stored artifacts."""
    conversion = get_conversion(conversion_id)
    if not conversion:
        raise KeyError(conversion_id)
    for key in (conversion.get("object_key"), conversion.get("json_key"),
                conversion.get("md_key")):
        if key:
            artifacts.remove(key)
    from rag_core.usage_store import delete_conversion as _delete
    _delete(conversion_id)
