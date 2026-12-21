"""Document conversion and indexing pipeline."""
from __future__ import annotations

import io
import os
import uuid
import json
import logging
import zipfile
from datetime import datetime, timezone
from rag_workbench.config import settings
from rag_workbench.core import runtime_settings
from rag_workbench.shared.settings import RunSettings, resolve
from rag_workbench.services.embedding import content_hash, delete_document_vectors, ensure_collection, insert_chunks, split_text
from rag_workbench.core.object_keys import document_key
from rag_workbench.core.object_store import put_file, remove_file
from rag_workbench.core.usage_store import connection, update_ingest_task

logger = logging.getLogger(__name__)

# Plain text handled locally; no network service and no MarkItDown dependency.
TEXT_EXTENSIONS = {".txt", ".md", ".markdown", ".csv", ".json", ".log"}


def parse_document(path: str, filename: str, raw: bytes | None = None,
                   progress=None, force_mineru: bool = False,
                   mineru_options: dict | None = None,
                   snapshot: RunSettings | None = None) -> dict:
    """Convert any supported file into the unified document JSON.

    Routing order: plain text → MinerU (when configured for the extension) →
    MarkItDown → plain text fallback. MinerU failures fall back to a local
    converter only when `MINERU_FALLBACK_TO_MARKITDOWN` is enabled; the
    resulting `source.converter` records which path was actually used.
    `progress(task)` is forwarded to the MinerU client for queue reporting.

    `force_mineru=True` makes the split page's explicit checkbox authoritative:
    MinerU is tried for every extension it supports, regardless of the
    extension-routing setting. Extensions it does not support (Markdown, plain
    text) still use the local parser, because sending them upstream can only
    fail. `mineru_options` carries the split page's inline choices (backend,
    parse method) and wins over the settings page for this one document.
    """
    from rag_workbench.parsing import document_parser, mineru_client
    snapshot = resolve(snapshot)
    ext = os.path.splitext(filename)[1].lower()

    if ext in TEXT_EXTENSIONS and not (force_mineru
                                       and ext in mineru_client.mineru_supported_extensions()):
        return document_parser.parse_text_file(path, filename, raw)

    wants_mineru = (mineru_client.should_use_mineru(filename)
                    or (force_mineru
                        and ext in mineru_client.mineru_supported_extensions()
                        and mineru_client.mineru_available()))
    if wants_mineru:
        try:
            return mineru_client.parse_with_mineru(path, filename, raw,
                                                    progress=progress,
                                                    overrides=mineru_options,
                                                    run=snapshot)
        except mineru_client.MinerUError as exc:
            fallback = ((mineru_options or {}).get("fallback")
                        if (mineru_options or {}).get("fallback") is not None
                        else snapshot.mineru.fallback)
            if not fallback:
                raise
            logger.warning("MinerU unavailable, falling back to MarkItDown filename=%s error=%s",
                           filename, exc)
    try:
        return document_parser.parse_with_markitdown(path, filename, raw)
    except Exception as exc:
        logger.warning("MarkItDown failed filename=%s error=%s", filename, exc)
        if ext in {".txt", ".md", ".markdown", ".csv"}:
            return document_parser.parse_text_file(path, filename, raw)
        raise


def convert_document(path: str, filename: str, raw: bytes | None = None) -> str:
    """Backwards-compatible helper returning only the flattened text."""
    from rag_workbench.parsing import document_parser
    document = parse_document(path, filename, raw)
    text = document_parser.document_text(document)
    if not text:
        raise ValueError("No text was extracted from the uploaded document")
    return text


def conversion_object_keys(doc_id: str, filename: str) -> tuple[str, str]:
    """Object keys for the unified JSON and the flattened Markdown."""
    from rag_workbench.core.object_keys import artifact_key
    return (artifact_key(doc_id, filename, ".json"),
            artifact_key(doc_id, filename, ".md"))


def save_conversion_artifacts(doc_id: str, filename: str, document: dict) -> tuple[str, str, int]:
    """Persist unified JSON + Markdown to MinIO. Returns (json_key, md_key, bytes)."""
    from rag_workbench.parsing import document_parser
    json_key, md_key = conversion_object_keys(doc_id, filename)
    payload = document_parser.dump_json(document)
    put_file_bytes(payload, json_key, "application/json")
    put_file_bytes((document.get("markdown") or "").encode("utf-8"), md_key, "text/markdown")
    logger.info("Conversion artifacts saved doc_id=%s json_key=%s bytes=%d", doc_id, json_key, len(payload))
    return json_key, md_key, len(payload)


def put_file_bytes(payload: bytes, object_name: str, content_type: str) -> str:
    from rag_workbench.core import object_store
    return object_store.put_bytes(payload, object_name, content_type)


def load_conversion_json(conversion: dict) -> dict:
    """Read a stored unified document JSON back from object storage."""
    from rag_workbench.core import object_store
    return json.loads(object_store.get_bytes(conversion["json_key"]).decode("utf-8"))


def build_conversion_zip(conversions: list[dict]) -> bytes:
    """Bundle stored Markdown/JSON (and extracted images) into one ZIP."""
    from rag_workbench.core import object_store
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
                    archive.writestr(f"{folder}/{member}",
                                     object_store.get_bytes(key))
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
                import base64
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


