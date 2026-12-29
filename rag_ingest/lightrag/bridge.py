"""Bridge LightRAG's I/O contracts onto the workbench's model registry.

LightRAG expects two callables:

* `llm_model_func(prompt, system_prompt=..., **kwargs) -> str`
* an `EmbeddingFunc` whose wrapped callable returns a 2-D `(len(texts), dim)`
  array, in input order.

The workbench already owns an OpenAI-compatible client, so the bridge routes
through `registry` instead of configuring a second one. That keeps token usage
accounting, model selection and error handling in one place, and means the
workbench's model settings page applies to LightRAG runs too.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable

import numpy as np

from rag_core.config import settings
from rag_core.model_registry import registry
from rag_core.usage_store import record_usage

logger = logging.getLogger(__name__)

# LightRAG's extraction prompts expect compact, label-prefixed output; a model
# that reasons at length about the prompt before answering produces unusable
# extraction results, so temperature stays at the provider default unless set.
DEFAULT_TASK = "lightrag"


@dataclass(frozen=True)
class LightRAGModelBinding:
    """The callables LightRAG needs, resolved from the workbench settings."""

    llm_model_func: Callable[..., Any]
    embedding_func: Any            # lightrag.utils.EmbeddingFunc
    chat_model: str
    embedding_model: str
    embedding_dim: int


def _extract_text(response: Any) -> str:
    """Plain text of a chat completion, tolerating providers that return None."""
    choices = getattr(response, "choices", None) or []
    if not choices:
        raise RuntimeError("chat completion returned no choices")
    content = getattr(choices[0].message, "content", None)
    if content is None:
        reasoning = getattr(choices[0].message, "reasoning_content", None)
        return reasoning or ""
    return content


def make_llm_func(chat_model: str | None = None, task: str = DEFAULT_TASK,
                  temperature: float | None = None) -> Callable[..., Any]:
    """`llm_model_func` backed by the workbench registry.

    Accepts and ignores the keyword arguments LightRAG passes (`max_tokens`,
    `response_format`, `keyword_extraction`, ...) so a model that rejects one of
    them does not fail the whole extraction run; only the arguments the
    registry forwards explicitly are sent.
    """
    model = chat_model or settings.chat_model

    async def llm_model_func(prompt: str, system_prompt: str | None = None,
                             history_messages: list[dict] | None = None,
                             **kwargs: Any) -> str:
        messages: list[dict] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.extend(history_messages or [])
        messages.append({"role": "user", "content": prompt})
        options: dict[str, Any] = {}
        if temperature is not None:
            options["temperature"] = temperature
        response = registry.chat(model, messages, task=task, **options)
        return _extract_text(response)

    return llm_model_func


def make_embedding_func(embedding_model: str | None = None,
                        embedding_dim: int | None = None):
    """`EmbeddingFunc` backed by the workbench registry.

    The dimension is probed from the provider on first use when it is not
    configured, because LightRAG sizes its Milvus collections from it and a
    wrong value would only surface as a confusing insert failure later.
    """
    from lightrag.utils import EmbeddingFunc

    model = embedding_model or settings.embedding_model
    declared = embedding_dim or settings.embedding_dimension

    if not declared:
        # One probe at build time; the embedding cost is a few tokens.
        declared = len(registry.embed(["dimension probe"], model)[0])
        logger.info("Probed embedding dimension model=%s dimension=%d", model, declared)

    async def embed(texts: list[str], context: str | None = None,
                    **kwargs: Any) -> np.ndarray:
        if not texts:
            return np.zeros((0, declared), dtype=np.float32)
        vectors = registry.embed(list(texts), model)
        array = np.asarray(vectors, dtype=np.float32)
        if array.ndim != 2 or array.shape[0] != len(texts):
            raise ValueError(
                f"embedding returned shape {array.shape} for {len(texts)} inputs")
        if array.shape[1] != declared:
            raise ValueError(
                f"embedding model {model} returned {array.shape[1]} dimensions, "
                f"expected {declared}; update EMBEDDING_DIMENSION or rebuild the index")
        return array

    # LightRAG splits long inputs by this limit and declares it to the indexing
    # pipeline; 8192 matches the bge-m3 class of models the workbench targets.
    return EmbeddingFunc(embedding_dim=declared, max_token_size=8192,
                         model_name=model, func=embed)


def build_binding(chat_model: str | None = None,
                  embedding_model: str | None = None,
                  embedding_dim: int | None = None) -> LightRAGModelBinding:
    resolved_embedding = embedding_model or settings.embedding_model
    embedding_func = make_embedding_func(resolved_embedding, embedding_dim)
    return LightRAGModelBinding(
        llm_model_func=make_llm_func(chat_model),
        embedding_func=embedding_func,
        chat_model=chat_model or settings.chat_model,
        embedding_model=resolved_embedding,
        embedding_dim=int(embedding_func.embedding_dim),
    )


def record_lightrag_usage(task: str, model: str, latency_ms: int,
                          success: bool, error: str = "") -> None:
    """Record a LightRAG-side call in the shared ledger.

    The registry already records chat and embedding calls; this exists for
    LightRAG operations that do not go through the registry (for example a
    future local reranker) so they still show up in the usage page.
    """
    record_usage(model, task, latency_ms=latency_ms, success=success, error=error)
