"""RAG retrieval and answer generation."""
from __future__ import annotations

from rag_core.config import settings
from rag_core.model_registry import registry
from rag_core.usage_store import connection


def retrieve(query: str, top_k: int = 5, embedding_model: str | None = None,
             collection_name: str | None = None) -> list[dict]:
    vectors = registry.embed([query], embedding_model)
    collection_name = collection_name or settings.collection
    selected_embedding_model = embedding_model or settings.embedding_model
    with connection() as db:
        stored = {row[0] for row in db.execute(
            "SELECT DISTINCT embedding_model FROM documents WHERE status='ready' AND collection_name=? AND embedding_model<>''",
            (collection_name,),
        )}
    if stored and stored != {selected_embedding_model}:
        raise ValueError(
            f"Collection {collection_name} contains vectors from embedding model(s) "
            f"{', '.join(sorted(stored))}; selected model is {selected_embedding_model}. "
            "Rebuild the knowledge base with the selected model or choose the model used to index it."
        )
    from rag_storage.runtime import runtime
    hits = runtime().vectors().search(collection_name, vectors[0], top_k=top_k)
    return [{
        "id": hit.chunk_id,
        "score": hit.score,
        "doc_id": hit.document_id,
        "doc_name": hit.metadata.get("doc_name") or hit.title,
        "content": hit.content,
        "chunk_index": hit.chunk_index,
    } for hit in hits]


def answer(query: str, top_k: int = 5, temperature: float | None = None,
           max_tokens: int | None = None, chat_model: str | None = None,
           embedding_model: str | None = None, collection_name: str | None = None,
           conversation_history: list[dict[str, str]] | None = None) -> dict:
    model = chat_model or settings.chat_model
    hits = retrieve(query, top_k, embedding_model, collection_name)
    if not hits:
        # No model call was made, so there is no usage to report.
        return {"answer": "知识库中还没有可用的相关内容，请先上传并处理文档。",
                "sources": [], "model": model, "usage": None}
    context = "\n\n".join(f"[来源 {i+1}: {h.get('doc_name')} / 片段 {h.get('chunk_index')} ]\n{h.get('content')}" for i, h in enumerate(hits))
    options = {}
    if temperature is not None:
        options["temperature"] = temperature
    if max_tokens is not None:
        options["max_tokens"] = max_tokens
    response = registry.chat(model, [
        {"role": "system", "content": "你是知识库问答助手。优先依据提供的资料回答；资料不足时明确说明。回答中用[来源 N]标出依据。"},
        *(conversation_history or []),
        {"role": "user", "content": f"参考资料：\n{context}\n\n问题：{query}"}], task="rag_chat", **options)
    # `usage` is the provider's own token counts, passed through unchanged; the
    # control plane's `/api/chat` forwards this body, so it must not re-derive
    # the shape (a provider that reports no usage yields `None`, as before).
    usage = response.usage.model_dump() if getattr(response, "usage", None) else None
    return {"answer": response.choices[0].message.content or "", "sources": hits,
            "model": model, "usage": usage}
