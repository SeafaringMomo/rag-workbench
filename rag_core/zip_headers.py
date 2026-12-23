"""Attachment headers for a zip download.

A download filename may be non-ASCII; a bare `Content-Disposition: filename=`
would be mangled by the client. RFC 5987's `filename*=UTF-8''…` form carries it
intact, with an ASCII fallback for clients that ignore it.
"""
from __future__ import annotations

import re
from urllib.parse import quote


def zip_headers(filename: str) -> dict:
    """Attachment headers that survive non-ASCII names (RFC 5987)."""
    fallback = re.sub(r"[^\x20-\x7e]", "_", filename) or "converted.zip"
    return {"Content-Disposition":
            f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename)}"}
