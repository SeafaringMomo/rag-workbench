"""One place that answers "what is this knob's value right now".

Every tunable has two sources: `.env` (its default, read into `config.settings`
at import) and the `app_settings` table (what the settings page saved). Before
this module the two were resolved ad hoc — the settings page wrote
`ai_chunking.model`, but `ai_chunking._options()` read `settings.ai_chunk_model`,
so a saved value silently did nothing.

The rule here is one function per knob, resolved in one order:

    app_settings (settings page)  >  .env default (config.settings)

Services call these getters instead of reading `settings.*` directly, so saving
a group in the UI changes the very next run. `settings.*` remains the source of
*defaults* and of deployment-only values (URLs, credentials, ports), which are
deliberately not editable from the web UI.

The SQLite read is wrapped in `lru_cache` and invalidated by `set_settings` via
`invalidate()`, so resolving a knob per document does not open a table scan per
call but a save is visible immediately.
"""
from __future__ import annotations

from functools import lru_cache

from rag_core.config import settings
from rag_core import usage_store

# `app_settings` keys, one per knob. Exposed so the settings page's group table
# and this module cannot drift apart.
CHUNK_TOKEN_SIZE = "chunking.token_size"
CHUNK_OVERLAP = "chunking.overlap"

AI_MODEL = "ai_chunking.model"
AI_WINDOW_CHARS = "ai_chunking.window_chars"
AI_MAX_CHARS = "ai_chunking.max_chars"
AI_MIN_CHARS = "ai_chunking.min_chars"
AI_WORKERS = "ai_chunking.workers"
AI_FALLBACK_FIXED = "ai_chunking.fallback_fixed"

QA_PAIRS_PER_CHUNK = "qa.pairs_per_chunk"
QA_MAX_PAIRS_PER_CHUNK = "qa.max_pairs_per_chunk"
QA_MODEL = "qa.model"
QA_WORKERS = "qa.workers"

MINERU_BACKEND = "mineru.backend"
MINERU_PARSE_METHOD = "mineru.parse_method"
MINERU_LANG = "mineru.lang"
MINERU_FORMULA = "mineru.formula_enable"
MINERU_TABLE = "mineru.table_enable"
MINERU_IMAGE = "mineru.image_analysis"
MINERU_TIMEOUT = "mineru.timeout"
MINERU_FALLBACK = "mineru.fallback"


def invalidate() -> None:
    """Forget cached reads; called after any `app_settings` write."""
    clear = getattr(_stored, "cache_clear", None)
    if clear is not None:
        clear()


@lru_cache(maxsize=128)
def _stored(key: str) -> str:
    """The stored override for `key`, or '' when the settings page never set it."""
    return usage_store.get_setting(key, "")


def _bool(key: str, default: bool) -> bool:
    raw = _stored(key)
    if raw == "":
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _int(key: str, default: int) -> int:
    raw = _stored(key)
    if raw == "":
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def _str(key: str, default: str) -> str:
    raw = _stored(key)
    return default if raw == "" else raw


# ---------------------------------------------------------------- chunking
def chunk_token_size() -> int:
    return _int(CHUNK_TOKEN_SIZE, settings.lightrag_chunk_token_size)


def chunk_overlap_token_size() -> int:
    return _int(CHUNK_OVERLAP, settings.lightrag_chunk_overlap_token_size)


# ------------------------------------------------------------- AI chunking
def ai_model() -> str:
    """Model for AI splitting; '' means "use the configured chat model"."""
    return _str(AI_MODEL, settings.ai_chunk_model)


def ai_window_chars() -> int:
    return _int(AI_WINDOW_CHARS, settings.ai_chunk_window_chars)


def ai_max_chars() -> int:
    return _int(AI_MAX_CHARS, settings.ai_chunk_max_chars)


def ai_min_chars() -> int:
    return _int(AI_MIN_CHARS, settings.ai_chunk_min_chars)


def ai_workers() -> int:
    return _int(AI_WORKERS, settings.ai_chunk_workers)


def ai_fallback_fixed() -> bool:
    return _bool(AI_FALLBACK_FIXED, settings.ai_chunk_fallback_fixed)


# --------------------------------------------------------------------- QA
def qa_pairs_per_chunk() -> int:
    return _int(QA_PAIRS_PER_CHUNK, settings.qa_pairs_per_chunk)


def qa_max_pairs_per_chunk() -> int:
    return _int(QA_MAX_PAIRS_PER_CHUNK, settings.qa_max_pairs_per_chunk)


def qa_model() -> str:
    return _str(QA_MODEL, settings.qa_model)


def qa_workers() -> int:
    return _int(QA_WORKERS, settings.qa_workers)


# ----------------------------------------------------------------- MinerU
def mineru_backend() -> str:
    return _str(MINERU_BACKEND, settings.mineru_backend)


def mineru_parse_method() -> str:
    return _str(MINERU_PARSE_METHOD, settings.mineru_parse_method)


def mineru_lang() -> str:
    return _str(MINERU_LANG, settings.mineru_lang)


def mineru_formula_enable() -> bool:
    return _bool(MINERU_FORMULA, settings.mineru_formula_enable)


def mineru_table_enable() -> bool:
    return _bool(MINERU_TABLE, settings.mineru_table_enable)


def mineru_image_analysis() -> bool:
    return _bool(MINERU_IMAGE, settings.mineru_image_analysis)


def mineru_timeout() -> int:
    return _int(MINERU_TIMEOUT, settings.mineru_timeout)


def mineru_fallback() -> bool:
    return _bool(MINERU_FALLBACK, settings.mineru_fallback)
