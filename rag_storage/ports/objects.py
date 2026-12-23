"""The object storage port.

`ObjectRef` is a bucket and a key together; passing them separately invites a
caller to forget the bucket and silently write to the default one. The rules an
implementation must honour (key shape, bucket must exist before a write) are in
`ports.validate`.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable


@dataclass(frozen=True)
class ObjectRef:
    """One object in one bucket."""

    bucket: str
    key: str


@dataclass(frozen=True)
class ObjectStat:
    """What the backend knows about a stored object."""

    bucket: str
    key: str
    size: int
    content_type: str = ""


@dataclass(frozen=True)
class ObjectInfo:
    """One row of a prefix listing."""

    key: str
    size: int = 0


@runtime_checkable
class ObjectPort(Protocol):
    """Everything the workbench does with objects, on either backend."""

    def ensure_bucket(self, bucket: str) -> None:
        """Create the bucket when missing; idempotent."""
        ...

    def put(self, ref: ObjectRef, data: bytes, content_type: str) -> ObjectStat:
        """Write bytes, creating the bucket first when it does not exist."""
        ...

    def get(self, ref: ObjectRef) -> bytes:
        """Read the whole object; the store path falls back to a presigned GET
        when the object is above the inline ceiling."""
        ...

    def stat(self, ref: ObjectRef) -> ObjectStat:
        """Size and content type, without reading the body."""
        ...

    def list(self, bucket: str, prefix: str = "",
             limit: int = 200) -> list[ObjectInfo]:
        """Objects under `prefix`, lexicographically."""
        ...

    def remove(self, ref: ObjectRef) -> bool:
        """Delete one object; False when it did not exist."""
        ...

    def remove_prefix(self, bucket: str, prefix: str) -> int:
        """Delete every object under `prefix`; returns how many were removed."""
        ...

    def presign(self, ref: ObjectRef, method: str = "GET",
                expires_in: int = 900) -> str:
        """A short-lived URL for a direct transfer.

        The store runtime signs through the gateway; the direct runtime has no
        signing gateway and raises `NotSupported`.
        """
        ...
