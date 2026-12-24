"""The ingest service's runtime settings.

Two groups exist in this process, and both are read only here:

* ``ingest``        -- the storage names a write could resolve to (bucket, Milvus
  database / workspace, Neo4j database / workspace);
* ``ingest-model``  -- the chat model, the embedding model and the engine
  (``native`` / ``lightrag``) this service indexes with.

**Neither is fully presented in the ingest page's drawer today.** The page's
per-job target inputs are the values a write uses, so the `ingest` group is not
shown as "defaults"; and the `engine` value is recorded on the job but does not
pick the storage family (the three targets do), so its selector is hidden until
that wiring is designed (spec §8.2 gap). The groups and their routes stay,
because the job params and the projection still read them.

They live in `ingest.sqlite3`, not the control plane's ledger, for two reasons.
The ingest page is served by this process, so the gear icons must keep working
while the control plane is down (D2). And the embedding model *is* the index:
this process calls the embedder and builds the LightRAG collection name
``<workspace>_chunks_<model>_<dim>d``, so its own value is the authoritative one
(D9). The engine is this service's own switch as well (D11): the control plane
no longer passes it, because it does not import the strategy layer.

`.env` supplies the defaults; a value saved here overrides them for this process.
"""
from __future__ import annotations

from fastapi import HTTPException
from pydantic import BaseModel, Field

from rag_core.config import settings
from rag_core import engines
from rag_core.usage_store import delete_settings, get_setting, set_settings

# group → (key, default, type) for every knob the ingest page may override.
GROUPS: dict[str, dict[str, tuple[str, object, type]]] = {
    "ingest": {
        "bucket": ("ingest.bucket", settings.lightrag_minio_bucket, str),
        "milvus_database": ("ingest.milvus_database", settings.milvus_database, str),
        "milvus_workspace": ("ingest.milvus_workspace", settings.lightrag_workspace, str),
        "neo4j_database": ("ingest.neo4j_database", "", str),
        "neo4j_workspace": ("ingest.neo4j_workspace", settings.lightrag_workspace, str),
    },
    # This service's own models and engine. `engine` selects which stores a
    # write lands in (`native` chunk collection vs LightRAG's graph + vectors),
    # and `embedding_model` is what the LightRAG collection name is built from.
    "ingest-model": {
        "chat_model": ("ingest.chat_model", settings.chat_model, str),
        "embedding_model": ("ingest.embedding_model", settings.embedding_model, str),
        "engine": ("ingest.engine", settings.default_engine, str),
    },
}


def ingest_model() -> tuple[str, str]:
    """The `(chat, embedding)` pair an index write uses.

    A stored empty string means "unset", exactly as `current("ingest-model")`
    treats it; without that a blank save would send an empty model name to the
    provider and produce a collection named from ``''``.
    """
    values = current("ingest-model")
    return (values["chat_model"] or settings.chat_model,
            values["embedding_model"] or settings.embedding_model)


def ingest_engine() -> str:
    """The engine a write uses: `native` or `lightrag`.

    A stored junk value falls back to the configured default rather than
    raising: the ingest page must still resolve a plan with a bad setting saved,
    and an unknown engine would otherwise pick no strategy at all.
    """
    value = current("ingest-model")["engine"]
    try:
        return engines.normalize_engine(value if isinstance(value, str) else "")
    except engines.EngineError:
        return engines.normalize_engine(settings.default_engine)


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


def _validate(group: str, name: str, value) -> None:
    """Reject a value that would make the service fail at run time."""
    if not isinstance(value, (int, float, str, bool)):
        raise HTTPException(422, f"{group}.{name} must be a scalar")
    if group == "ingest-model" and name == "engine":
        if str(value).strip().lower() not in engines.ENGINES:
            raise HTTPException(
                422, f"engine must be one of {', '.join(engines.ENGINES)}")


def _serialise(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)
