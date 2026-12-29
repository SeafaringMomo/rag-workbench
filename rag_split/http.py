"""HTTP details the split service's routes share.

`zip_headers` is the download filename contract, defined once in
`rag_core.zip_headers` because the control plane built the same header before
this service owned the downloads. It is re-exported here so the routes have one
import for both their zip header and `_zip`, and there is never a second copy.
"""
from __future__ import annotations

from fastapi.responses import Response

from rag_core.zip_headers import zip_headers  # noqa: F401 - re-exported

__all__ = ["_zip", "zip_headers"]


def _zip(payload: bytes, filename: str) -> Response:
    """A zip download with the RFC 5987 filename header."""
    return Response(payload, media_type="application/zip",
                    headers=zip_headers(filename))
