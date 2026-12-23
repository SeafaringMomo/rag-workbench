"""Both engines' chunkers, and the readable intermediate document.

The point of the chunk-only mode is that the download is the same document the
engine would index, so these pin: each engine counts its own unit, the LightRAG
path really is LightRAG's tokenizer (not a lookalike), and the Markdown renders
and parses back losslessly. LightRAG's chunker is real here — the package is an
optional extra, so the tests skip when it is absent.
"""
from __future__ import annotations

import pytest

from rag_core.chunkers import char, token, units
from rag_workbench.split_plane import chunking

DOCUMENT = {
    "source": {"converter": "test"},
    "metadata": {"page_count": 2},
    "pages": [
        {"page_idx": 0, "blocks": [
            {"type": "title", "text": "第一章", "level": 1},
            {"type": "text", "text": "这是第一页的正文。" * 40}]},
        {"page_idx": 1, "blocks": [
            {"type": "title", "text": "第二章", "level": 1},
            {"type": "text", "text": "这是第二页的正文。" * 40}]},
    ],
    "markdown": "# 第一章\n\n" + "这是第一页的正文。" * 40
                + "\n\n# 第二章\n\n" + "这是第二页的正文。" * 40,
}


def lightrag_installed() -> bool:
    try:
        import lightrag  # noqa: F401
        return True
    except ImportError:
        return False


# ------------------------------------------------------------------- native
def test_native_chunks_use_the_character_chunker() -> None:
    chunks = chunking.chunk_document("native", DOCUMENT, 100, 10)

    assert len(chunks) > 1
    assert all(chunk.tokens is None for chunk in chunks)
    # The workbench chunker never exceeds the character limit it was given.
    assert all(len(chunk.content) <= 100 for chunk in chunks)


def test_native_provenance_points_at_the_page_and_heading() -> None:
    chunks = chunking.chunk_document("native", DOCUMENT, 100, 0)

    assert chunks[0].page == 0
    assert chunks[0].section == "第一章"
    assert chunks[-1].page == 1
    assert chunks[-1].section == "第二章"


def test_an_empty_document_yields_no_chunks() -> None:
    empty = {"markdown": "", "pages": [], "metadata": {}}
    assert chunking.chunk_document("native", empty, 100, 0) == []


def test_native_limits_are_validated() -> None:
    with pytest.raises(ValueError, match="between 100 and 20000"):
        chunking.chunk_document("native", DOCUMENT, 50, 0)
    with pytest.raises(ValueError, match="smaller than chunk_size"):
        chunking.chunk_document("native", DOCUMENT, 200, 200)


# ----------------------------------------------------------------- lightrag
@pytest.mark.skipif(not lightrag_installed(), reason="LightRAG extra not installed")
def test_lightrag_chunks_are_measured_in_tokens() -> None:
    chunks = chunking.chunk_document("lightrag", DOCUMENT, 100, 10)

    assert len(chunks) > 1
    assert all(chunk.tokens for chunk in chunks)
    # Tokens, not characters: the two limits would disagree because CJK text
    # packs roughly one token per character here.
    assert all(chunk.tokens <= 100 + 2 for chunk in chunks)


@pytest.mark.skipif(not lightrag_installed(), reason="LightRAG extra not installed")
def test_lightrag_slices_come_from_lightrags_own_chunker() -> None:
    """A re-implementation would drift; this pins the real call."""
    from lightrag.chunker.token_size import chunking_by_fixed_token

    raw = chunking.split_lightrag(DOCUMENT["markdown"], 120, 10)
    expected = chunking_by_fixed_token(
        chunking.lightrag_tokenizer(), chunking.lightrag_text(DOCUMENT["markdown"]),
        120, chunk_overlap_token_size=10)

    assert [item["content"] for item in raw] == [item["content"] for item in expected]


@pytest.mark.skipif(not lightrag_installed(), reason="LightRAG extra not installed")
def test_lightrag_rejects_limits_lightrag_itself_rejects() -> None:
    with pytest.raises(ValueError, match="between 64 and 20000"):
        chunking.split_lightrag("text", 50, 0)
    with pytest.raises(ValueError, match="smaller than chunk_size"):
        chunking.split_lightrag("text", 200, 200)


def test_lightrag_without_the_package_fails_loudly(monkeypatch) -> None:
    from rag_core import lightrag_runtime

    def refuse():
        raise lightrag_runtime.LightRAGRuntimeError("no lightrag")

    monkeypatch.setattr(lightrag_runtime, "ensure_importable", refuse)
    with pytest.raises(ValueError, match="LightRAG is not available"):
        chunking.require_lightrag_chunker()


def test_chunk_unit_names_the_engines_unit() -> None:
    assert chunking.chunk_unit("native") == "char"
    assert chunking.chunk_unit("lightrag") == "token"
    assert chunking.chunk_unit("") == "char"


def test_both_chunkers_live_below_both_planes() -> None:
    """Both chunkers sit in the contract layer, not in either plane.

    The character chunker's documented floor is 100 characters (the same
    validation the native embedder has always applied), so the smoke call uses
    a legal size rather than an arbitrary small one.
    """
    assert units.chunk_unit("lightrag") == "token"
    assert units.chunk_unit("native") == "char"
    assert char.split_text("a b c", 100, 0) == ["a b c"]
    assert token.MIN_LIGHTRAG_CHUNK_TOKENS == 64


# ---------------------------------------------------------------- rendering
def test_markdown_carries_a_marker_per_slice() -> None:
    chunks = chunking.chunk_document("native", DOCUMENT, 100, 0)
    manifest = {"filename": "a.md", "engine": "native", "chunk_unit": "char",
                "chunk_size": 100, "chunk_overlap": 0, "chars": 400}

    markdown = chunking.render_markdown(chunks, manifest)

    assert markdown.count("<!-- chunk ") == len(chunks)
    assert "index=0" in markdown


def test_markdown_round_trips_through_the_parser() -> None:
    chunks = chunking.chunk_document("native", DOCUMENT, 100, 0)
    manifest = {"filename": "a.md", "engine": "native", "chunk_unit": "char",
                "chunk_size": 100, "chunk_overlap": 0, "chars": 400}

    recovered = chunking.parse_markdown(chunking.render_markdown(chunks, manifest))

    assert [item["content"] for item in recovered] == [chunk.content for chunk in chunks]
    assert [item["page"] for item in recovered] == [chunk.page for chunk in chunks]
    assert [item["section"] for item in recovered] == [chunk.section for chunk in chunks]


def test_a_slice_containing_a_heading_or_rule_does_not_confuse_the_parser() -> None:
    """The marker is the only structure; the body must be opaque."""
    tricky = chunking.Chunk(index=0, content="# not a marker\n\n---\n\ntail", page=3,
                            section='引号 " 与 \\ 反斜杠')
    markdown = chunking.render_markdown([tricky], {"filename": "x.md", "engine": "native",
                                                   "chunk_unit": "char",
                                                   "chunk_size": 100, "chunk_overlap": 0,
                                                   "chars": 10})

    recovered = chunking.parse_markdown(markdown)

    assert len(recovered) == 1
    assert recovered[0]["content"] == tricky.content
    assert recovered[0]["section"] == tricky.section


def test_jsonl_is_one_object_per_line() -> None:
    import json

    chunks = [chunking.Chunk(index=0, content="甲", page=0, section="S"),
              chunking.Chunk(index=1, content="乙", page=1)]

    lines = [json.loads(line) for line in chunking.render_jsonl(chunks).splitlines()]

    assert [line["content"] for line in lines] == ["甲", "乙"]
    assert lines[0]["section"] == "S"
