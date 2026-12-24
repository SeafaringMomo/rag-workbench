"""Pre-flight checks shared by every storage runtime.

Two backends, one set of rules. The store enforces these itself and answers
422; the direct SDK path would fail later, inside a client, with a message that
names neither the field nor the rule. Checking here means:

* a caller's error handling does not change when `STORAGE_BACKEND` does;
* a malformed key never reaches either backend;
* retrieval results are comparable, because both clamp `top_k` the same way.

The rules are not invented for this layer: the collection and key rules are
what rag-store documents (`docs/API.md` 4.3) and what `rag_core/object_keys.py`
already builds keys to satisfy.
"""
from __future__ import annotations

import os
import re

from rag_storage.ports.errors import ValidationError

# rag-store's per-segment ceiling, counted in UTF-8 bytes (MinIO's own limit).
SEGMENT_MAX_BYTES = 255
# `RAG_STORE_MAX_TOP_K` on the store side defaults to 200. The direct runtime
# honours the same ceiling so a switch does not silently change result counts.
DEFAULT_TOP_K_LIMIT = 200

_COLLECTION = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_COLLECTION_MAX = 255
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_DOCUMENT_ID = re.compile(r"^[A-Za-z0-9_-]+$")
_DOCUMENT_ID_MAX = 128


def validate_collection(name: str) -> None:
    """Letters, digits and underscores; must not start with a digit."""
    if not name or len(name) > _COLLECTION_MAX or not _COLLECTION.match(name):
        raise ValidationError(
            f"collection {name!r} is not a legal name; expected at most "
            f"{_COLLECTION_MAX} characters, starting with a letter or "
            "underscore, containing only letters, digits and underscores")


def validate_object_key(key: str) -> None:
    """S3 key rules: any Unicode, no traversal, no control characters."""
    if not key:
        raise ValidationError("object key must not be empty")
    if key.startswith("/"):
        raise ValidationError(f"object key {key!r} must not start with '/'")
    if _CONTROL.search(key):
        raise ValidationError(
            f"object key {key!r} contains a control character")
    for segment in key.split("/"):
        if segment in {".", ".."}:
            raise ValidationError(
                f"object key {key!r} contains a {segment!r} path segment")
        encoded = len(segment.encode("utf-8"))
        if encoded > SEGMENT_MAX_BYTES:
            raise ValidationError(
                f"object key segment {segment[:20]!r} is {encoded} UTF-8 bytes, "
                f"over the {SEGMENT_MAX_BYTES}-byte ceiling MinIO enforces")


def validate_document_id(doc_id: str) -> None:
    if not doc_id or len(doc_id) > _DOCUMENT_ID_MAX \
            or not _DOCUMENT_ID.match(doc_id):
        raise ValidationError(
            f"document id {doc_id!r} is not legal; expected 1-{_DOCUMENT_ID_MAX} "
            "characters of letters, digits, '-' or '_'")


def validate_dimension(expected: int, supplied: int) -> None:
    """The collection holds `expected`; the caller supplied `supplied`."""
    if expected <= 0:
        raise ValidationError(
            f"collection dimension is {expected}; it must be positive")
    if supplied != expected:
        raise ValidationError(
            f"collection has dimension {expected}; the supplied vectors are "
            f"{supplied}-dimensional")


def top_k_limit() -> int:
    """The ceiling both runtimes clamp to; `TOP_K_LIMIT` overrides it."""
    raw = (os.getenv("TOP_K_LIMIT") or "").strip()
    if not raw:
        return DEFAULT_TOP_K_LIMIT
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_TOP_K_LIMIT
    return value if value > 0 else DEFAULT_TOP_K_LIMIT


def validate_top_k(top_k: int) -> int:
    """Clamp to the ceiling; reject a non-positive request.

    Clamping rather than rejecting an oversized value is deliberate: the caller
    asked for "as many as you have", and both backends answer that the same way
    so switching runtimes does not change the result count.
    """
    if top_k < 1:
        raise ValidationError(f"top_k must be at least 1, got {top_k}")
    return min(int(top_k), top_k_limit())
