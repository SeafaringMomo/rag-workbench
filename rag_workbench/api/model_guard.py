"""Model selection shared by the chat and settings routes.

`validate_model_selection` is imported by two routers, so it lives here rather
than in one of them to avoid an import between siblings.
"""
from __future__ import annotations

from fastapi import HTTPException

from rag_core.config import settings


def validate_model_selection(chat_model: str, embedding_model: str) -> None:
    """Reject a model the picker never offered, with the same 422 the UI expects."""
    chat_models = {m.name for m in settings.models if m.api_style.lower() in {"chat"}}
    embedding_models = {m.name for m in settings.models if m.api_style.lower() in {"embedding"}}
    if chat_model not in chat_models:
        raise HTTPException(422, "Selected chat model is not configured as a chat model")
    if embedding_model not in embedding_models:
        raise HTTPException(422, "Selected embedding model is not configured as an embedding model")