def _engine_chunk_defaults(engine: str, chunk_size: int | None,
                           chunk_overlap: int | None) -> tuple[int, int]:
    """Fill unset chunk limits with the *chosen engine's* own defaults.

    The document row's two chunk columns and the ingest task's numbers are read
    as the engine's native unit — characters for `native`, tokens for
    `lightrag`. Falling back to `settings.chunk_size` for a LightRAG document
    would record a character count as a token count.
    """
    from rag_workbench.services import engines
    if engines.normalize_engine(engine) == engines.ENGINE_LIGHTRAG:
        size = (runtime_settings.chunk_token_size()
                if chunk_size is None else chunk_size)
        overlap = (runtime_settings.chunk_overlap_token_size()
                   if chunk_overlap is None else chunk_overlap)
        return int(size), int(overlap)
    size = settings.chunk_size if chunk_size is None else chunk_size
    overlap = settings.chunk_overlap if chunk_overlap is None else chunk_overlap
    return int(size), int(overlap)


def build_chunk_set(*, doc_id: str, filename: str, path: str | None,
                    raw: bytes | None, content_type: str,
                    document: dict | None = None,
                    chunk_size: int | None = None,
                    chunk_overlap: int | None = None,
                    engine: str | None = None,
                    task_id: str | None = None,
                    embedding_model: str | None = None) -> dict:
    """Split the document and store the slices; no vector store is touched.

    This is the "chunk now, index later" step. The document row ends in
    `chunked`, which keeps it out of retrieval (chat queries filter on `ready`)
    while the chunk set is downloadable. Both engines use their own chunker, so
    the stored slices are the ones `materialize_document` would index.
    """
    from rag_workbench.parsing import document_parser
    from rag_workbench.services import engines
    from rag_workbench.split_plane import chunking, chunksets

    engine = engines.normalize_engine(engine or settings.default_engine)
    chunk_size, chunk_overlap = _engine_chunk_defaults(engine, chunk_size, chunk_overlap)
    unit = chunking.chunk_unit(engine)
    bucket = engines.minio_bucket(engine)
    embedding_model = embedding_model or settings.embedding_model

    def step(key: str, status: str, message: str):
        if task_id:
            update_ingest_task(task_id, key, status, message,
                               task_status="processing", document_id=doc_id)
        logger.info("Chunk-only step task_id=%s doc_id=%s engine=%s step=%s status=%s message=%s",
                    task_id, doc_id, engine, key, status, message)

    step("minio", "processing", f"正在保存原文件（bucket {bucket}）")
    if raw is not None and path is not None:
        object_key = document_key(doc_id, filename)
        put_file(path, object_key, content_type or "application/octet-stream", bucket)
    else:
        with connection() as db:
            row = db.execute("SELECT object_key FROM documents WHERE id=?", (doc_id,)).fetchone()
        object_key = (row["object_key"] if row else "") or document_key(doc_id, filename)
    step("minio", "completed", "原文件已保存")

    step("split", "processing", f"正在提取文本并切分（{unit}）")
    if document is None:
        document = parse_document(path or "", filename, raw)
    text = document_parser.document_text(document)
    if not text.strip():
        raise ValueError("No text was extracted from the uploaded document")
    chunks = chunking.chunk_document(engine, document, chunk_size, chunk_overlap)
    if not chunks:
        raise ValueError("No text was extracted from the uploaded document")
    step("split", "completed",
         f"已提取 {len(text)} 个字符，按{('token' if unit == 'token' else '字符')}"
         f"切分为 {len(chunks)} 片")

    # Chunking is the whole job here; the vector stages did not run.
    for key, message in (("embedding", "仅切分模式：未生成向量"),
                         ("collection", "仅切分模式：未写入 collection"),
                         ("persist", "仅切分模式：未写入向量库")):
        step(key, "skipped", message)
    step("lightrag", "processing", "正在保存切分结果")

    manifest = chunksets.build_manifest(
        doc_id=doc_id, filename=filename, engine=engine, chunk_unit=unit,
        chunk_size=chunk_size, chunk_overlap=chunk_overlap, chunks=chunks,
        chars=len(text), embedding_model=embedding_model, bucket=bucket,
        object_key=object_key)
    stored_text = (chunking.lightrag_text(text)
                   if engine == engines.ENGINE_LIGHTRAG else text)
    prefix = chunksets.save_chunkset(doc_id=doc_id, chunks=chunks,
                                     manifest=manifest, bucket=bucket,
                                     text=stored_text)
    with connection() as db:
        db.execute(
            "UPDATE documents SET object_key=?,status='chunked',chunks=?,chunk_size=?,"
            "chunk_overlap=?,embedding_model=?,collection_name=?,engine=?,bucket=?,"
            "chunkset_key=?,error=NULL WHERE id=?",
            (object_key, len(chunks), chunk_size, chunk_overlap, embedding_model,
             engines.collection_name(engine), engine, bucket, prefix, doc_id))
    step("lightrag", "completed", f"已保存 {len(chunks)} 片切分结果")
    if task_id:
        update_ingest_task(task_id, "lightrag", "completed",
                           f"已保存 {len(chunks)} 片切分结果",
                           task_status="completed", document_id=doc_id)
    logger.info("Document chunked only doc_id=%s chunks=%d engine=%s unit=%s bucket=%s",
                doc_id, len(chunks), engine, unit, bucket)
    return {"id": doc_id, "name": filename, "status": "chunked",
            "chunks": len(chunks), "chunk_size": chunk_size,
            "chunk_overlap": chunk_overlap, "chunk_unit": unit,
            "engine": engine, "bucket": bucket, "chunkset_key": prefix,
            "embedding_model": embedding_model, "duplicate": False}


