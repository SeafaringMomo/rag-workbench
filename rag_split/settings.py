"""The split service's runtime settings.

These are the knobs the split page's gear icons address: the four groups that
govern parsing, chunking and question/answer generation, plus the service's own
chat model. `.env` supplies the defaults; a value saved here goes into this
process's ledger (`split.sqlite3`) and overrides them.

The control plane used to own this table. The split page is served by this
service now, so it must stay usable while the control plane is down -- and a
setting that lived in the control plane's ledger could not.
"""
from __future__ import annotations

from fastapi import HTTPException
from pydantic import BaseModel, Field

from rag_core.config import settings
from rag_core import runtime_settings
from rag_core.usage_store import delete_settings, get_setting, set_settings
from rag_split import ai_chunking, chunking

# group → (key, default, type) for every knob the split page may override.
GROUPS: dict[str, dict[str, tuple[str, object, type]]] = {
    "chunking": {
        "chunk_token_size": (runtime_settings.CHUNK_TOKEN_SIZE,
                             settings.lightrag_chunk_token_size, int),
        "chunk_overlap_token_size": (runtime_settings.CHUNK_OVERLAP,
                                     settings.lightrag_chunk_overlap_token_size, int),
    },
    "ai-chunking": {
        "model": (runtime_settings.AI_MODEL, settings.ai_chunk_model, str),
        "window_chars": (runtime_settings.AI_WINDOW_CHARS,
                         settings.ai_chunk_window_chars, int),
        "max_chars": (runtime_settings.AI_MAX_CHARS, settings.ai_chunk_max_chars, int),
        "min_chars": (runtime_settings.AI_MIN_CHARS, settings.ai_chunk_min_chars, int),
        "workers": (runtime_settings.AI_WORKERS, settings.ai_chunk_workers, int),
        "fallback_fixed": (runtime_settings.AI_FALLBACK_FIXED,
                           settings.ai_chunk_fallback_fixed, bool),
    },
    "qa": {
        "pairs_per_chunk": (runtime_settings.QA_PAIRS_PER_CHUNK,
                            settings.qa_pairs_per_chunk, int),
        "max_pairs_per_chunk": (runtime_settings.QA_MAX_PAIRS_PER_CHUNK,
                                settings.qa_max_pairs_per_chunk, int),
        "model": (runtime_settings.QA_MODEL, settings.qa_model, str),
        "workers": (runtime_settings.QA_WORKERS, settings.qa_workers, int),
    },
    "mineru": {
        "backend": (runtime_settings.MINERU_BACKEND, settings.mineru_backend, str),
        "parse_method": (runtime_settings.MINERU_PARSE_METHOD,
                         settings.mineru_parse_method, str),
        "lang": (runtime_settings.MINERU_LANG, settings.mineru_lang, str),
        "formula_enable": (runtime_settings.MINERU_FORMULA,
                           settings.mineru_formula_enable, bool),
        "table_enable": (runtime_settings.MINERU_TABLE,
                         settings.mineru_table_enable, bool),
        "image_analysis": (runtime_settings.MINERU_IMAGE,
                           settings.mineru_image_analysis, bool),
        "timeout": (runtime_settings.MINERU_TIMEOUT, settings.mineru_timeout, int),
        "fallback": (runtime_settings.MINERU_FALLBACK, settings.mineru_fallback, bool),
    },
    # This service's own chat model: the fallback an AI split or a QA run uses
    # when the request does not name one. It is its own group so the split page
    # can pick a model without touching the control plane's selection.
    "split-model": {
        "chat_model": ("split.chat_model", settings.chat_model, str),
    },
}


def split_chat_model() -> str:
    """The model an AI split / QA run falls back to when none was supplied.

    A stored empty string means "unset", exactly as `current("split-model")`
    treats it; without that, a blank save would send an empty model name.
    """
    return get_setting("split.chat_model", "") or settings.chat_model


def current(group: str) -> dict:
    """Resolved values for one group (stored overrides, else defaults)."""
    if group not in GROUPS:
        raise HTTPException(404, f"unknown settings group {group!r}")
    values: dict[str, object] = {}
    for name, (key, default, kind) in GROUPS[group].items():
        raw = get_setting(key, "")
        if raw == "":
            values[name] = default
            continue
        values[name] = _coerce(raw, kind)
    return values


def _coerce(raw: str, kind: type):
    if kind is bool:
        return str(raw).strip().lower() in {"1", "true", "yes", "on"}
    if kind is int:
        try:
            return int(raw)
        except (TypeError, ValueError):
            return 0
    return raw


class SettingsPatch(BaseModel):
    values: dict = Field(default_factory=dict)


def save(group: str, patch: SettingsPatch) -> dict:
    """Persist the supplied keys; other keys in the group are left alone."""
    if group not in GROUPS:
        raise HTTPException(404, f"unknown settings group {group!r}")
    known = GROUPS[group]
    updates: dict[str, str] = {}
    for name, value in patch.values.items():
        if name not in known:
            raise HTTPException(422, f"{group} has no setting {name!r}")
        _validate(group, name, value)
        updates[known[name][0]] = _serialise(value)
    if updates:
        set_settings(updates)
    return current(group)


def reset(group: str) -> dict:
    """Drop stored overrides so the `.env` defaults apply again."""
    if group not in GROUPS:
        raise HTTPException(404, f"unknown settings group {group!r}")
    delete_settings([key for key, _, _ in GROUPS[group].values()])
    return current(group)


def effective_ai_chunking() -> dict:
    """The AI chunker's resolved options, including derived bounds."""
    values = current("ai-chunking")
    return {**values,
            "min_anchor_chars": ai_chunking.MIN_ANCHOR_CHARS,
            "max_anchor_chars": ai_chunking.MAX_ANCHOR_CHARS,
            "min_token_floor": chunking.MIN_LIGHTRAG_CHUNK_TOKENS}


def _validate(group: str, name: str, value) -> None:
    """Reject a value that would make the service fail at run time."""
    if not isinstance(value, (int, float, str, bool)):
        raise HTTPException(422, f"{group}.{name} must be a scalar")
    if group == "chunking":
        if name in {"chunk_token_size", "chunk_overlap_token_size"}:
            number = int(value)
            if name == "chunk_token_size" and not (
                    chunking.MIN_LIGHTRAG_CHUNK_TOKENS <= number <= 20000):
                raise HTTPException(
                    422, f"单片长度必须在 {chunking.MIN_LIGHTRAG_CHUNK_TOKENS}–20000 token")
            if name == "chunk_overlap_token_size" and not 0 <= number < 20000:
                raise HTTPException(422, "重叠必须非负")
    if group == "ai-chunking":
        if name == "window_chars" and int(value) < 200:
            raise HTTPException(422, "分析窗口至少 200 字符")
        if name == "max_chars" and int(value) < 100:
            raise HTTPException(422, "单片上限至少 100 字符")
        if name == "min_chars" and int(value) < 0:
            raise HTTPException(422, "最短片长必须非负")
        if name == "workers" and not 1 <= int(value) <= 16:
            raise HTTPException(422, "并发窗口数必须在 1–16 之间")
    if group == "qa":
        if name == "pairs_per_chunk" and not 0 <= int(value) <= 20:
            raise HTTPException(422, "每片问答对数必须在 0–20 之间")
        if name == "max_pairs_per_chunk" and not 1 <= int(value) <= 50:
            raise HTTPException(422, "每片问答对上限必须在 1–50 之间")
        if name == "workers" and not 1 <= int(value) <= 16:
            raise HTTPException(422, "并发生成数必须在 1–16 之间")


def _serialise(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)
