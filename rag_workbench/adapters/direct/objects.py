"""Object storage over the MinIO SDK.

The behaviour worth stating, because the store adapter must match it:

* `put` and `put_file` establish the bucket first, **every time**. Caching it
  per process would keep writing into a bucket that was removed between two
  writes;
* an illegal key is refused before a client is constructed, so a caller's typo
  never reaches the network;
* `presign` is not available here: signing is a gateway capability, and raising
  is better than returning a URL that cannot be trusted.
"""
from __future__ import annotations

import io
import logging
import time
from typing import Callable

from rag_workbench.ports.errors import NotSupported
from rag_workbench.ports.objects import ObjectInfo, ObjectRef, ObjectStat
from rag_workbench.ports.validate import validate_object_key

logger = logging.getLogger(__name__)


class DirectObjectAdapter:
    """`ObjectPort` over a MinIO client."""

    def __init__(self, bucket_default: str,
                 client_factory: Callable[[], object]):
        self._bucket_default = bucket_default
        self._client_factory = client_factory

    # ------------------------------------------------------------- helpers
    def _client(self):
        return self._client_factory()

    def _bucket(self, ref: ObjectRef) -> str:
        return ref.bucket or self._bucket_default

    def _check(self, ref: ObjectRef) -> str:
        validate_object_key(ref.key)
        return self._bucket(ref)

    # ---------------------------------------------------------------- port
    def ensure_bucket(self, bucket: str) -> None:
        name = bucket or self._bucket_default
        client = self._client()
        if not client.bucket_exists(name):
            client.make_bucket(name)
            logger.info("MinIO bucket created name=%s", name)

    def put(self, ref: ObjectRef, data: bytes, content_type: str) -> ObjectStat:
        bucket = self._check(ref)
        started = time.monotonic()
        try:
            self.ensure_bucket(bucket)
            self._client().put_object(bucket, ref.key, io.BytesIO(data),
                                      length=len(data), content_type=content_type)
        except Exception as exc:
            self._audit("objects.put", bucket, len(data), started, exc)
            raise
        self._audit("objects.put", bucket, len(data), started)
        return ObjectStat(bucket=bucket, key=ref.key, size=len(data),
                          content_type=content_type)

    def _audit(self, operation: str, target: str, bytes_in: int,
               started: float, error: Exception | None = None) -> None:
        from rag_workbench.audit.storage_ops import record_storage_op

        record_storage_op(
            backend="direct", operation=operation, target=target,
            bytes_in=bytes_in,
            latency_ms=int((time.monotonic() - started) * 1000),
            status="error" if error else "ok",
            error=str(error)[:2000] if error else "")

    def put_file(self, ref: ObjectRef, path: str,
                 content_type: str) -> ObjectStat:
        bucket = self._check(ref)
        self.ensure_bucket(bucket)
        self._client().fput_object(bucket, ref.key, path,
                                   content_type=content_type)
        return ObjectStat(bucket=bucket, key=ref.key,
                          size=_file_size(path), content_type=content_type)

    def get(self, ref: ObjectRef) -> bytes:
        bucket = self._check(ref)
        response = self._client().get_object(bucket, ref.key)
        try:
            return response.read()
        finally:
            response.close()
            response.release_conn()

    def stat(self, ref: ObjectRef) -> ObjectStat:
        bucket = self._check(ref)
        found = self._client().stat_object(bucket, ref.key)
        return ObjectStat(bucket=bucket, key=ref.key,
                          size=int(getattr(found, "size", 0) or 0),
                          content_type=getattr(found, "content_type", "") or "")

    def list(self, bucket: str, prefix: str = "",
             limit: int = 200) -> list[ObjectInfo]:
        name = bucket or self._bucket_default
        items: list[ObjectInfo] = []
        for entry in self._client().list_objects(name, prefix=prefix,
                                                 recursive=True):
            items.append(ObjectInfo(key=entry.object_name,
                                    size=int(getattr(entry, "size", 0) or 0)))
            if len(items) >= limit:
                break
        return items

    def remove(self, ref: ObjectRef) -> bool:
        bucket = self._check(ref)
        client = self._client()
        try:
            client.stat_object(bucket, ref.key)
        except Exception:
            return False
        client.remove_object(bucket, ref.key)
        return True

    def remove_prefix(self, bucket: str, prefix: str) -> int:
        name = bucket or self._bucket_default
        removed = 0
        for entry in list(self._client().list_objects(name, prefix=prefix,
                                                     recursive=True)):
            self._client().remove_object(name, entry.object_name)
            removed += 1
        return removed

    def presign(self, ref: ObjectRef, method: str = "GET",
                expires_in: int = 900) -> str:
        raise NotSupported(
            "presign needs a signing gateway; the direct backend has none. "
            "Use get()/put(), which are not size-limited here.")


def _file_size(path: str) -> int:
    import os
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def objects(bucket_default: str = "") -> DirectObjectAdapter:
    """The adapter wired to the configured MinIO endpoint."""
    from rag_workbench.config import settings
    from rag_workbench.core.settings_store import minio_client

    return DirectObjectAdapter(bucket_default=bucket_default or settings.minio_bucket,
                               client_factory=minio_client)