def materialize_document(*, doc_id: str, skip_kg: bool = False,
                         task_id: str | None = None,
                         embedding_model: str | None = None) -> dict:
    """Index a `chunked` document from its stored chunk set.

    The original is not re-parsed: the stored `text.txt` is the exact input its
    chunker consumed. `native` embeds the stored slices as-is; `lightrag` hands
    the text back to LightRAG's own chunker (so its index matches the download)
    with `skip_kg=True` when the caller chose vectors-only.
    """
    from rag_workbench.services import engines
    from rag_workbench.split_plane import chunking, chunksets
    with connection() as db:
        row = db.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
    if not row:
        raise KeyError(doc_id)
    row = dict(row)
    engine = engines.document_engine(row)
    bucket = row["bucket"] or engines.minio_bucket(engine)
    if row["status"] == "ready":
        raise ValueError("Document is already indexed")
    if row["status"] not in {"chunked", "error"}:
        raise ValueError(f"Document is {row['status']}, not chunked")
    if not row.get("chunkset_key"):
        raise ValueError("Document has no stored chunk set; re-upload it in chunk-only mode")

    embedding_model = embedding_model or row["embedding_model"] or settings.embedding_model
    collection = row["collection_name"] or engines.collection_name(engine)
    chunk_size = int(row["chunk_size"])
    chunk_overlap = int(row["chunk_overlap"])

    def step(key: str, status: str, message: str):
        if task_id:
            update_ingest_task(task_id, key, status, message,
                               task_status="processing", document_id=doc_id)
        logger.info("Materialize step task_id=%s doc_id=%s engine=%s step=%s status=%s message=%s",
                    task_id, doc_id, engine, key, status, message)

    step("minio", "completed", f"切分结果已存在于 bucket {bucket}")
    chunks = chunksets.load_chunks(doc_id, bucket)
    text = chunksets.load_text(doc_id, bucket)
    if not chunks:
        raise ValueError("The stored chunk set is empty")
    step("split", "completed", f"复用已保存的 {len(chunks)} 片切分结果")
    with connection() as db:
        db.execute("UPDATE documents SET status='processing',error=NULL WHERE id=?",
                   (doc_id,))

    try:
        if engine == engines.ENGINE_LIGHTRAG:
            for key, message in (("embedding", "由 LightRAG 内部调用同一 Embedding 模型"),
                                 ("collection", f"由 LightRAG 管理 collection：{collection}"),
                                 ("persist", "由 LightRAG 写入向量")):
                step(key, "skipped", message)
            step("lightrag", "processing",
                 "正在写入 LightRAG 向量（跳过图谱抽取）" if skip_kg
                 else "正在写入 LightRAG 向量与图谱")
            from rag_workbench.services import lightrag_ingest
            lightrag_ingest.require_lightrag()
            result = lightrag_ingest.index_document_lightrag(
                doc_id, row["name"], {"markdown": text, "pages": []},
                chunk_token_size=chunk_size,
                chunk_overlap_token_size=chunk_overlap,
                skip_kg=skip_kg,
                progress=lambda key, message: step(key, "processing", message))
            count = int(result.get("chunks") or 0)
            applied_size = int(result.get("chunk_token_size") or chunk_size)
            applied_overlap = int(result.get("chunk_overlap_token_size")
                                  if result.get("chunk_overlap_token_size") is not None
                                  else chunk_overlap)
            applied_collection = result.get("collection") or collection
            step("lightrag", "completed", f"LightRAG 已写入 {count} 个片段")
        else:
            # The native write is a strategy like any other; this path keeps its
            # own step reporting because `materialize_document` records task
            # steps, not job steps.
            from rag_workbench.strategies import register_builtin
            from rag_workbench.strategies.base import IndexRequest
            from rag_workbench.strategies.char_chunk import CharChunkStrategy

            register_builtin()
            result = CharChunkStrategy().index(
                IndexRequest(
                    doc_id=doc_id, filename=row["name"],
                    chunks=[chunk.content for chunk in chunks], text=text,
                    manifest={"embedding_model": embedding_model},
                    targets=None, run=RunSettings.snapshot(), profile="full",
                    collection_name=collection, bucket=bucket,
                    provenance=[{"page": chunk.page, "section": chunk.section}
                                for chunk in chunks]),
                progress=lambda key, message: step(key, "processing", message))
            # The strategy reports progress only; the completion of each stage is
            # this caller's record, so a stage cannot claim `completed` before
            # the write it describes has returned.
            for key in ("embedding", "collection", "persist"):
                step(key, "completed", "已完成")
            count = result.chunks
            applied_size, applied_overlap, applied_collection = (
                chunk_size, chunk_overlap, result.collection)
            step("lightrag", "skipped", "当前文档由 rag-workbench 原生引擎切分")
    except Exception as exc:
        with connection() as db:
            db.execute("UPDATE documents SET status='chunked',error=? WHERE id=?",
                       (str(exc)[:2000], doc_id))
        if task_id:
            update_ingest_task(task_id, "lightrag", "failed", str(exc)[:300],
                               task_status="failed", error=str(exc)[:2000],
                               document_id=doc_id)
        logger.exception("Materialize failed doc_id=%s engine=%s", doc_id, engine)
        raise

    with connection() as db:
        db.execute("UPDATE documents SET status='ready',error=NULL,chunks=?,"
                   "chunk_size=?,chunk_overlap=?,embedding_model=?,collection_name=?,"
                   "engine=?,bucket=? WHERE id=?",
                   (count, applied_size, applied_overlap, embedding_model,
                    applied_collection, engine, bucket, doc_id))
    if task_id:
        update_ingest_task(task_id, "upload", "completed",
                           "复用已保存的切分结果", task_status="completed",
                           document_id=doc_id)
    logger.info("Document materialized doc_id=%s engine=%s chunks=%d skip_kg=%s",
                doc_id, engine, count, skip_kg)
    return {"id": doc_id, "name": row["name"], "status": "ready",
            "chunks": count, "chunk_size": applied_size,
            "chunk_overlap": applied_overlap, "engine": engine,
            "collection_name": applied_collection}



