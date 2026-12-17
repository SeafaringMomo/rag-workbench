"""Object storage over the rag-store `/v1` surface.

Two behaviours are worth naming because they differ from the SDK path:

* a key with non-ASCII characters is **percent-encoded in the path**. REST
  decodes the path parameter once, so an unencoded `报告.md` breaks on the `#`
  or space; the gateway stores the decoded name, which is what makes the MinIO
  console show what was uploaded;
* a read above `RAG_STORE_MAX_INLINE_KB` answers 413 with a presign endpoint in
  `detail`. Following it means the bytes travel between this process and MinIO
  directly -- outside the gateway's audit -- so the caller records that read.
"""
from __future__ import annotations

import base64
import logging
from urllib.parse import quote

from rag_workbench.adapters.store.client import StoreClient
from rag_workbench.audit.storage_ops import record_storage_op
from rag_workbench.ports.errors import UpstreamError
from rag_workbench.ports.objects import ObjectInfo, ObjectRef, ObjectStat
from rag_workbench.ports.validate import validate_object_key

logger = logging.getLogger(__name__)

# `safe="/"` keeps the path separators; S3 keys may contain slashes and the
# gateway splits the key on them.
PATH_SAFE = "/"


class StoreObjectAdapter:
    """`ObjectPort` over the gateway's object routes."""

    def __init__(self, client: StoreClient, bucket_default: str):
        self._client = client
        self._bucket_default = bucket_default

    # ------------------------------------------------------------- helpers
    def _bucket(self, bucket: str | None) -> str:
        return bucket or self._bucket_default

    def _path(self, key: str) -> str:
        return f"/v1/objects/{quote(key, safe=PATH_SAFE)}"

    # ---------------------------------------------------------------- port
    def ensure_bucket(self, bucket: str) -> None:
        name = self._bucket(bucket)
        self._client.request("POST", "/v1/objects/buckets",
                             json={"bucket": name})

    def put(self, ref: ObjectRef, data: bytes, content_type: str) -> ObjectStat:
        validate_object_key(ref.key)
        bucket = self._bucket(ref.bucket)
        # The gateway does not create a bucket as a side effect of a write
        # (`5350537`), so every put establishes it first.
        self.ensure_bucket(bucket)
        self._client.request(
            "PUT", self._path(ref.key), json={
                "data": base64.b64encode(data).decode("ascii"),
                "content_type": content_type},
            params={"bucket": bucket})
        record_storage_op(backend="store", operation="objects.put",
                          target=bucket, bytes_in=len(data), status="ok")
        return ObjectStat(bucket=bucket, key=ref.key, size=len(data),
                          content_type=content_type)

    def put_file(self, ref: ObjectRef, path: str,
                 content_type: str) -> ObjectStat:
        with open(path, "rb") as handle:
            return self.put(ref, handle.read(), content_type)

    def get(self, ref: ObjectRef) -> bytes:
        validate_object_key(ref.key)
        bucket = self._bucket(ref.bucket)
        try:
            payload = self._client.request("GET", self._path(ref.key),
                                           params={"bucket": bucket})
        except UpstreamError as exc:
            if exc.status != 413:
                raise
            return self._get_presigned(ref, bucket, exc)
        return base64.b64decode(payload.get("data") or "")

    def _get_presigned(self, ref: ObjectRef, bucket: str,
                       exc: UpstreamError) -> bytes:
        """Read an object above the inline ceiling through MinIO.

        The bytes bypass the gateway, so this is the one object read that the
        gateway's audit will not show; the caller's `storage_ops` row is what
        records it.
        """
        import httpx

        url = self.presign(ref, method="GET", expires_in=900)
        logger.info("object read via presigned GET key=%s size=%s",
                    ref.key, exc.detail.get("size"))
        with httpx.Client(timeout=120) as client:
            response = client.get(url)
            response.raise_for_status()
            return response.content

    def stat(self, ref: ObjectRef) -> ObjectStat:
        """Metadata for one object, read from the response headers.

        `HEAD` answers `Content-Length` (the object's size), `Content-Type`,
        `ETag`, `Last-Modified` and `X-Object-Bucket`/`X-Object-Key`, with no
        body. It does not build the inline payload, so it works for an object
        above `RAG_STORE_MAX_INLINE_KB` -- the case where reading the bytes
        would answer 413.
        """
        bucket = self._bucket(ref.bucket)
        _, headers = self._client.request_with_headers(
            "HEAD", self._path(ref.key), params={"bucket": bucket})
        lowered = {name.lower(): value for name, value in headers.items()}
        return ObjectStat(
            bucket=lowered.get("x-object-bucket") or bucket,
            key=lowered.get("x-object-key") or ref.key,
            size=int(lowered.get("content-length") or 0),
            content_type=lowered.get("content-type") or "")

    def list(self, bucket: str, prefix: str = "",
             limit: int = 200) -> list[ObjectInfo]:
        payload = self._client.request(
            "GET", "/v1/objects",
            params={"bucket": self._bucket(bucket), "prefix": prefix,
                    "limit": limit})
        return [ObjectInfo(key=str(item.get("key") or ""),
                           size=int(item.get("size") or 0))
                for item in payload.get("objects", [])]

    def remove(self, ref: ObjectRef) -> bool:
        bucket = self._bucket(ref.bucket)
        payload = self._client.request("DELETE", self._path(ref.key),
                                       params={"bucket": bucket})
        return int(payload.get("removed") or 0) > 0

    def remove_prefix(self, bucket: str, prefix: str) -> int:
        payload = self._client.request(
            "DELETE", "/v1/objects",
            params={"bucket": self._bucket(bucket), "prefix": prefix})
        return int(payload.get("removed") or 0)

    def presign(self, ref: ObjectRef, method: str = "GET",
                expires_in: int = 900) -> str:
        bucket = self._bucket(ref.bucket)
        payload = self._client.request(
            "POST", f"{self._path(ref.key)}/presign",
            json={"method": method, "expires_in": expires_in},
            params={"bucket": bucket})
        url = str(payload.get("url") or "")
        if not url:
            # A `member` account has `presign.url` hidden by the field policy,
            # so the response carries no usable URL. Say why rather than
            # returning an empty string.
            raise UpstreamError(
                "the gateway returned no presigned URL; a member account hides "
                "presign.url by field policy -- use an admin account or raise "
                "RAG_STORE_MAX_INLINE_KB")
        return url


def objects(client: StoreClient, bucket_default: str = "") -> StoreObjectAdapter:
    from rag_workbench.config import settings

    return StoreObjectAdapter(client=client,
                              bucket_default=bucket_default or settings.minio_bucket)
