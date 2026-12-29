"""Local staging: the chunk set on disk, independent of every database.

Splitting must work while Milvus, Neo4j and the MCP gateway are down, so the
staging area is tested as a store on its own: it round-trips slices, refuses a
path-escaping id, and builds the download archive from what it has.
"""
from __future__ import annotations

import io
import json
import zipfile

import pytest

from rag_split import chunking
from rag_core.shared import staging


@pytest.fixture()
def root(tmp_path, monkeypatch):
    class FakeSettings:
        staging_dir = str(tmp_path / "staging")
    monkeypatch.setattr(staging, "settings", FakeSettings)
    return tmp_path / "staging"


CHUNKS = [chunking.Chunk(index=0, content="第一片", page=0, section="一"),
          chunking.Chunk(index=1, content="第二片", page=1)]


# ------------------------------------------------------------------ writing
def test_a_chunk_set_round_trips(root) -> None:
    manifest = {"filename": "a.md", "engine": "lightrag"}
    key = staging.save_chunkset(doc_id="d1", chunks=CHUNKS, manifest=manifest,
                                text="第一片\n第二片")

    assert key == "d1"
    assert staging.has_chunkset("d1")
    assert [chunk.content for chunk in staging.load_chunks("d1")] == ["第一片", "第二片"]
    assert staging.load_text("d1") == "第一片\n第二片"
    assert staging.load_manifest("d1")["filename"] == "a.md"


def test_offsets_survive_the_round_trip(root) -> None:
    chunks = [chunking.Chunk(index=0, content="甲", start=0, end=1),
              chunking.Chunk(index=1, content="乙", start=1, end=2)]
    staging.save_chunkset(doc_id="d1", chunks=chunks, manifest={}, text="甲乙")

    loaded = staging.load_chunks("d1")

    assert [(chunk.start, chunk.end) for chunk in loaded] == [(0, 1), (1, 2)]


def test_a_missing_chunk_set_is_an_error(root) -> None:
    with pytest.raises(staging.StagingError):
        staging.load_chunks("missing")


def test_a_path_escaping_id_is_refused(root) -> None:
    for bad in ("../evil", "a/b", "..", ""):
        with pytest.raises(staging.StagingError):
            staging.document_dir(bad)


# ---------------------------------------------------------------- originals
def test_the_original_is_staged_next_to_its_slices(root) -> None:
    staging.save_source("d1", "report.pdf", b"%PDF-1.4")

    path = staging.source_path("d1")

    assert path is not None and path.suffix == ".pdf"
    assert path.read_bytes() == b"%PDF-1.4"


def test_removal_takes_the_whole_directory(root) -> None:
    staging.save_source("d1", "a.md", b"x")
    staging.save_chunkset(doc_id="d1", chunks=CHUNKS, manifest={}, text="x")

    staging.remove_document("d1")

    assert not staging.document_dir("d1").exists()
    # Removing a document that is already gone is not an error.
    staging.remove_document("d1")


def test_usage_counts_documents_and_bytes(root) -> None:
    staging.save_source("d1", "a.md", b"12345")
    staging.save_source("d2", "b.md", b"123")

    stats = staging.usage()

    assert stats["documents"] == 2
    assert stats["bytes"] >= 8


# --------------------------------------------------------------- downloads
def test_the_archive_contains_the_readable_slice_set(root) -> None:
    staging.save_chunkset(doc_id="d1", chunks=CHUNKS,
                          manifest={"filename": "a.md"}, text="第一片\n第二片")
    staging.save_source("d1", "a.md", b"source body")

    payload = staging.build_zip("d1", "a.md")

    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        names = set(archive.namelist())
        markdown = archive.read("chunks.md").decode("utf-8")
        manifest = json.loads(archive.read("manifest.json"))
    assert {"chunks.md", "chunks.jsonl", "text.txt", "manifest.json",
            "source.md"} <= names
    assert "<!-- chunk index=0" in markdown
    assert manifest["filename"] == "a.md"


def test_the_parse_bundle_is_optional(root) -> None:
    staging.save_chunkset(doc_id="d1", chunks=CHUNKS, manifest={}, text="x")
    with pytest.raises(staging.StagingError):
        staging.build_parse_zip("d1")


def test_a_mineru_bundle_is_stored_and_zipped(root) -> None:
    bundle = staging.save_parse_bundle(
        "d1", markdown="# m", content_list=[{"type": "text"}],
        images={"img1.png": b"png"})

    payload = staging.build_parse_zip("d1")

    assert bundle.is_file()
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        assert {"markdown.md", "content_list.json", "images/img1.png"} \
            <= set(archive.namelist())


# --------------------------------------------------------------- manifest
def test_the_manifest_records_the_chunker_and_parse_engine(root) -> None:
    manifest = staging.build_manifest(
        doc_id="d1", filename="a.md", chunker="ai", chunk_unit="token",
        chunk_size=1200, chunk_overlap=100, chunks=CHUNKS, chars=8,
        parse_engine="mineru",
        extra={"chunker": "llm_semantic", "llm_calls": 3})

    # Extra fields may not overwrite the base record.
    assert manifest["chunker"] == "ai"
    assert manifest["parse_engine"] == "mineru"
    assert manifest["llm_calls"] == 3
    assert manifest["chunk_count"] == 2


def test_mineru_raw_artifacts_reach_the_download(root) -> None:
    """The bundle must carry what MinerU's own UI exports, not a subset.

    The request used to send `return_middle_json=false` / `return_model_output=
    false`, so the same document downloaded here was visibly smaller than the
    export from MinerU's UI. The layout and model JSON are inspection artifacts —
    indexing never reads them — but a download that silently omits them looks
    like a broken conversion.
    """
    staging.save_parse_bundle(
        "d1", markdown="# m", content_list=[{"type": "text"}],
        middle_json='{"pdf_info": []}', model_output='{"layout": []}')

    with zipfile.ZipFile(io.BytesIO(staging.build_parse_zip("d1"))) as archive:
        names = set(archive.namelist())
        middle = archive.read("middle.json").decode()
        model = archive.read("model_output.json").decode()

    assert {"markdown.md", "content_list.json", "middle.json",
            "model_output.json"} <= names
    assert middle == '{"pdf_info": []}'
    assert model == '{"layout": []}'


def test_a_bundle_without_raw_artifacts_still_works(root) -> None:
    """A MinerU build that does not return them must not break the download."""
    staging.save_parse_bundle("d1", markdown="# m", content_list=[])

    with zipfile.ZipFile(io.BytesIO(staging.build_parse_zip("d1"))) as archive:
        names = set(archive.namelist())

    assert names == {"markdown.md", "content_list.json"}
