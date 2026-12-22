"""The storage ports reject the same inputs on both backends.

The store validates its own inputs and returns 422; the direct SDK path fails
much later, inside pymilvus or MinIO, with a message that names neither the
field nor the rule. Doing the check here means a caller switches `STORAGE_BACKEND`
without its error handling changing, and the same bad key never reaches either
backend.

The rules mirror what rag-store enforces (`docs/API.md` 4.3) and what
`core/object_keys.py` already builds keys to satisfy.
"""
from __future__ import annotations

import pytest

from rag_workbench.ports import validate
from rag_workbench.ports.errors import ValidationError


# --------------------------------------------------------------- collection
@pytest.mark.parametrize("name", ["docs", "a", "_x",
                                  "lightrag_chunks_bge_m3_1024d"])
def test_a_legal_collection_name_passes(name) -> None:
    validate.validate_collection(name)


@pytest.mark.parametrize("name", ["", "1abc", "has-dash", "has space",
                                  "a" * 256])
def test_an_illegal_collection_name_is_rejected(name) -> None:
    with pytest.raises(ValidationError, match="collection"):
        validate.validate_collection(name)


# --------------------------------------------------------------- object key
@pytest.mark.parametrize("key", ["documents/d1/报告 (v2).md", "a", "x/y/z.txt",
                                 "documents/d1/a/b/c.pdf"])
def test_a_legal_object_key_passes(key) -> None:
    validate.validate_object_key(key)


@pytest.mark.parametrize("key", ["", "/abs/path", "a/../b", "a/./b",
                                 "a\x00b", "a\x7fb"])
def test_an_illegal_object_key_is_rejected(key) -> None:
    with pytest.raises(ValidationError, match="key"):
        validate.validate_object_key(key)


def test_a_segment_over_255_utf8_bytes_is_rejected() -> None:
    # 300 CJK characters are 900 bytes: over MinIO's per-segment ceiling even
    # though the character count looks harmless.
    with pytest.raises(ValidationError, match="255"):
        validate.validate_object_key("中文" * 100)


def test_a_long_name_over_several_short_segments_is_accepted() -> None:
    validate.validate_object_key("a/" * 200 + "b")


def test_the_ceiling_counts_bytes_not_characters() -> None:
    # 85 CJK characters are exactly 255 bytes.
    validate.validate_object_key("中" * 85)

    with pytest.raises(ValidationError, match="255"):
        validate.validate_object_key("中" * 86)


# ------------------------------------------------------------------- top_k
@pytest.mark.parametrize("value,expected", [(1, 1), (50, 50), (200, 200),
                                            (201, 200), (5000, 200)])
def test_top_k_is_clamped_to_the_store_ceiling(value, expected) -> None:
    assert validate.validate_top_k(value) == expected


def test_the_top_k_ceiling_is_configurable(monkeypatch) -> None:
    monkeypatch.setenv("TOP_K_LIMIT", "40")

    assert validate.validate_top_k(100) == 40


@pytest.mark.parametrize("value", [0, -1])
def test_top_k_below_one_is_rejected(value) -> None:
    with pytest.raises(ValidationError, match="top_k"):
        validate.validate_top_k(value)


# ------------------------------------------------------------- document id
@pytest.mark.parametrize("doc_id", ["abc", "d1", "a-b_c", "x" * 128])
def test_a_legal_document_id_passes(doc_id) -> None:
    validate.validate_document_id(doc_id)


@pytest.mark.parametrize("doc_id", ["", "has/slash", "has space", "x" * 129])
def test_an_illegal_document_id_is_rejected(doc_id) -> None:
    with pytest.raises(ValidationError, match="document id"):
        validate.validate_document_id(doc_id)


# --------------------------------------------------------------- dimension
def test_a_matching_dimension_passes() -> None:
    validate.validate_dimension(1024, 1024)


def test_a_dimension_mismatch_names_both_numbers() -> None:
    with pytest.raises(ValidationError) as exc:
        validate.validate_dimension(8, 16)

    message = str(exc.value)
    assert "8" in message and "16" in message


def test_a_zero_dimension_is_rejected() -> None:
    with pytest.raises(ValidationError, match="dimension"):
        validate.validate_dimension(0, 8)
