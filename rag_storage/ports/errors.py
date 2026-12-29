"""Exceptions the ports raise.

Callers catch these, not backend exceptions: `pymilvus` and `httpx` fail in
ways that name neither the field nor the rule, and a caller must not have to
handle two shapes depending on which backend is configured.
"""
from __future__ import annotations


class PortError(RuntimeError):
    """Base class for everything the storage ports raise."""


class ValidationError(PortError):
    """The request violates a rule both backends enforce."""


class NotSupported(PortError):
    """The configured runtime cannot perform this operation."""


class UpstreamError(PortError):
    """The backend refused or failed the call.

    `status` is the backend's HTTP status when there was one (0 for the direct
    SDK path), and `detail` carries the structured body so a caller can act on
    it -- a 413's `presign_endpoint`, for instance.
    """

    def __init__(self, message: str, *, status: int = 0,
                 detail: dict | None = None):
        super().__init__(message)
        self.status = status
        self.detail = detail or {}
