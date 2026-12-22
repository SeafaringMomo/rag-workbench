"""Chunk provenance: every chunk knows the page and heading it came from.

The chunker sees only flattened text, so a citation is only as good as the
mapping back to the parsed structure. These tests pin that mapping and the way
it travels into the vector store.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from rag_workbench.parsing.document_parser import (blocks_to_markdown, build_document,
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
    from rag_workbench import runtime

    recorder = RecordingVectors()
    monkeypatch.setattr(runtime, "runtime",
                        lambda: SimpleNamespace(vectors=lambda: recorder))
    return recorder


def test_insert_chunks_sends_per_chunk_page_and_section(vectors) -> None:
    from rag_workbench.services import embedding

    provenance = [{"page": 0, "section": "Overview"},
                  {"page": 1, "section": "Retrieval"}]

    written = embedding.insert_chunks(
        "doc1", "guide.docx", ["first", "second"],
        embedding_model="bge-m3", collection_name="tmp_documents",
        vectors=[[0.1, 0.2], [0.3, 0.4]], provenance=provenance,
        title="guide", url="minio://bucket/documents/doc1/guide.docx")

    assert written == 2
    rows = vectors.writes[0]["rows"]
    assert [row.page for row in rows] == [0, 1]
    assert [row.section for row in rows] == ["Overview", "Retrieval"]
    assert rows[0].title == "guide"
    assert rows[0].url == "minio://bucket/documents/doc1/guide.docx"


def test_insert_chunks_falls_back_to_the_first_heading_as_title(vectors) -> None:
    """No explicit title: use the first section, not the file name."""
    from rag_workbench.services import embedding

    embedding.insert_chunks(
        "doc1", "guide.docx", ["first"],
        collection_name="tmp_documents", vectors=[[0.1, 0.2]],
        provenance=[{"page": 3, "section": "3.2 Measured throughput"}])

    row = vectors.writes[0]["rows"][0]
    assert row.title == "3.2 Measured throughput"
    assert row.page == 3


def test_insert_chunks_without_provenance_still_writes(vectors) -> None:
    """Old callers must keep working: provenance is optional."""
    from rag_workbench.services import embedding

    embedding.insert_chunks("doc1", "guide.docx", ["only"],
                            collection_name="tmp_documents", vectors=[[0.1, 0.2]])

    row = vectors.writes[0]["rows"][0]
    assert row.page is None
    assert row.section is None
    assert row.title == "guide.docx"


def test_carry_over_provenance_matches_reindexed_chunks_by_text(monkeypatch) -> None:
    """Re-indexing keeps the page of an unchanged chunk and blanks a changed one."""
    from rag_workbench import runtime
    from rag_workbench.ports.vectors import VectorHit
    from rag_workbench.services import documents

    class Previous:
        def document_chunks(self, name, doc):
            return [VectorHit(chunk_id="d1-0", document_id="doc1",
                              content="kept chunk", score=0.0, page=7,
                              metadata={"section": "Appendix"}),
                    VectorHit(chunk_id="d1-1", document_id="doc1",
                              content="old wording", score=0.0, page=9,
                              metadata={"section": "Old"})]

    monkeypatch.setattr(runtime, "runtime",
                        lambda: SimpleNamespace(vectors=lambda: Previous()))

    carried = documents._carry_over_provenance("doc1", "tmp_documents",
                                               ["kept chunk", "new wording"])

    assert carried == [{"page": 7, "section": "Appendix"},
                       {"page": None, "section": None}]


def test_carry_over_provenance_survives_a_read_failure(monkeypatch) -> None:
    """A failed lookup leaves provenance unset rather than failing the reindex."""
    from rag_workbench import runtime
    from rag_workbench.services import documents

    class Broken:
        def document_chunks(self, name, doc):
            raise RuntimeError("collection missing")

    monkeypatch.setattr(runtime, "runtime",
                        lambda: SimpleNamespace(vectors=lambda: Broken()))

    assert documents._carry_over_provenance("doc1", "tmp_documents", ["x"]) is None
