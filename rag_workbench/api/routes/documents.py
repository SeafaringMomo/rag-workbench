"""Document routes: upload, list, reindex and delete.

An upload answers immediately with a task id; parsing, embedding and the vector
write happen on a background task, and the client follows `/api/ingest-tasks`.
"""
from __future__ import annotations

import os
import tempfile
import uuid

from fastapi import (APIRouter, BackgroundTasks, File, Form, HTTPException,
                     UploadFile)
from fastapi.responses import Response
from pydantic import BaseModel, Field

from rag_workbench.api import runtime
from rag_workbench.api.routes.conversions import zip_headers
from rag_workbench.config import settings
from rag_workbench.core.usage_store import (connection, create_ingest_task,
                                        get_ingest_task,
                                        get_setting, list_documents,
                                        recent_ingest_tasks, update_ingest_task)
from rag_workbench.services.documents import (_engine_chunk_defaults, delete_document,
                                          ingest, materialize_document,
                                          reindex_document)
from rag_workbench.split_plane import chunksets

router = APIRouter()

ALLOWED_UPLOAD_EXTENSIONS = {".docx", ".txt", ".md", ".markdown", ".xlsx", ".xls",
                             ".csv", ".pptx", ".html", ".pdf", ".png", ".jpg",
                             ".jpeg", ".tif", ".tiff"}


class ReindexRequest(BaseModel):
    chunk_size: int = Field(ge=100, le=20000)
    chunk_overlap: int = Field(ge=0, le=10000)


class MaterializeRequest(BaseModel):
    # `vectors` writes chunks + vectors only; `graph` also extracts
    # entities/relations into LightRAG's graph. Ignored for native documents.
    mode: str = Field(default="vectors", pattern="^(vectors|graph)$")


@router.get("/api/documents")
async def documents():
    return list_documents()


@router.get("/api/engines")
async def engines_info():
    """The engine storage map shown by the settings page."""
    from rag_workbench.services import engines
    return engines.describe()


@router.get("/api/ingest-tasks")
async def ingest_tasks():
    return recent_ingest_tasks()


@router.get("/api/ingest-tasks/{task_id}")
async def ingest_task(task_id: str):
    task = get_ingest_task(task_id)
    if not task:
        raise HTTPException(404, "Ingest task not found")
    return task


def run_ingest_task(task_id: str, path: str, filename: str, payload: bytes,
                    content_type: str, chunk_size: int, chunk_overlap: int,
                    embedding_model: str, collection_name: str,
                    engine: str | None = None, chunk_only: bool = False):
    """Background body of an upload; the temp file is removed whatever happens."""
    try:
        result = ingest(path, filename, payload, content_type, chunk_size, chunk_overlap,
                        task_id=task_id, embedding_model=embedding_model,
                        collection_name=collection_name, engine=engine,
                        chunk_only=chunk_only)
        runtime.logger.info("Ingest task completed task_id=%s document_id=%s engine=%s mode=%s",
                            task_id, result.get("id"), result.get("engine"),
                            "chunk" if chunk_only else "index")
    except Exception:
        runtime.logger.exception("Ingest task failed task_id=%s", task_id)
    finally:
        if os.path.exists(path):
            os.unlink(path)


@router.delete("/api/documents/{doc_id}")
async def remove_document(doc_id: str):
    try:
        delete_document(doc_id)
        runtime.logger.info("Document deleted doc_id=%s", doc_id)
        return {"success": True, "id": doc_id}
    except KeyError as exc:
        raise HTTPException(404, "Document not found") from exc
    except Exception as exc:
        runtime.logger.exception("Document deletion failed doc_id=%s", doc_id)
        raise HTTPException(502, str(exc)) from exc


