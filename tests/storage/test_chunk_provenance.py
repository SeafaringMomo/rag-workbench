"""Chunk provenance: every chunk knows the page and heading it came from.

The chunker sees only flattened text, so a citation is only as good as the
mapping back to the parsed structure. These tests pin that mapping and the way
it travels into the vector store.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from rag_core.parsing.document_parser import (blocks_to_markdown, build_document,
                                               chunk_provenance)


def make_document(pages: list[dict]) -> dict:
    return build_document("guide.docx", b"raw", pages, blocks_to_markdown(pages),
                          converter="test")


def test_chunks_map_to_their_own_pages_and_headings() -> None:
    document = make_document([
        {"page_idx": 0, "blocks": [{"type": "title", "text": "Overview", "level": 1},
                                   {"type": "text", "text": "Ingest stores chunks."}]},
        {"page_idx": 1, "blocks": [{"type": "title", "text": "Retrieval", "level": 1},
                                   {"type": "text", "text": "Queries match vectors."}]},
        {"page_idx": 2, "blocks": [{"type": "title", "text": "Storage", "level": 1},
                                   {"type": "text", "text": "Originals live in MinIO."}]},
    ])
    chunks = ["# Overview\n\nIngest stores chunks.",
              "# Retrieval\n\nQueries match vectors.",
              "# Storage\n\nOriginals live in MinIO."]

    mapping = chunk_provenance(document, chunks)

    assert [item["page"] for item in mapping] == [0, 1, 2]
    assert [item["section"] for item in mapping] == ["Overview", "Retrieval", "Storage"]


def test_section_is_the_nearest_preceding_heading_not_the_document_title() -> None:
    """A chunk deep in the document cites its own section."""
    document = make_document([
        {"page_idx": 0, "blocks": [{"type": "title", "text": "Chapter", "level": 1},
                                   {"type": "text", "text": "Intro paragraph."},
                                   {"type": "title", "text": "3.2 Measured throughput",
                                    "level": 2},
                                   {"type": "text", "text": "We measured 42 req/s."}]},
    ])
    chunks = ["## 3.2 Measured throughput\n\nWe measured 42 req/s."]

    mapping = chunk_provenance(document, chunks)

    assert mapping[0]["section"] == "3.2 Measured throughput"
    assert mapping[0]["page"] == 0


def test_document_without_pages_yields_none_rather_than_wrong_metadata() -> None:
    """A parser with no page structure must degrade, not invent page 0."""
    document = build_document("plain.txt", b"raw", [],
                              "Only body text.\n\nSecond paragraph.",
                              converter="text")

    mapping = chunk_provenance(document, ["Only body text.", "Second paragraph."])

    assert mapping == [{"page": None, "section": None},
                       {"page": None, "section": None}]


def test_unfindable_chunk_does_not_shift_the_others() -> None:
    document = make_document([
        {"page_idx": 0, "blocks": [{"type": "text", "text": "Alpha."}]},
        {"page_idx": 1, "blocks": [{"type": "text", "text": "Beta."}]},
    ])

    mapping = chunk_provenance(document, ["not in the document", "Beta."])

    assert mapping[0] == {"page": None, "section": None}
    assert mapping[1]["page"] == 1


def test_repeated_text_maps_in_chunk_order() -> None:
    """The same sentence on two pages must not both claim the first page."""
    document = make_document([
        {"page_idx": 0, "blocks": [{"type": "title", "text": "A", "level": 1},
                                   {"type": "text", "text": "Same sentence."}]},
        {"page_idx": 1, "blocks": [{"type": "title", "text": "B", "level": 1},
                                   {"type": "text", "text": "Same sentence."}]},
    ])

    mapping = chunk_provenance(document, ["# A\n\nSame sentence.", "# B\n\nSame sentence."])

    assert [item["page"] for item in mapping] == [0, 1]



class RecordingVectors:
    """A vector port that records what it was asked to write."""

    def __init__(self) -> None:
        self.writes: list[dict] = []

    def upsert(self, collection, document_id, rows, *, replace=False):
        self.writes.append({"collection": collection,
                            "document_id": document_id, "rows": rows,
                            "replace": replace})
        return len(rows)


@pytest.fixture()
def vectors(monkeypatch) -> RecordingVectors:
    from rag_storage import runtime

    recorder = RecordingVectors()
    monkeypatch.setattr(runtime, "runtime",
                        lambda: SimpleNamespace(vectors=lambda: recorder))
    return recorder
