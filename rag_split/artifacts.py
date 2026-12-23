"""Where a conversion's original and artifacts live.

Local by default (`data/conversions/<id>/...` under the project), optionally
mirrored to MinIO when `SPLIT_MINIO_ENABLED` is true. The local copy is always
written first; MinIO is a mirror, never the only place a fresh conversion exists.

The switch is read **at call time**, not at import: a process started with it
off never imports `rag_storage`, which is what lets `rag-split` convert a
document while the gateway, MinIO and Milvus are all down. For the same reason
`from rag_storage import object_store` lives inside the enabled branch -- at
module scope it would load the storage client in every process, including the
ones that deliberately have no storage.

This is the only module in `rag_split` allowed to name `rag_storage`; every
other module reaches storage through here.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path

from rag_core.config import settings
from rag_core.paths import DATA_DIR

logger = logging.getLogger(__name__)

_TRUE = {"1", "true", "yes", "on"}


def _enabled() -> bool:
    """Whether artifacts are mirrored to MinIO, resolved now.

    The environment wins over the settings field so a process can be toggled
    without a restart, and so a test can turn the mirror on for one call.
    """
    raw = os.getenv("SPLIT_MINIO_ENABLED")
    if raw is None:
        return bool(settings.split_minio_enabled)
    return raw.strip().lower() in _TRUE


def local_root() -> Path:
    """The directory every local key is resolved under."""
    return DATA_DIR


def _path(key: str) -> Path:
    return local_root() / key


def put_bytes(payload: bytes, key: str, content_type: str) -> str:
    """Write `payload` locally, then mirror it when the switch is on.

    Local first on purpose: a conversion's artifacts must exist even if the
    mirror fails, and a mirror failure is logged rather than raised -- the
    conversion itself succeeded.
    """
    path = _path(key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    if _enabled():
        from rag_storage import object_store
        try:
            object_store.put_bytes(payload, key, content_type)
        except Exception as exc:
            logger.warning("MinIO mirror failed key=%s error=%s", key, exc)
    return key


def get_bytes(key: str) -> bytes:
    """Read a key locally; fall back to MinIO (and cache it) when enabled.

    A local miss with the switch off raises `FileNotFoundError`, which is what
    the routes answer as "no stored artifacts".
    """
    path = _path(key)
    if path.is_file():
        return path.read_bytes()
    if not _enabled():
        raise FileNotFoundError(key)
    from rag_storage import object_store
    payload = object_store.get_bytes(key)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
    except OSError as exc:  # a cache write is best effort
        logger.debug("local cache write skipped key=%s error=%s", key, exc)
    return payload


def remove(key: str) -> None:
    """Remove a key locally, and from MinIO when the switch is on.

    Missing locally or remotely is not an error: a retry only ever wrote one of
    the two, and deletion must not fail because the other was never there.
    """
    path = _path(key)
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    if not _enabled():
        return
    from rag_storage import object_store
    try:
        object_store.remove_file(key)
    except Exception as exc:
        logger.debug("MinIO removal skipped key=%s error=%s", key, exc)