@router.post("/api/documents/{doc_id}/reindex")
async def reindex(doc_id: str, req: ReindexRequest):
    try:
        if req.chunk_overlap >= req.chunk_size:
            raise HTTPException(422, "chunk_overlap must be smaller than chunk_size")
        result = reindex_document(doc_id, req.chunk_size, req.chunk_overlap)
        runtime.logger.info("Document reindexed doc_id=%s chunks=%d chunk_size=%d overlap=%d",
                            doc_id, result["chunks"], req.chunk_size, req.chunk_overlap)
        return result
    except KeyError as exc:
        raise HTTPException(404, "Document not found") from exc
    except Exception as exc:
        runtime.logger.exception("Document reindex failed doc_id=%s", doc_id)
        raise HTTPException(502, str(exc)) from exc


@router.post("/api/documents/{doc_id}/materialize")
async def materialize(doc_id: str, req: MaterializeRequest,
                      background_tasks: BackgroundTasks = None):
    """Index a chunk-only document from its stored slices.

    Runs in the background like an upload; the client follows the returned
    task id. `mode=graph` asks LightRAG to extract entities/relations too,
    which is slow and costs one or more LLM calls per chunk.
    """
    from rag_workbench.core.usage_store import get_setting
    from rag_workbench.services import engines
    with connection() as db:
        row = db.execute("SELECT name,engine,status FROM documents WHERE id=?",
                         (doc_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Document not found")
    if row["status"] == "ready":
        raise HTTPException(409, "Document is already indexed")
    if row["status"] not in {"chunked", "error"}:
        raise HTTPException(409, f"Document is {row['status']}, wait for it to finish")
    engine = engines.document_engine(row)
    if req.mode == "graph" and engine != engines.ENGINE_LIGHTRAG:
        raise HTTPException(422, "Graph extraction is only available for the LightRAG engine")
    task_id = uuid.uuid4().hex
    create_ingest_task(task_id, row["name"])
    embedding_model = get_setting("embedding_model", settings.embedding_model)
    background_tasks.add_task(run_materialize_task, task_id, doc_id,
                              req.mode == "vectors", embedding_model)
    return {"task_id": task_id, "document_id": doc_id, "status": "processing",
            "engine": engine, "mode": req.mode,
            "embedding_model": embedding_model}


def run_materialize_task(task_id: str, doc_id: str, skip_kg: bool,
                         embedding_model: str) -> None:
    try:
        result = materialize_document(doc_id=doc_id, skip_kg=skip_kg,
                                      task_id=task_id,
                                      embedding_model=embedding_model)
        runtime.logger.info("Materialize task completed task_id=%s document_id=%s "
                            "chunks=%s engine=%s", task_id, doc_id,
                            result.get("chunks"), result.get("engine"))
    except Exception:
        runtime.logger.exception("Materialize task failed task_id=%s doc_id=%s",
                                 task_id, doc_id)


@router.get("/api/documents/{doc_id}/chunkset")
async def chunkset_detail(doc_id: str, offset: int = 0, limit: int = 100):
    """Page through a chunk set for the in-browser preview."""
    from rag_workbench.services import engines
    with connection() as db:
        row = db.execute("SELECT name,engine,bucket,chunkset_key,chunks FROM documents "
                         "WHERE id=?", (doc_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Document not found")
    if not row["chunkset_key"]:
        raise HTTPException(409, "Document has no stored chunk set")
    bucket = row["bucket"] or engines.minio_bucket(engines.document_engine(row))
    try:
        manifest = chunksets.load_manifest(doc_id, bucket)
        chunks = chunksets.load_chunks(doc_id, bucket)
    except Exception as exc:
        runtime.logger.exception("Chunk set read failed doc_id=%s", doc_id)
        raise HTTPException(502, str(exc)) from exc
    offset = max(0, offset)
    limit = max(1, min(limit, 500))
    window = chunks[offset:offset + limit]
    return {"manifest": manifest, "total": len(chunks), "offset": offset,
            "limit": limit, "chunks": [chunk.as_dict() for chunk in window]}


@router.get("/api/documents/{doc_id}/chunkset/download")
async def chunkset_download(doc_id: str):
    """Download the readable slices as a ZIP (markdown + JSONL + manifest)."""
    from rag_workbench.services import engines
    with connection() as db:
        row = db.execute("SELECT name,engine,bucket,chunkset_key FROM documents "
                         "WHERE id=?", (doc_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Document not found")
    if not row["chunkset_key"]:
        raise HTTPException(409, "Document has no stored chunk set")
    bucket = row["bucket"] or engines.minio_bucket(engines.document_engine(row))
    try:
        payload = chunksets.build_zip(doc_id, bucket, row["name"])
    except Exception as exc:
        runtime.logger.exception("Chunk set zip failed doc_id=%s", doc_id)
        raise HTTPException(502, str(exc)) from exc
    stem = os.path.splitext(row["name"])[0] or "chunks"
    return Response(payload, media_type="application/zip",
                    headers=zip_headers(f"{stem}-chunks.zip"))


@router.post("/api/documents")
async def upload_document(
    file: UploadFile = File(...),
    # These two fields carry the *chosen engine's* unit: characters for
    # `native`, tokens for `lightrag`. An empty value takes that engine's
    # configured default rather than the other engine's number.
    chunk_size: int | None = Form(None, ge=100, le=20000),
    chunk_overlap: int | None = Form(None, ge=0, le=10000),
    # Which pipeline splits and stores the document: `native` (the workbench
    # chunker + its bucket/collection) or `lightrag` (token chunker + graph).
    engine: str = Form(""),
    # `index` (default) chunks and indexes in one step; `chunk` stops after
    # splitting and stores the chunk set for a later `/materialize` call.
    mode: str = Form("index"),
    background_tasks: BackgroundTasks = None,
):
    from rag_workbench.services import engines
    filename = os.path.basename(file.filename or "upload")
    ext = os.path.splitext(filename)[1].lower()
    if ext not in ALLOWED_UPLOAD_EXTENSIONS:
        raise HTTPException(415, f"Unsupported file type: {ext}")
    try:
        engine = engines.normalize_engine(engine or settings.default_engine)
    except engines.EngineError as exc:
        raise HTTPException(422, str(exc)) from exc
    if mode not in {"index", "chunk"}:
        raise HTTPException(422, f"unknown mode {mode!r}; expected 'index' or 'chunk'")
    chunk_size, chunk_overlap = _engine_chunk_defaults(engine, chunk_size, chunk_overlap)
    if chunk_overlap >= chunk_size:
        raise HTTPException(422, "chunk_overlap must be smaller than chunk_size")
    if engine == engines.ENGINE_LIGHTRAG and chunk_size < 64:
        raise HTTPException(422, "LightRAG chunk_size must be at least 64 tokens")
    payload = await file.read(settings.max_upload_mb * 1024 * 1024 + 1)
    if len(payload) > settings.max_upload_mb * 1024 * 1024:
        raise HTTPException(413, f"Maximum upload size is {settings.max_upload_mb} MB")
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=ext,
                                         dir=settings.upload_dir) as temp:
            temp.write(payload)
            temp_path = temp.name
        task_id = uuid.uuid4().hex
        create_ingest_task(task_id, filename)
        update_ingest_task(task_id, "upload", "completed",
                           f"已接收文件，大小 {len(payload)} 字节")
        chat_model = get_setting("chat_model", settings.chat_model)
        embedding_model = get_setting("embedding_model", settings.embedding_model)
        target_collection = engines.collection_name(engine)
        # BackgroundTasks runs after the response and retains the temp file until
        # processing ends, so the path is handed over rather than unlinked here.
        background_tasks.add_task(run_ingest_task, task_id, temp_path, filename, payload,
                                  file.content_type or "application/octet-stream", chunk_size,
                                  chunk_overlap, embedding_model, target_collection, engine,
                                  mode == "chunk")
        temp_path = None
        return {"task_id": task_id, "filename": filename,
                "status": "chunking" if mode == "chunk" else "processing",
                "mode": mode,
                "chat_model": chat_model, "embedding_model": embedding_model,
                "engine": engine, "collection_name": target_collection,
                "bucket": engines.minio_bucket(engine)}
    except Exception as exc:
        runtime.logger.exception("Document ingest failed")
        raise HTTPException(502, str(exc)) from exc
    finally:
        if temp_path and os.path.exists(temp_path):
            os.unlink(temp_path)