def ingest_document(*, doc_id: str, filename: str, path: str | None, raw: bytes | None,
                    content_type: str, document: dict | None = None,
                    chunk_size: int | None = None, chunk_overlap: int | None = None,
                    task_id: str | None = None, embedding_model: str | None = None,
                    collection_name: str | None = None,
                    engine: str | None = None,
                    lightrag: bool = False) -> dict:
    """Shared ingest body used by both the upload path and the conversion path.

    `document` short-circuits parsing so a file already converted by MinerU is
    not sent to the service twice.

    `engine` selects the whole pipeline, not just an extra index: `native`
    splits with the workbench chunker and writes the workbench MinIO bucket +
    Milvus collection; `lightrag` hands the text to LightRAG's own token
    chunker and writes LightRAG's bucket, Milvus collections and graph. A
    document therefore lives in exactly one engine's storage. `lightrag=True`
    is kept as the older spelling of `engine="lightrag"`.

    A LightRAG failure marks the document `error` and re-raises: the original
    is already durable in the LightRAG bucket, so the index can be rebuilt,
    but silently reporting `ready` would claim an index that does not exist.
    """
    from rag_workbench.parsing import document_parser
    from rag_workbench.services import engines
    engine = (engines.ENGINE_LIGHTRAG
              if lightrag else engines.normalize_engine(engine or settings.default_engine))
    target_bucket = engines.minio_bucket(engine)
    # The document row's chunk columns hold the *chosen engine's* unit: the
    # workbench counts characters, LightRAG counts tokens. An unset value takes
    # that engine's own default rather than the other engine's number.
    chunk_size, chunk_overlap = _engine_chunk_defaults(
        engine, chunk_size, chunk_overlap)
    if engine == engines.ENGINE_NATIVE:
        split_text("validation", chunk_size, chunk_overlap)
    target_collection = collection_name or engines.collection_name(engine)
    target_embedding = embedding_model or settings.embedding_model

    def step(key: str, status: str, message: str):
        if task_id:
            update_ingest_task(task_id, key, status, message,
                               task_status="processing", document_id=doc_id)
        logger.info("Ingest step task_id=%s doc_id=%s engine=%s step=%s status=%s message=%s",
                    task_id, doc_id, engine, key, status, message)

    step("minio", "processing", f"正在保存原文件（bucket {target_bucket}）")
    if raw is not None and path is not None:
        object_key = document_key(doc_id, filename)
        put_file(path, object_key, content_type or "application/octet-stream", target_bucket)
    else:
        with connection() as db:
            row = db.execute("SELECT object_key FROM documents WHERE id=?", (doc_id,)).fetchone()
        object_key = (row["object_key"] if row else "") or document_key(doc_id, filename)
    step("minio", "completed", "原文件已保存")

    step("split", "processing", "正在提取文本并切分")
    if document is None:
        document = parse_document(path or "", filename, raw)
    text = document_parser.document_text(document)
    if engine == engines.ENGINE_LIGHTRAG:
        return _ingest_lightrag(
            doc_id=doc_id, filename=filename, document=document, text=text,
            object_key=object_key, bucket=target_bucket, collection=target_collection,
            embedding_model=target_embedding, chunk_size=chunk_size,
            chunk_overlap=chunk_overlap, step=step, task_id=task_id)

    chunks = split_text(text, chunk_size, chunk_overlap)
    if not chunks:
        raise ValueError("No text was extracted from the uploaded document")
    converter = (document.get("source") or {}).get("converter", "")
    # Page and section per chunk, recovered from the parsed page structure; a
    # parser without pages yields None and the metadata simply stays empty.
    provenance = document_parser.chunk_provenance(document, chunks)
    step("split", "completed",
         f"已通过 {converter} 解析 {document.get('metadata', {}).get('page_count', 0)} 页，"
         f"提取 {len(text)} 个字符，切分为 {len(chunks)} 段")

    step("embedding", "processing", f"正在使用 {target_embedding} 生成向量")
    from rag_workbench.core.model_registry import registry
    vectors = registry.embed(chunks, embedding_model)
    dims = {len(v) for v in vectors}
    if len(dims) != 1:
        raise ValueError("Embedding model returned inconsistent vector dimensions")
    dim = dims.pop()
    if settings.embedding_dimension and settings.embedding_dimension != dim:
        raise ValueError(f"Configured dimension {settings.embedding_dimension} differs from embedding output {dim}")
    step("embedding", "completed", f"已生成 {len(vectors)} 个向量，维度 {dim}")

    from rag_workbench.core.settings_store import milvus_client
    client = milvus_client()
    step("collection", "processing", f"正在检查 collection：{target_collection}")
    index_created = ensure_collection(client, dim, target_collection)
    client.load_collection(target_collection)
    index_message = "缺失的向量索引已创建" if index_created else "向量索引已确认"
    step("collection", "completed", f"collection 已就绪并加载；{index_message}；维度 {dim}")

    step("persist", "processing", "正在写入文本片段和向量")
    count = insert_chunks(doc_id, filename, chunks, replace=False,
                          embedding_model=embedding_model, collection_name=target_collection,
                          vectors=vectors, provenance=provenance,
                          title=os.path.splitext(filename)[0],
                          url=f"minio://{target_bucket}/{object_key}")
    step("persist", "completed", f"已写入 {count} 条记录")
    with connection() as db:
        db.execute("UPDATE documents SET object_key=?,status='ready',chunks=?,chunk_size=?,chunk_overlap=?,embedding_model=?,collection_name=?,engine=?,bucket=? WHERE id=?",
                   (object_key, count, chunk_size, chunk_overlap, target_embedding,
                    target_collection, engine, target_bucket, doc_id))
    logger.info("Document indexed doc_id=%s chunks=%d chunk_size=%d overlap=%d converter=%s engine=%s",
                doc_id, count, chunk_size, chunk_overlap, converter, engine)
    if task_id:
        update_ingest_task(task_id, "persist", "completed", f"已写入 {count} 条记录",
                           task_status="processing", document_id=doc_id)

    # The native engine owns this document outright; the graph stage is
    # recorded as skipped so the task does not look half-finished.
    if task_id:
        update_ingest_task(task_id, "lightrag", "skipped", "当前文档由 rag-workbench 原生引擎切分",
                           task_status="completed", document_id=doc_id)
    return {"id": doc_id, "name": filename, "status": "ready", "chunks": count,
            "chunk_size": chunk_size, "chunk_overlap": chunk_overlap, "duplicate": False,
            "converter": converter, "engine": engine, "bucket": target_bucket,
            "collection_name": target_collection}


