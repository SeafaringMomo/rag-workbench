"""Object keys follow the gateway's S3 contract: the name is stored verbatim.

rag-store `174c99a` replaced an ASCII allowlist with S3's rules, so the key can
be the user's file name. These tests pin the two things that are still ours:
the leaf cannot escape `documents/<doc_id>/`, and an over-long or control-bearing
name is made acceptable instead of failing mid-write.
"""
from __future__ import annotations

import re

from rag_workbench.core import object_keys

# Mirrors `rag_store/sdk/validation.py` after `174c99a`: any UTF-8, these refused.
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def acceptable(key: str) -> bool:
    return bool(
        key
        and len(key) <= object_keys.KEY_MAX_LENGTH
        and not key.startswith("/")
        and not any(part in (".", "..") for part in key.split("/"))
        and not _CONTROL.search(key)
    )


def test_a_plain_name_is_kept_as_is() -> None:
    assert object_keys.document_key("d1", "report.v2.pdf") == "documents/d1/report.v2.pdf"


def test_a_chinese_name_is_stored_verbatim() -> None:
    """No encoding: the MinIO console must show the name the user uploaded."""
    key = object_keys.document_key("d1", "报告 (1).pdf")

    assert key == "documents/d1/报告 (1).pdf"
    assert acceptable(key)


def test_spaces_and_punctuation_survive() -> None:
    key = object_keys.document_key("d1", "my report #2 (final).pdf")

    assert key.endswith("my report #2 (final).pdf")
    assert acceptable(key)


def test_a_directory_in_the_name_cannot_escape_the_document_folder() -> None:
    key = object_keys.document_key("d1", "../../etc/passwd")

    assert key == "documents/d1/passwd"


def test_a_control_character_is_replaced_not_rejected() -> None:
    key = object_keys.document_key("d1", "a\x01b.txt")

    assert acceptable(key)
    assert key.endswith("a_b.txt")


def test_an_over_long_name_is_trimmed_around_its_suffix() -> None:
    key = object_keys.document_key("d1", "x" * 2000 + ".pdf")

    assert acceptable(key)
    assert key.endswith(".pdf")
    # MinIO's ceiling is per path segment and counted in UTF-8 bytes.
    assert len(key.rsplit("/", 1)[-1].encode("utf-8")) <= object_keys.SEGMENT_MAX_BYTES


def test_a_trimmed_chinese_name_is_not_cut_mid_character() -> None:
    key = object_keys.document_key("d1", "报" * 500 + ".pdf")

    leaf = key.rsplit("/", 1)[-1]
    assert len(leaf.encode("utf-8")) <= object_keys.SEGMENT_MAX_BYTES
    assert leaf.endswith(".pdf")
    leaf[:-4].encode("utf-8").decode("utf-8")  # raises if a character was split
    assert key.startswith("documents/d1/报")


def test_a_dot_segment_becomes_a_usable_name() -> None:
    assert object_keys.document_key("d1", "..") == "documents/d1/__"


def test_artifacts_keep_the_stem_and_their_suffix() -> None:
    key = object_keys.artifact_key("d1", "报告 1.md", ".json")

    assert key == "conversions/d1/报告 1.json"
    assert acceptable(key)


def test_the_chunkset_artifact_key_is_doc_scoped() -> None:
    assert object_keys.chunkset_key("d1", "chunks.jsonl") == "chunksets/d1/chunks.jsonl"


def test_a_conversion_original_keeps_the_legacy_nested_prefix() -> None:
    """Stored rows already use `conversions/<id>/original/<name>`; keep reading them."""
    key = object_keys.conversion_original_key("c1", "报告 (1).pdf")

    assert key == "conversions/c1/original/报告 (1).pdf"
    assert acceptable(key)
