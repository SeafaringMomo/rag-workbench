"""Chat, embedding and LightRAG routes.

Two retrieval engines answer here: `native` (chunk store + chat) and `lightrag`
(graph index). Model selection is resolved per request so the settings page takes
effect without a restart.
"""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from rag_workbench.api import runtime
from rag_workbench.api.model_guard import validate_model_selection
from rag_workbench.config import settings
from rag_workbench.core.model_registry import registry
from rag_workbench.core import usage_scope
from rag_workbench.core.usage_store import get_setting
from rag_workbench.services import lightrag_engine
from rag_workbench.ingest_plane.chat import answer

router = APIRouter()


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=30000)
    use_rag: bool = False
    top_k: int = Field(default=5, ge=1, le=30)
    temperature: float | None = Field(default=None, ge=0, le=2)
    max_tokens: int | None = Field(default=None, ge=1)
    chat_model: str | None = None
    embedding_model: str | None = None
    collection_name: str | None = None
    # "native" uses the workbench chunk store; "lightrag" uses the graph index.
    engine: str = Field(default="native", pattern="^(native|lightrag)$")
    lightrag_mode: str = Field(default="mix", pattern="^(local|global|hybrid|naive|mix)$")
    # Completed question/answer turns. Only LightRAG forwards them to the
    # answering LLM; the native branch builds its own single-turn prompt.
    conversation_history: list[dict[str, str]] = Field(default_factory=list, max_length=40)


class EmbedRequest(BaseModel):
    text: str = Field(min_length=1, max_length=30000)


@router.post("/api/chat")
async def chat(req: ChatRequest):
    try:
        history = _clean_history(req.conversation_history)
        with usage_scope.scoped(usage_scope.DOMAIN_CHAT):
            if req.engine == "lightrag":
                return await _lightrag_chat(req, history)
            if req.use_rag:
                chat_model = req.chat_model or get_setting("chat_model", settings.chat_model)
                embedding_model = req.embedding_model or get_setting("embedding_model", settings.embedding_model)
                validate_model_selection(chat_model, embedding_model)
                result = answer(req.message, req.top_k, req.temperature, req.max_tokens,
                                chat_model, embedding_model, req.collection_name or settings.collection,
                                conversation_history=history)
                return {"model": chat_model, "embedding_model": embedding_model, **result}
            options = {}
            if req.temperature is not None:
                options["temperature"] = req.temperature
            if req.max_tokens is not None:
                options["max_tokens"] = req.max_tokens
            chat_model = req.chat_model or get_setting("chat_model", settings.chat_model)
            if chat_model not in {m.name for m in settings.models
                                  if m.category.lower() in {"deepseek", "chat", "llm"}}:
                raise HTTPException(422, "Selected chat model is not configured as a chat model")
            result = registry.chat(chat_model, [*history, {"role": "user", "content": req.message}],
                                   task="chat", **options)
            return {"model": chat_model, "answer": result.choices[0].message.content,
                    "usage": result.usage.model_dump() if result.usage else None, "sources": []}
    except HTTPException:
        raise
    except Exception as exc:
        runtime.logger.exception("Chat failed")
        raise HTTPException(502, str(exc)) from exc


async def _lightrag_chat(req: ChatRequest, history: list[dict[str, str]]) -> dict:
    """Answer through the LightRAG graph index, with sources and entities.

    LightRAG is synchronous from our side (it owns a loop thread), so the call
    runs in a worker thread to keep the request loop free while extraction or a
    long retrieval is in flight. `answer_with_sources` is used rather than the
    plain query so the response carries the same `sources` shape the native
    engine returns.
    """
    chat_model = req.chat_model or get_setting("chat_model", settings.chat_model)
    embedding_model = req.embedding_model or get_setting("embedding_model", settings.embedding_model)
    validate_model_selection(chat_model, embedding_model)
    engine = lightrag_engine.get_engine()
    try:
        result = await asyncio.wait_for(
            asyncio.to_thread(engine.answer_with_sources, req.message,
                              mode=req.lightrag_mode,
                              top_k=min(max(req.top_k * 10, 20), 200),
                              chunk_top_k=req.top_k,
                              conversation_history=history),
            timeout=300)
    except lightrag_engine.LightRAGUnavailable as exc:
        raise HTTPException(503, str(exc)) from exc
    return {"model": chat_model, "embedding_model": embedding_model,
            "engine": "lightrag", "mode": req.lightrag_mode,
            "answer": result.get("answer", ""),
            "sources": result.get("sources", []),
            "entities": result.get("entities", [])}


def _clean_history(history: list[dict[str, str]]) -> list[dict[str, str]]:
    """Keep only user/assistant turns with non-empty text.

    The client already trims incomplete turns, but the API is public: a bad
    role or an empty answer would be forwarded to the answering model as
    context and could derail it, so it is filtered here as well.
    """
    cleaned = []
    for message in history or []:
        role = str(message.get("role", "")).strip().lower()
        content = str(message.get("content", "")).strip()
        if role in {"user", "assistant"} and content:
            cleaned.append({"role": role, "content": content[:8000]})
    return cleaned[-20:]


@router.post("/api/lightrag/status")
async def lightrag_status():
    """Report the LightRAG index configuration without starting it."""
    engine = lightrag_engine.get_engine()
    try:
        binding = engine.binding
    except Exception as exc:
        raise HTTPException(503, f"LightRAG is unavailable: {exc}") from exc
    return {"started": engine._started, **{
        "chat_model": binding.chat_model,
        "embedding_model": binding.embedding_model,
        "embedding_dim": binding.embedding_dim,
        "vector_storage": engine.vector_storage or "default",
        "working_dir": str(engine.working_dir),
        "workspace": engine.workspace,
        "collections": engine.collection_names(),
        "graph_storage": engine.graph_storage or "default",
    }}


@router.post("/api/embed")
async def embed(req: EmbedRequest):
    try:
        vectors = registry.embed([req.text])
        return {"model": settings.embedding_model, "dimensions": len(vectors[0]),
                "preview": vectors[0][:8]}
    except Exception as exc:
        raise HTTPException(502, str(exc)) from exc