def _ingest_lightrag(*, doc_id: str, filename: str, document: dict, text: str,
                     object_key: str, bucket: str, collection: str,
                     embedding_model: str, chunk_size: int, chunk_overlap: int,
                     step, task_id: str | None) -> dict:
    """LightRAG branch: its own chunker, its own bucket/collection/graph.

    No vector is produced here — LightRAG embeds internally through the same
    model bridge — so the native embedding and persist steps record `skipped`
    instead of looking like they silently did nothing.
    """
    from rag_workbench.services import lightrag_ingest
    if not text.strip():
        raise ValueError("No text was extracted from the uploaded document")
    from rag_workbench.proxy.dispatch import ingest_is_remote
    if ingest_is_remote():
        return _ingest_lightrag_remote(
            doc_id=doc_id, filename=filename, text=text, object_key=object_key,
            bucket=bucket, collection=collection, embedding_model=embedding_model,
            chunk_size=chunk_size, chunk_overlap=chunk_overlap, step=step,
            task_id=task_id, document=document)
    lightrag_ingest.require_lightrag()
    step("split", "completed", "文本已提取；切分与向量化交给 LightRAG 处理")
    for key, message in (("embedding", "由 LightRAG 内部调用同一 Embedding 模型"),
                         ("collection", f"由 LightRAG 管理 collection：{collection}"),
                         ("persist", "由 LightRAG 写入向量与图谱")):
        step(key, "skipped", message)

    step("lightrag", "processing", "正在写入 LightRAG 图谱索引")
    try:
        result = lightrag_ingest.index_document_lightrag(
            doc_id, filename, document,
            # The request's chunk fields carry the *chosen engine's* unit, so
            # for LightRAG they are token counts.
            chunk_token_size=chunk_size,
            chunk_overlap_token_size=chunk_overlap,
            progress=lambda key, message: step(key, "processing", message))
    except Exception as exc:
        # The original is durable in the LightRAG bucket; only the index is
        # missing, and that is rebuildable by re-indexing.
        with connection() as db:
            db.execute("UPDATE documents SET object_key=?,status='error',error=?,chunk_size=?,chunk_overlap=?,"
                       "embedding_model=?,collection_name=?,engine=?,bucket=? WHERE id=?",
                       (object_key, str(exc)[:2000], chunk_size, chunk_overlap,
                        embedding_model, collection, "lightrag", bucket, doc_id))
        step("lightrag", "failed", f"LightRAG 索引失败：{str(exc)[:200]}")
        if task_id:
            update_ingest_task(task_id, "lightrag", "failed", str(exc)[:300],
                               task_status="failed", error=str(exc)[:2000], document_id=doc_id)
        raise

    count = int(result.get("chunks") or 0)
    # LightRAG may clamp the token limits it actually used; record those, since
    # the row's chunk fields are what a later rebuild and the UI report.
    applied_size = int(result.get("chunk_token_size") or chunk_size)
    applied_overlap = int(result.get("chunk_overlap_token_size")
                          if result.get("chunk_overlap_token_size") is not None
                          else chunk_overlap)
    step("lightrag", "completed", f"LightRAG 已写入 {count} 个片段与图谱")
    with connection() as db:
        db.execute("UPDATE documents SET object_key=?,status='ready',chunks=?,chunk_size=?,chunk_overlap=?,"
                   "embedding_model=?,collection_name=?,engine=?,bucket=? WHERE id=?",
                   (object_key, count, applied_size, applied_overlap, embedding_model,
                    result.get("collection") or collection, "lightrag", bucket, doc_id))
    if task_id:
        update_ingest_task(task_id, "lightrag", "completed",
                           f"LightRAG 已写入 {count} 个片段与图谱",
                           task_status="completed", document_id=doc_id)
    logger.info("Document indexed via LightRAG doc_id=%s chunks=%d collection=%s bucket=%s "
                "token_size=%d overlap=%d",
                doc_id, count, result.get("collection") or collection, bucket,
                applied_size, applied_overlap)
    return {"id": doc_id, "name": filename, "status": "ready", "chunks": count,
            "chunk_size": applied_size, "chunk_overlap": applied_overlap,
            "duplicate": False,
            "converter": (document.get("source") or {}).get("converter", ""),
            "engine": "lightrag", "bucket": bucket,
            "collection_name": result.get("collection") or collection,
            "lightrag": result, "lightrag_error": ""}


