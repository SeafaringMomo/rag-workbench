"""AI-assisted splitting: the model names boundaries, the body is cut as-is.

Every test stubs the model. What is under test is the server-side logic: anchors
are located in the original, misses are counted rather than trusted, slices are
hard-split and merged, and a total model failure falls back to the fixed
chunker instead of producing one giant slice.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from rag_split import ai_chunking, chunking

BODY = "\n\n".join(
    f"第{index}节 这里是一段主题明确的正文内容，用于测试语义切分的边界定位。"
    for index in range(1, 12))


def document(text: str = BODY) -> dict:
    return {"source": {"converter": "test"},
            "metadata": {"page_count": 1},
            "pages": [{"page_idx": 0, "blocks": [
                {"type": "title", "text": "第一章", "level": 1},
                {"type": "text", "text": text}]}],
            "markdown": f"# 第一章\n\n{text}"}


def body_of(text: str = BODY) -> str:
    """The text the splitter actually sees (the same target the chunker uses)."""
    from rag_core.parsing.document_parser import document_text
    return document_text(document(text))


def fake_model(monkeypatch, payload_by_call):
    """Stub registry.chat; `payload_by_call` yields one JSON string per call."""
    calls: list[dict] = []
    responses = list(payload_by_call)

    def chat(model, messages, task="chat", **options):
        calls.append({"model": model, "messages": messages, "options": options})
        content = responses.pop(0) if responses else json.dumps({"boundaries": []})
        return SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content=content))])

    import rag_core.model_registry as registry_module
    monkeypatch.setattr(registry_module.registry, "chat", chat)
    return calls


def boundaries(*anchors: str) -> str:
    return json.dumps({"boundaries": [{"anchor": anchor, "title": "t",
                                       "confidence": "high"} for anchor in anchors]},
                      ensure_ascii=False)


# ------------------------------------------------------------------- windows
def test_windows_are_paragraph_aligned_and_cover_the_text() -> None:
    text = "\n\n".join(f"段落{index}" + "内容" * 100 for index in range(6))
    windows = ai_chunking.make_windows(text, 400)

    assert len(windows) > 1
    # Every window starts and ends on a paragraph boundary.
    for window in windows:
        assert text[window["start"]:window["start"] + 2] == "段落"
        assert text[window["start"]:window["end"]] == window["text"]
    # Consecutive windows overlap by one paragraph (the edge context).
    assert windows[0]["end"] >= windows[1]["start"]


def test_estimate_calls_counts_windows() -> None:
    text = "\n\n".join("内容" * 100 for _ in range(5))
    assert ai_chunking.estimate_calls(text, 300) == len(
        ai_chunking.make_windows(text, 300))


# ------------------------------------------------------------------ anchors
def test_a_located_anchor_becomes_a_slice_boundary(monkeypatch) -> None:
    body = body_of()
    anchor = body[body.index("第6节"):body.index("第6节") + 16]
    fake_model(monkeypatch, [boundaries(anchor)])

    result = ai_chunking.split_semantic(document(), options={
        "window_chars": 200, "max_chars": 500, "min_chars": 50, "workers": 1})

    assert len(result.chunks) >= 2
    starts = [chunk.start for chunk in result.chunks]
    assert body.index("第6节") in starts


def test_an_anchor_absent_from_the_original_is_dropped_and_counted(monkeypatch) -> None:
    fake_model(monkeypatch, [boundaries("这句话原文里根本没有出现过")])

    result = ai_chunking.split_semantic(document(), options={
        "window_chars": 200, "max_chars": 500, "min_chars": 50, "workers": 1})

    assert result.dropped_anchors >= 1
    # Nothing was invented: the slices still concatenate to the original text.
    body = body_of()
    assert "".join(chunk.content for chunk in result.chunks).replace("\n\n", "") \
        == body.replace("\n\n", "")


def test_slice_bodies_are_substrings_of_the_original(monkeypatch) -> None:
    body = body_of()
    anchor = body[body.index("第4节"):body.index("第4节") + 16]
    fake_model(monkeypatch, [boundaries(anchor)])

    result = ai_chunking.split_semantic(document(), options={
        "window_chars": 200, "max_chars": 500, "min_chars": 50, "workers": 1})

    for chunk in result.chunks:
        assert chunk.content in body


def test_offsets_round_trip_through_the_original(monkeypatch) -> None:
    body = body_of()
    anchor = body[body.index("第3节"):body.index("第3节") + 16]
    fake_model(monkeypatch, [boundaries(anchor)])

    result = ai_chunking.split_semantic(document(), options={
        "window_chars": 200, "max_chars": 500, "min_chars": 50, "workers": 1})

    for chunk in result.chunks:
        assert body[chunk.start:chunk.end] == chunk.content


# ------------------------------------------------------------------ parsing
def test_malformed_json_is_repaired_or_ignored() -> None:
    assert ai_chunking.parse_boundaries('{"boundaries": [') == []
    assert ai_chunking.parse_boundaries(
        '```json\n{"boundaries":[{"anchor":"abcdefghij"}]}\n```')[0]["anchor"] \
        == "abcdefghij"


def test_an_empty_boundary_list_is_valid() -> None:
    assert ai_chunking.parse_boundaries('{"boundaries":[]}') == []


# ------------------------------------------------------------------- limits
def test_oversized_slices_are_hard_split(monkeypatch) -> None:
    """No boundary means one slice, and the cap still applies."""
    fake_model(monkeypatch, ['{"boundaries":[]}'])
    long_body = "句子。" * 400

    result = ai_chunking.split_semantic(document(long_body), options={
        "window_chars": 500, "max_chars": 200, "min_chars": 40, "workers": 1})

    assert len(result.chunks) > 1
    assert all(len(chunk.content) <= 200 for chunk in result.chunks)


def test_short_slices_are_merged_into_a_neighbour(monkeypatch) -> None:
    anchor = BODY[:12]
    fake_model(monkeypatch, [boundaries(anchor)])

    result = ai_chunking.split_semantic(document(), options={
        "window_chars": 200, "max_chars": 1000, "min_chars": 2000, "workers": 1})

    # Everything is below the floor, so it is a single slice (the cap allows it).
    assert len(result.chunks) == 1


# ----------------------------------------------------------------- fallback
def test_a_total_model_failure_falls_back_to_fixed_chunking(monkeypatch) -> None:
    import rag_core.model_registry as registry_module

    def broken(*args, **kwargs):
        raise RuntimeError("model down")

    monkeypatch.setattr(registry_module.registry, "chat", broken)
    # The fallback path is stubbed whole: this test is about *whether* it is
    # taken, and `_fixed` otherwise reads the developer's own settings.
    monkeypatch.setattr(ai_chunking, "_fixed",
                        lambda doc, engine, run: [chunking.Chunk(index=0, content="固定切片")])

    result = ai_chunking.split_semantic(document(), options={
        "window_chars": 200, "max_chars": 500, "min_chars": 50,
        "workers": 1, "fallback_fixed": True})

    assert result.fallback == "fixed"
    assert [chunk.content for chunk in result.chunks] == ["固定切片"]


def test_failure_without_fallback_raises(monkeypatch) -> None:
    import rag_core.model_registry as registry_module

    def broken(*args, **kwargs):
        raise RuntimeError("model down")

    monkeypatch.setattr(registry_module.registry, "chat", broken)

    with pytest.raises(ai_chunking.SemanticChunkError) as raised:
        ai_chunking.split_semantic(document(), options={
            "window_chars": 200, "max_chars": 500, "min_chars": 50,
            "workers": 1, "fallback_fixed": False})

    # The message must carry the cause and the knob that would have absorbed it:
    # the bare "every semantic window failed" left an operator with no next step
    # when the real cause was a model-gateway timeout on every window.
    text = str(raised.value)
    assert "model down" in text, "the last error must be carried through"
    assert "AI_CHUNK_FALLBACK_FIXED" in text, "name the knob that would have helped"
    assert "of 3" in text, "say how many windows failed"


# ---------------------------------------------------------------- manifest
def test_manifest_fields_describe_the_run() -> None:
    result = ai_chunking.SemanticResult(chunks=[], model="m", windows=3,
                                        llm_calls=3, boundaries=4,
                                        dropped_anchors=1, fallback="fixed")

    fields = result.manifest_fields()

    assert fields["chunker"] == "llm_semantic"
    assert fields["llm_calls"] == 3
    assert fields["fallback"] == "fixed"


# ------------------------------------------------------------------ wiring
def test_chunk_document_routes_ai_to_the_semantic_splitter(monkeypatch) -> None:
    seen: dict = {}

    def fake_semantic(document, **kwargs):
        seen.update(kwargs)
        return [chunking.Chunk(index=0, content="x")]

    monkeypatch.setattr(ai_chunking, "chunk_semantic", fake_semantic)
    from rag_split import chunking as chunking_module
    # `chunk_semantic` is imported lazily inside chunk_document; patch the module.
    chunks = chunking_module.chunk_document("lightrag", document(), method="ai",
                                            ai_options={"max_chars": 100})

    assert [chunk.content for chunk in chunks] == ["x"]
    assert seen["options"] == {"max_chars": 100}
