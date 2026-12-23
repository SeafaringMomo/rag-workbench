"""Chat, embedding and LightRAG-status routes.

Two retrieval engines answer through one endpoint: `native` (chunk store + chat)
and `lightrag` (graph index). The engine and the index live in `rag-ingest`, so
`/api/chat` and `/api/lightrag/status` are thin HTTP forwards to that service —
building an engine here would be a second instance on the same namespace.

`/api/embed` is the exception: embedding is a pure model call (no engine, no
storage), so it stays in this process against `rag_core.model_registry`.

The frontend's `ChatRequest` shape is pinned by `webui/src/api/types.ts`; the
mapping below is what carries it to the service's `QueryRequest`.
"""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from rag_core.config import settings
from rag_core.model_registry import registry
from rag_core.proxy.client import ServiceError, ingest_client
from rag_core.usage_store import get_setting
from rag_workbench.api.model_guard import validate_model_selection

router = APIRouter()

# A native answer runs a retrieval plus a generation; a LightRAG answer may run
# entity extraction. Both are bounded so a stuck service does not hold a slot
# for the whole `SERVICE_CALL_TIMEOUT` (30 minutes).
_QUERY_TIMEOUT = 300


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
        if req.engine == "lightrag" or req.use_rag:
            return await _forward_query(req, history)
        return _plain_chat(req, history)
    except HTTPException:
        raise
    except ServiceError as exc:
        raise _service_http_error(exc) from exc
    except Exception as exc:  # pragma: no cover - defensive
        raise HTTPException(502, str(exc)) from exc


async def _forward_query(req: ChatRequest, history: list[dict[str, str]]) -> dict:
    """Ask `rag-ingest`'s `/v1/query`, mapping `ChatRequest` → `QueryRequest`.

    Both engines reach retrieval here; the service is where the index and the
    engine live. The service already reports `model` and `usage` in both
    branches, so the body comes back unchanged apart from the engine/mode echo
    the chat page renders. The service call is blocking (`httpx` sync client),
    so it runs in a worker thread and is bounded: extraction or a long retrieval
    must not hold the request loop.
    """
    chat_model = _resolve_chat_model(req.chat_model)
    embedding_model = _resolve_embedding_model(req.embedding_model)
    validate_model_selection(chat_model, embedding_model)
    payload: dict = {
        "message": req.message,
        "engine": req.engine,
        "top_k": req.top_k,
        "temperature": req.temperature,
        "max_tokens": req.max_tokens,
        "chat_model": chat_model,
        "embedding_model": embedding_model,
        "collection_name": req.collection_name,
        "conversation_history": history,
    }
    if req.engine == "lightrag":
        # The graph retriever is asked for a wider candidate pool than it
        # returns; `chunk_top_k` is how many of them end up in the answer.
        payload["mode"] = req.lightrag_mode
        payload["top_k"] = min(max(req.top_k * 10, 20), 200)
        payload["chunk_top_k"] = req.top_k
    try:
        result = await asyncio.wait_for(
            asyncio.to_thread(lambda: ingest_client().request(
                "POST", "/v1/query", json=payload)),
            timeout=_QUERY_TIMEOUT)
    except asyncio.TimeoutError:
        raise HTTPException(504, "The chat request timed out") from None
    if req.engine == "lightrag":
        return {**result, "engine": "lightrag", "mode": req.lightrag_mode}
    return result


def _plain_chat(req: ChatRequest, history: list[dict[str, str]]) -> dict:
    """Answer with no retrieval, `use_rag=false`.

    This is a pure model call (a registry `chat`), so it stays in this process
    for the same reason `/api/embed` does. The service has no plain-answer mode,
    and inventing one would make the chat page pay for a retrieval it asked to
    skip.
    """
    options = {}
    if req.temperature is not None:
        options["temperature"] = req.temperature
    if req.max_tokens is not None:
        options["max_tokens"] = req.max_tokens
    chat_model = _resolve_chat_model(req.chat_model)
    if chat_model not in {m.name for m in settings.models
                          if m.category.lower() in {"deepseek", "chat", "llm"}}:
        raise HTTPException(422, "Selected chat model is not configured as a chat model")
    result = registry.chat(chat_model, [*history, {"role": "user", "content": req.message}],
                           task="chat", **options)
    return {"model": chat_model, "answer": result.choices[0].message.content,
            "usage": result.usage.model_dump() if result.usage else None,
            "sources": []}


@router.post("/api/lightrag/status")
async def lightrag_status():
    """Report the LightRAG index configuration without starting it.

    `rag-ingest` owns the engine, so the report comes from there; asking here
    would start a second instance just to describe it.
    """
    try:
        return await asyncio.to_thread(
            lambda: ingest_client().request("GET", "/v1/graph/status"))
    except ServiceError as exc:
        raise _service_http_error(exc, prefix="LightRAG is unavailable") from exc


@router.post("/api/embed")
async def embed(req: EmbedRequest):
    try:
        embedding_model = _resolve_embedding_model(None)
        vectors = registry.embed([req.text], embedding_model)
        return {"model": embedding_model, "dimensions": len(vectors[0]),
                "preview": vectors[0][:8]}
    except Exception as exc:
        raise HTTPException(502, str(exc)) from exc


def _resolve_chat_model(asked: str | None) -> str:
    """The chat model an answer must use: the request's, else the saved one.

    A model saved on the settings page lives in this process's `app_settings`
    ledger, and it must win over the `.env` default — the picker exists so a
    saved value takes effect without a restart. Falling back to
    `settings.chat_model` directly ignored the saved value and, worse, forwarded
    the `.env` name to the ingest service, overriding its own `ingest-model`.
    """
    return asked or get_setting("chat_model", settings.chat_model)


def _resolve_embedding_model(asked: str | None) -> str:
    """As `_resolve_chat_model`, for the embedding model."""
    return asked or get_setting("embedding_model", settings.embedding_model)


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


def _service_http_error(exc: ServiceError, *, prefix: str = "") -> HTTPException:
    """Map a service failure onto a status the chat page can show.

    A 4xx the service chose (409 for a model/index mismatch, 422 for a bad
    request) is carried through: it is a conflict the user can act on, and a
    502 would hide the sentence that names it. A 503 stays a 503 (LightRAG is
    genuinely unavailable); anything else — a 5xx, a timeout, no answer at all —
    becomes a 502 with the service's detail, never a bare 500.
    """
    detail = prefix or str(exc)
    if exc.status in {400, 409, 422}:
        return HTTPException(exc.status, exc.detail or str(exc))
    if exc.status == 503:
        return HTTPException(503, detail)
    return HTTPException(502, exc.detail or str(exc))