def ingest(path: str, filename: str, raw: bytes, content_type: str,
           chunk_size: int | None = None, chunk_overlap: int | None = None,
           *, task_id: str | None = None, embedding_model: str | None = None,
           collection_name: str | None = None, engine: str | None = None,
           lightrag: bool = False, chunk_only: bool = False) -> dict:
    """Parse and either index the document or only store its chunk set.

    `chunk_only=True` stops after splitting (`build_chunk_set`), leaving the
    row `chunked` for a later `materialize_document` call.
    """
    from rag_workbench.services import engines
    engine = (engines.ENGINE_LIGHTRAG
              if lightrag else engines.normalize_engine(engine or settings.default_engine))
    chunk_size, chunk_overlap = _engine_chunk_defaults(
        engine, chunk_size, chunk_overlap)
    if engine == engines.ENGINE_NATIVE:
        # Validate even when the file hash already exists. LightRAG does its own
        # token chunking, so the character limits only apply to the native engine.
        split_text("validation", chunk_size, chunk_overlap)
    else:
        # LightRAG's own bound (MIN_CHUNK_TOKEN_SIZE) applies before anything is
        # parsed; a misconfigured token limit should fail on upload, not after.
        from rag_workbench.split_plane import chunking
        if chunk_size < chunking.MIN_LIGHTRAG_CHUNK_TOKENS or chunk_overlap < 0 \
                or chunk_overlap >= chunk_size:
            raise ValueError(
                f"chunk_size must be at least {chunking.MIN_LIGHTRAG_CHUNK_TOKENS} "
                "tokens and chunk_overlap smaller than chunk_size")
    doc_id = uuid.uuid4().hex
    def step(key: str, status: str, message: str):
        if task_id:
            update_ingest_task(task_id, key, status, message,
                               task_status="processing", document_id=doc_id)
        logger.info("Ingest step task_id=%s doc_id=%s engine=%s step=%s status=%s message=%s",
                    task_id, doc_id, engine, key, status, message)

    step("upload", "completed", f"已接收文件，大小 {len(raw)} 字节")
    digest = content_hash(raw)
    object_key = document_key(doc_id, filename)
    bucket = engines.minio_bucket(engine)
    with connection() as db:
        existing = db.execute(
            "SELECT id,name,status,chunks,chunk_size,chunk_overlap,object_key,engine,bucket "
            "FROM documents WHERE sha256=? ORDER BY created_at DESC LIMIT 1",
            (digest,)).fetchone()
        # A document already indexed by the *other* engine is not a duplicate:
        # the point of the engine choice is a separate index, so it is indexed
        # again into the requested engine's stores.
        # In chunk-only mode a `chunked` row of the same engine is reusable too:
        # the request is "split this again", not "index it again".
        reusable_status = {"ready", "chunked"} if chunk_only else {"ready"}
        if existing and existing["status"] in reusable_status \
                and engines.document_engine(existing) == engine:
            logger.info("Duplicate document skipped name=%s existing_doc_id=%s engine=%s",
                        filename, existing["id"], engine)
            if task_id:
                for key, label in [("minio", "原文件已存在于 MinIO"), ("split", "复用已处理文档"),
                                   ("embedding", "复用已有向量"), ("collection", "复用现有 collection"),
                                   ("persist", "跳过重复写入"), ("lightrag", "复用已有索引")]:
                    update_ingest_task(task_id, key, "skipped", label)
                update_ingest_task(task_id, "upload", "completed", "检测到重复文件，复用现有文档",
                                   task_status="completed", document_id=existing["id"])
            return dict(existing) | {"duplicate": True}
        if existing and existing["status"] not in reusable_status:
            doc_id = existing["id"]
            object_key = existing["object_key"] or object_key
            db.execute("UPDATE documents SET name=?,status='processing',chunks=0,error=NULL,chunk_size=?,chunk_overlap=?,embedding_model=?,collection_name=?,engine=?,bucket=? WHERE id=?",
                       (filename, chunk_size, chunk_overlap, embedding_model or settings.embedding_model,
                        collection_name or engines.collection_name(engine), engine, bucket, doc_id))
        else:
            db.execute("INSERT INTO documents(id,name,object_key,sha256,status,created_at,chunk_size,chunk_overlap,embedding_model,collection_name,engine,bucket) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                       (doc_id, filename, object_key, digest, "processing", datetime.now(timezone.utc).isoformat(),
                        chunk_size, chunk_overlap, embedding_model or settings.embedding_model,
                        collection_name or engines.collection_name(engine), engine, bucket))
    try:
        if chunk_only:
            return build_chunk_set(doc_id=doc_id, filename=filename, path=path,
                                   raw=raw, content_type=content_type,
                                   chunk_size=chunk_size,
                                   chunk_overlap=chunk_overlap, task_id=task_id,
                                   embedding_model=embedding_model, engine=engine)
        return ingest_document(doc_id=doc_id, filename=filename, path=path, raw=raw,
                               content_type=content_type, chunk_size=chunk_size,
                               chunk_overlap=chunk_overlap, task_id=task_id,
                               embedding_model=embedding_model, collection_name=collection_name,
                               engine=engine)
    except Exception as exc:
        with connection() as db:
            db.execute("UPDATE documents SET status='error',error=? WHERE id=?", (str(exc)[:2000], doc_id))
        logger.exception("Document %s failed doc_id=%s name=%s",
                         "chunking" if chunk_only else "indexing", doc_id, filename)
        if task_id:
            from rag_workbench.core.usage_store import get_ingest_task
            task = get_ingest_task(task_id)
            failed_step = task["current_step"] if task else "persist"
            update_ingest_task(task_id, failed_step, "failed", str(exc)[:300],
                               task_status="failed", error=str(exc)[:2000], document_id=doc_id)
        raise


