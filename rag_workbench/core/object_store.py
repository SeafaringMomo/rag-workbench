"""Object storage facade used by the older conversion and document services.

The call signatures predate the port layer and are positional
(`put_bytes(payload, key, content_type, bucket)`), so they are kept as thin
wrappers over `ObjectPort`. New code calls the port directly.

There is one backend decision in the codebase and it lives in
`rag_workbench.runtime`; this module no longer makes it.
"""
from __future__ import annotations

import logging

from rag_workbench.config import settings
from rag_workbench.ports.objects import ObjectRef

logger = logging.getLogger(__name__)


def _objects():
    from rag_workbench.runtime import runtime
    return runtime().objects()


def _ref(object_name: str, bucket: str | None) -> ObjectRef:
    return ObjectRef(bucket=bucket or settings.minio_bucket, key=object_name)


def ensure_bucket(bucket: str | None = None):
    """Create the bucket when missing; returns its name."""
    name = bucket or settings.minio_bucket
    _objects().ensure_bucket(name)
    return name


def put_bytes(data: bytes, object_name: str, content_type: str,
              bucket: str | None = None) -> str:
    _objects().put(_ref(object_name, bucket), data, content_type)
    return object_name


def put_file(path: str, object_name: str, content_type: str,
             bucket: str | None = None) -> str:
    _objects().put_file(_ref(object_name, bucket), path, content_type)
    return object_name


def get_bytes(object_name: str, bucket: str | None = None) -> bytes:
    return _objects().get(_ref(object_name, bucket))


def remove_file(object_name: str, bucket: str | None = None) -> None:
    if not object_name:
        return
    _objects().remove(_ref(object_name, bucket))


def client():
    """Only meaningful on the direct backend; kept for the notebook scripts."""
    from rag_workbench.runtime import backend_for
    if backend_for("objects") != "direct":
        raise RuntimeError(
            "object_store.client() is only available when the object port is "
            "bound to the direct backend; use the port methods instead")
    from rag_workbench.core.settings_store import minio_client
    return minio_client()
