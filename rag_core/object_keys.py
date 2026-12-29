"""Object-key naming, kept in one place so every writer agrees.

The gateway stores any UTF-8 key S3 accepts (rag-store `174c99a`): empty,
longer than 1024 characters, absolute, `.`/`..` segments and control characters
are refused, everything else is kept verbatim. So the key is the original file
name — no encoding, and the MinIO console shows the name a user recognises.

Two details this module owns:

* **A key is not a URL.** MCP passes the key as an argument and the gateway
  stores it verbatim; REST carries it in the path, where Starlette decodes
  `%XX` before the handler sees it. Percent-encoding therefore belongs to the
  REST client that builds a URL, never to the key itself — encoding here would
  store `%E6%8A%A5...` literally over MCP (verified against the live gateway).
* **Only the leaf is sanitised.** `os.path.basename` keeps a crafted upload
  name (`../../etc/passwd`) from escaping `documents/<doc_id>/`, and
  `sanitise_name` replaces control characters and `.`/`..`, which the gateway
  would otherwise reject mid-write.

Every writer (upload, conversion artifacts, ingest archive) must build its key
through these helpers; two spellings of the same name would make a stored
object unreachable from its reader.
"""
from __future__ import annotations

import os
import re

# Rag-store's limit (`OBJECT_KEY_MAX_LENGTH` in sdk/validation.py).
KEY_MAX_LENGTH = 1024
# MinIO's real per-path-segment ceiling, in UTF-8 bytes. The gateway does not
# check it: a 256-byte segment comes back as `XMinioInvalidObjectName`
# ("Object name contains unsupported characters"), which reads like a character
# problem rather than a length one. Enforced here so a long name is trimmed
# instead of failing the upload.
SEGMENT_MAX_BYTES = 255
# Control characters are invisible in a log line and a console listing.
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def _truncate_utf8(text: str, max_bytes: int) -> str:
    """`text` cut to at most `max_bytes` UTF-8 bytes, on a character boundary."""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def sanitise_name(filename: str, max_bytes: int = SEGMENT_MAX_BYTES) -> str:
    """A single path segment the gateway and MinIO both accept.

    `max_bytes` bounds the UTF-8 length: MinIO counts bytes, and a trimmed
    multi-byte name must not be cut mid-character.
    """
    name = os.path.basename((filename or "").replace("\\", "/")) or "file"
    name = _CONTROL.sub("_", name)
    if name in {".", ".."}:
        name = name.replace(".", "_")
    if len(name.encode("utf-8")) > max_bytes:
        stem, suffix = os.path.splitext(name)
        # Keep the suffix (it drives the content type) and cut the stem.
        suffix_bytes = len(suffix.encode("utf-8"))
        keep = max(0, max_bytes - suffix_bytes)
        if suffix_bytes >= max_bytes:  # a pathological suffix
            return _truncate_utf8(suffix, max_bytes)
        name = _truncate_utf8(stem, keep) + suffix
    return name or "file"


def _key(prefix: str, filename: str) -> str:
    """`<prefix>/<leaf>`, with the leaf trimmed to fit both ceilings."""
    budget = min(SEGMENT_MAX_BYTES, max(1, KEY_MAX_LENGTH - len(prefix) - 1))
    return f"{prefix}/{sanitise_name(filename, budget)}"


def document_key(doc_id: str, filename: str) -> str:
    """The original's key: `documents/<doc_id>/<name>`."""
    return _key(f"documents/{doc_id}", filename)


def artifact_key(doc_id: str, filename: str, suffix: str) -> str:
    """A derived artifact (`stem` + `suffix`) under `conversions/<doc_id>/`."""
    stem = os.path.splitext(os.path.basename(filename or ""))[0] or "document"
    return _key(f"conversions/{doc_id}", stem + suffix)


def conversion_original_key(conversion_id: str, filename: str) -> str:
    """The original as stored by the conversion path (`conversions/<id>/original/`).

    The legacy upload path nests it one level deeper than `document_key` does;
    both spellings exist in stored rows, so neither may be recomputed by hand.
    """
    return _key(f"conversions/{conversion_id}/original", filename)


def chunkset_key(doc_id: str, name: str) -> str:
    """One of the four staged chunk-set artifacts under `chunksets/<doc_id>/`."""
    return f"chunksets/{doc_id}/{name}"