def _carry_over_provenance(doc_id: str, collection_name: str,
                           chunks: list[str]) -> list[dict] | None:
    """Reuse page/section recorded for this document's previous chunks.

    Matched by chunk text, so an unchanged chunk keeps its citation and a chunk
    whose text changed gets `None` rather than a stale page number. Returns
    `None` when nothing can be recovered, which leaves provenance unset.
    """
    try:
        from rag_workbench.runtime import runtime
        previous = [hit for hit in
                    runtime().vectors().document_chunks(collection_name, doc_id)]
    except Exception as exc:
        logger.warning("Provenance carry-over skipped doc_id=%s error=%s", doc_id, exc)
        return None
    by_text = {hit.content: hit for hit in previous if hit.content}
    return [{"page": (by_text.get(chunk).page if by_text.get(chunk) else None),
             "section": ((by_text.get(chunk).metadata or {}).get("section")
                         if by_text.get(chunk) else None)}
            for chunk in chunks]


def reindex_document(doc_id: str, chunk_size: int, chunk_overlap: int) -> dict:
    """Rebuild a document's index from its stored original.

    A LightRAG document is re-indexed through LightRAG: the request's
    `chunk_size` / `chunk_overlap` are the chosen engine's unit, so for a
    LightRAG row they are **token** limits and are handed to LightRAG's chunker
    for this rebuild (and recorded as such on the row).
    """
    from rag_workbench.services import engines
    with connection() as db:
        row = db.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
    if not row:
        raise KeyError(doc_id)
    engine = engines.document_engine(row)
    bucket = row["bucket"] or engines.minio_bucket(engine)
    # 原件下载到临时文件后重新解析，保证原始文件始终作为事实来源。
    from rag_workbench.core import object_store
    os.makedirs(settings.upload_dir, exist_ok=True)
    temp_path = os.path.join(settings.upload_dir, f"reindex-{doc_id}-{os.path.basename(row['name'])}")
    try:
        with open(temp_path, "wb") as handle:
            handle.write(object_store.get_bytes(row["object_key"], bucket))
        document = parse_document(temp_path, row["name"])
        if engine == engines.ENGINE_LIGHTRAG:
            result = _reindex_lightrag(row, document, bucket,
                                       chunk_size, chunk_overlap)
            count = int(result.get("chunks") or 0)
            with connection() as db:
                db.execute("UPDATE documents SET status='ready',chunks=?,chunk_size=?,chunk_overlap=?,"
                           "collection_name=?,error=NULL WHERE id=?",
                           (count, chunk_size, chunk_overlap,
                            result.get("collection") or row["collection_name"], doc_id))
            return {"id": doc_id, "name": row["name"], "status": "ready", "chunks": count,
                    "chunk_size": chunk_size, "chunk_overlap": chunk_overlap,
                    "engine": engine, "collection_name": result.get("collection")}
        text = convert_document(temp_path, row["name"])
        chunks = split_text(text, chunk_size, chunk_overlap)
        if not chunks:
            raise ValueError("No text was extracted from the document")
        embedding_model = row["embedding_model"] or settings.embedding_model
        collection_name = row["collection_name"] or settings.collection
        # Re-indexing an original re-parses it as plain text, so there is no page
        # structure to derive provenance from. Carry over what the previous
        # chunks recorded rather than blanking it out: the page a chunk came from
        # does not change just because it was re-chunked.
        provenance = _carry_over_provenance(doc_id, collection_name, chunks)
        count = insert_chunks(doc_id, row["name"], chunks, replace=True,
                              embedding_model=embedding_model, collection_name=collection_name,
                              provenance=provenance)
        with connection() as db:
            db.execute("UPDATE documents SET status='ready',chunks=?,chunk_size=?,chunk_overlap=?,error=NULL WHERE id=?",
                       (count, chunk_size, chunk_overlap, doc_id))
        return {"id": doc_id, "name": row["name"], "status": "ready", "chunks": count,
                "chunk_size": chunk_size, "chunk_overlap": chunk_overlap,
                "engine": engine}
    except Exception as exc:
        with connection() as db:
            db.execute("UPDATE documents SET status='error',error=? WHERE id=?", (str(exc)[:2000], doc_id))
        raise
    finally:
        if os.path.exists(temp_path):
            os.unlink(temp_path)


def _ingest_lightrag_remote(*, doc_id: str, filename: str, text: str,
                            object_key: str, bucket: str, collection: str,
                            embedding_model: str, chunk_size: int,
                            chunk_overlap: int, step, task_id: str | None,
                            document: dict) -> dict:
    """Write through `rag-ingest`, which owns the engines.

    The text is staged first: the service indexes a staged document, exactly as
    it does for the split page, so there is one definition of what a document to
    index looks like rather than a second one shaped for this path.
    """
    from rag_workbench.proxy.client import ServiceError, ingest_client
    from rag_workbench.shared import staging

    step("split", "completed", "文本已提取；切分与向量化交给 LightRAG 处理")
    for key, message in (("embedding", "由 LightRAG 内部调用同一 Embedding 模型"),
                         ("collection", f"由 LightRAG 管理 collection：{collection}"),
                         ("persist", "由 LightRAG 写入向量与图谱")):
        step(key, "skipped", message)
    step("lightrag", "processing", "正在写入 LightRAG 图谱索引")

    try:
        staging.save_chunkset(doc_id, chunks=[], text=text,
                              manifest={"filename": filename,
                                        "chunker": "lightrag",
                                        "chunk_size": chunk_size,
                                        "chunk_overlap": chunk_overlap})
        result = ingest_client().request(
            "POST", "/v1/index/text",
            json={"doc_id": doc_id, "filename": filename,
                  "targets": {"minio": True, "milvus": True, "neo4j": True,
                              "bucket": bucket}})
    except (ServiceError, staging.StagingError) as exc:
        with connection() as db:
            db.execute("UPDATE documents SET object_key=?,status='error',error=?,"
                       "engine='lightrag',bucket=? WHERE id=?",
                       (object_key, str(exc)[:2000], bucket, doc_id))
        step("lightrag", "failed", f"LightRAG 索引失败：{str(exc)[:200]}")
        if task_id:
            update_ingest_task(task_id, "lightrag", "failed", str(exc)[:300],
                               task_status="failed", error=str(exc)[:2000],
                               document_id=doc_id)
        raise

    count = int(result.get("chunks") or 0)
    step("lightrag", "completed", f"LightRAG 已写入 {count} 个片段与图谱")
    with connection() as db:
        db.execute("UPDATE documents SET object_key=?,status='ready',chunks=?,"
                   "chunk_size=?,chunk_overlap=?,embedding_model=?,collection_name=?,"
                   "engine=?,bucket=? WHERE id=?",
                   (object_key, count, chunk_size, chunk_overlap, embedding_model,
                    result.get("collection") or collection, "lightrag", bucket, doc_id))
    if task_id:
        update_ingest_task(task_id, "lightrag", "completed",
                           f"LightRAG 已写入 {count} 个片段与图谱",
                           task_status="completed", document_id=doc_id)
    return {"id": doc_id, "name": filename, "status": "ready", "chunks": count,
            "chunk_size": chunk_size, "chunk_overlap": chunk_overlap,
            "duplicate": False,
            "converter": (document.get("source") or {}).get("converter", ""),
            "engine": "lightrag", "bucket": bucket,
            "collection_name": result.get("collection") or collection}


def _reindex_lightrag(row, document: dict, bucket: str,
                      chunk_token_size: int, chunk_overlap_token_size: int) -> dict:
    """Delete the old graph contributions, then index the document again."""
    from rag_workbench.proxy.dispatch import ingest_is_remote
    from rag_workbench.services import lightrag_ingest
    doc_id = row["id"]
    try:
        if ingest_is_remote():
            from rag_workbench.proxy.client import ServiceError, ingest_client
            try:
                ingest_client().request("DELETE", f"/v1/documents/{doc_id}")
            except ServiceError as exc:
                if exc.status != 404:
                    raise
        else:
            lightrag_ingest.delete_document(doc_id)
    except Exception as exc:
        # Not found is fine (a previous attempt failed before writing); any
        # other failure is reported so the old and new chunks are not mixed.
        logger.warning("LightRAG old index not deleted doc_id=%s error=%s", doc_id, exc)
    result = lightrag_ingest.index_document_lightrag(
        doc_id, row["name"], document,
        chunk_token_size=chunk_token_size,
        chunk_overlap_token_size=chunk_overlap_token_size)
    logger.info("Document reindexed via LightRAG doc_id=%s chunks=%s bucket=%s tokens=%d/%d",
                doc_id, result.get("chunks"), bucket,
                chunk_token_size, chunk_overlap_token_size)
    return result


def delete_document(doc_id: str) -> None:
    from rag_workbench.services import engines
    with connection() as db:
        row = db.execute("SELECT object_key,collection_name,engine,bucket,chunkset_key "
                         "FROM documents WHERE id=?",
                         (doc_id,)).fetchone()
    if not row:
        raise KeyError(doc_id)
    engine = engines.document_engine(row)
    bucket = row["bucket"] or engines.minio_bucket(engine)
    if row["chunkset_key"]:
        from rag_workbench.split_plane import chunksets
        chunksets.remove_chunkset(doc_id, bucket)
    if engine == engines.ENGINE_LIGHTRAG:
        from rag_workbench.proxy.dispatch import ingest_is_remote
        try:
            if ingest_is_remote():
                from rag_workbench.proxy.client import ServiceError, ingest_client
                try:
                    ingest_client().request("DELETE", f"/v1/documents/{doc_id}")
                except ServiceError as exc:
                    if exc.status != 404:
                        raise
            else:
                from rag_workbench.services import lightrag_ingest
                lightrag_ingest.delete_document(doc_id)
        except Exception as exc:
            # The original and the row still go; say so rather than leaving a
            # half-deleted document the user believes is gone.
            logger.warning("LightRAG index deletion failed doc_id=%s error=%s", doc_id, exc)
    else:
        delete_document_vectors(doc_id, row["collection_name"] or settings.collection)
    # Conversion-linked documents reuse the conversion's original file; keep
    # that object so the conversion record can still be downloaded/re-indexed.
    # The LightRAG mirror is a per-document copy, so it is always removed.
    native_bucket = settings.minio_bucket
    if engine == engines.ENGINE_LIGHTRAG and bucket != native_bucket:
        if row["object_key"]:
            remove_file(row["object_key"], bucket)
    elif not (row["object_key"] or "").startswith("conversions/"):
        remove_file(row["object_key"], bucket)
    with connection() as db:
        db.execute("DELETE FROM documents WHERE id=?", (doc_id,))
        db.execute("UPDATE conversions SET document_id=NULL WHERE document_id=?", (doc_id,))
