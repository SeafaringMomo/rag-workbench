"""QA pair generation: one model call per slice, validated and deduplicated.

Every test stubs the model. The properties pinned here are the ones that decide
whether the output is usable: the requested count is a ceiling, a short slice
gets a lower ceiling rather than padded questions, refusals and duplicates are
dropped, and one failed slice does not discard the rest.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from rag_split import chunking, qa
from rag_core.shared import staging


@pytest.fixture()
def staged(tmp_path, monkeypatch):
    """A staged document with three slices, in a temporary staging root."""
    class FakeSettings:
        staging_dir = str(tmp_path / "staging")
        qa_pairs_per_chunk = 3
        qa_max_pairs_per_chunk = 10
        qa_workers = 1
        qa_model = ""
        chat_model = "chat-x"

    monkeypatch.setattr(staging, "settings", FakeSettings)
    doc_id = "doc1"
    chunks = [
        chunking.Chunk(index=0, content="第一片的内容很长。" * 40, section="第一节"),
        chunking.Chunk(index=1, content="短。", section="第二节"),
        chunking.Chunk(index=2, content="第三片的内容。" * 40),
    ]
    staging.save_chunkset(doc_id=doc_id, chunks=chunks, text="全文",
                          manifest={"filename": "a.md"})
    return doc_id, chunks


def fake_model(monkeypatch, per_chunk: dict[int, object]):
    """Stub chat; `per_chunk` maps a slice index to JSON text or an exception."""
    calls: list[int] = []
    # A plain dict lookup would run before the response handling, so an
    # exception stored as a value doubles as the failure injection.
    failing = {index for index, value in per_chunk.items()
               if isinstance(value, Exception)}

    def chat(model, messages, task="chat", **options):
        prompt = messages[-1]["content"]
        index = int(prompt.split("第 ")[1].split(" 片")[0])
        calls.append(index)
        if index in failing:
            raise per_chunk[index]
        return SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content=per_chunk.get(
                index, '{"pairs":[]}')))])

    import rag_core.model_registry as registry_module
    monkeypatch.setattr(registry_module.registry, "chat", chat)
    return calls


def pairs_json(*items: tuple[str, str]) -> str:
    return json.dumps({"pairs": [{"question": q, "answer": a} for q, a in items]},
                      ensure_ascii=False)


# -------------------------------------------------------------------- count
def test_the_requested_count_is_a_ceiling_not_a_quota(staged, monkeypatch) -> None:
    doc_id, _ = staged
    fake_model(monkeypatch, {
        0: pairs_json(("第一个问题？", "第一个答案，足够长。"),
                      ("第二个问题？", "第二个答案，也足够长。")),
        1: pairs_json(),
        2: pairs_json(),
    })

    run = qa.generate_for_document(doc_id, pairs_per_chunk=3)

    assert len(run.pairs) == 2


def test_a_short_slice_is_capped_at_one_pair(staged, monkeypatch) -> None:
    doc_id, _ = staged
    seen_prompts: list[str] = []

    def chat(model, messages, task="chat", **options):
        seen_prompts.append(messages[-1]["content"])
        return SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content=pairs_json()))])

    import rag_core.model_registry as registry_module
    monkeypatch.setattr(registry_module.registry, "chat", chat)

    qa.generate_for_document(doc_id, pairs_per_chunk=3)

    short_prompt = next(text for text in seen_prompts if "第 1 片" in text)
    assert "至多 1 个" in short_prompt


def test_the_model_overproducing_is_truncated(staged, monkeypatch) -> None:
    doc_id, _ = staged
    fake_model(monkeypatch, {
        0: pairs_json(*[(f"问题{i}足够长？", f"答案{i}也足够长。") for i in range(6)]),
        1: pairs_json(),
        2: pairs_json(),
    })

    run = qa.generate_for_document(doc_id, pairs_per_chunk=2)

    assert len(run.pairs) == 2


# -------------------------------------------------------------- validation
def test_refusals_and_short_answers_are_dropped(staged, monkeypatch) -> None:
    doc_id, _ = staged
    fake_model(monkeypatch, {
        0: pairs_json(("有效的问题是什么？", "这是一个有效的答案。"),
                      ("无法回答的问题？", "无法回答该问题。"),
                      ("太短的问题？", "短"),
                      ("x", "答案足够长但是没有有效问题。")),
        1: pairs_json(),
        2: pairs_json(),
    })

    run = qa.generate_for_document(doc_id, pairs_per_chunk=4)

    assert [pair["question"] for pair in run.pairs] == ["有效的问题是什么？"]


def test_duplicate_questions_across_slices_collapse(staged, monkeypatch) -> None:
    doc_id, _ = staged
    same = ("重复的问题是什么？", "重复的答案，足够长。")
    fake_model(monkeypatch, {
        0: pairs_json(same),
        1: pairs_json(),
        2: pairs_json(same),
    })

    run = qa.generate_for_document(doc_id, pairs_per_chunk=3)

    assert len(run.pairs) == 1
    assert run.pairs[0]["chunk_index"] == 0


def test_question_normalisation_ignores_punctuation_and_case(staged) -> None:
    assert qa.normalise_question("What is RAG?") == qa.normalise_question("what is rag")


# ------------------------------------------------------------- failure mode
def test_one_failed_slice_does_not_lose_the_others(staged, monkeypatch) -> None:
    doc_id, _ = staged
    fake_model(monkeypatch, {
        0: pairs_json(("第一问是什么？", "第一答足够长的内容。")),
        1: RuntimeError("model down"),
        2: pairs_json(("第三问是什么？", "第三答足够长的内容。")),
    })

    run = qa.generate_for_document(doc_id, pairs_per_chunk=3)

    assert run.failed_chunks == [1]
    assert len(run.pairs) == 2


def test_malformed_json_yields_no_pairs_but_does_not_raise(staged, monkeypatch) -> None:
    doc_id, _ = staged
    fake_model(monkeypatch, {0: "{not json", 1: "", 2: "```json\n{}\n```"})

    run = qa.generate_for_document(doc_id, pairs_per_chunk=3)

    assert run.pairs == []


def test_zero_pairs_means_no_calls(staged, monkeypatch) -> None:
    doc_id, _ = staged
    calls: list[int] = []

    def chat(model, messages, task="chat", **options):
        calls.append(1)
        return SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content='{"pairs":[]}'))])

    import rag_core.model_registry as registry_module
    monkeypatch.setattr(registry_module.registry, "chat", chat)

    run = qa.generate_for_document(doc_id, pairs_per_chunk=0)

    assert run.pairs == []
    assert calls == []


# ---------------------------------------------------------------- artifacts
def test_pairs_are_stored_with_their_slice_provenance(staged, monkeypatch) -> None:
    doc_id, _ = staged
    fake_model(monkeypatch, {
        0: pairs_json(("第一问是什么？", "第一答足够长的内容。")),
        1: pairs_json(),
        2: pairs_json(),
    })

    qa.generate_for_document(doc_id, pairs_per_chunk=3)

    stored = qa.load_pairs(doc_id)
    assert stored[0]["chunk_index"] == 0
    assert stored[0]["section"] == "第一节"
    assert stored[0]["filename"] == "a.md"


def test_the_zip_holds_jsonl_csv_and_manifest(staged, monkeypatch) -> None:
    import io
    import zipfile

    doc_id, _ = staged
    fake_model(monkeypatch, {
        0: pairs_json(("第一问是什么？", "第一答足够长的内容。")),
        1: pairs_json(),
        2: pairs_json(),
    })
    qa.generate_for_document(doc_id, pairs_per_chunk=3)

    payload = qa.build_zip(doc_id)

    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        names = set(archive.namelist())
        first = json.loads(archive.read("qa.jsonl").decode().splitlines()[0])
        header = archive.read("qa.csv").decode().splitlines()[0]
    assert names == {"qa.jsonl", "qa.csv", "manifest.json"}
    assert first["question"] == "第一问是什么？"
    assert header.startswith("chunk_index,")


def test_pairs_round_trip_through_their_file(staged, monkeypatch) -> None:
    doc_id, _ = staged
    fake_model(monkeypatch, {
        0: pairs_json(("问一是什么？", "答一足够长的内容。")),
        1: pairs_json(), 2: pairs_json(),
    })
    run = qa.generate_for_document(doc_id, pairs_per_chunk=3)

    assert qa.load_pairs(doc_id) == run.pairs


def test_a_run_with_no_pairs_writes_no_empty_jsonl(staged, monkeypatch) -> None:
    """An empty `qa.jsonl` downloads as a zip "with files but no content".

    Regression: `_write` always wrote the file, so a document whose every answer
    was a refusal — or whose every call failed — produced a 0-byte `qa.jsonl`,
    and `build_zip` packaged it. The download then looked broken rather than
    empty, which is exactly how it was reported.
    """
    doc_id, _ = staged
    # Every answer is a refusal, so `parse_pairs` keeps nothing.
    fake_model(monkeypatch, {
        0: pairs_json(("这件事影响有多大？", "无法回答，资料不足。")),
        1: pairs_json(), 2: pairs_json(),
    })

    run = qa.generate_for_document(doc_id, pairs_per_chunk=3)

    assert run.pairs == []
    qa_path = staging.document_dir(doc_id) / "qa" / "qa.jsonl"
    assert not qa_path.exists(), "an empty jsonl must not be written at all"


def test_the_empty_zip_explains_itself(staged, monkeypatch) -> None:
    """A reviewer needs to know why the download has no pairs."""
    import io
    import zipfile
    import json as _json

    doc_id, _ = staged
    fake_model(monkeypatch, {0: pairs_json(), 1: pairs_json(), 2: pairs_json()})
    qa.generate_for_document(doc_id, pairs_per_chunk=3)

    with zipfile.ZipFile(io.BytesIO(qa.build_zip(doc_id))) as archive:
        names = set(archive.namelist())
        note = archive.read("README.txt").decode()
        manifest = _json.loads(archive.read("manifest.json").decode())

    assert "qa.jsonl" not in names and "qa.csv" not in names
    assert {"README.txt", "manifest.json"} == names
    assert "没有生成任何问答对" in note
    assert manifest["pairs"] == 0 and manifest["status"] == "empty"


def test_failed_calls_are_named_in_the_empty_zip(staged, monkeypatch) -> None:
    """A gateway failure must be distinguishable from "the model answered nothing"."""
    import io
    import zipfile

    doc_id, _ = staged

    def boom(*_a, **_k):
        raise RuntimeError("gateway timed out")

    import rag_core.model_registry as registry_module
    monkeypatch.setattr(registry_module.registry, "chat", boom)

    qa.generate_for_document(doc_id, pairs_per_chunk=3)

    with zipfile.ZipFile(io.BytesIO(qa.build_zip(doc_id))) as archive:
        note = archive.read("README.txt").decode()
    assert "失败" in note and "重试" in note


def test_a_stale_pair_file_is_removed_by_a_run_that_produces_nothing(
        staged, monkeypatch) -> None:
    """Pairs from an earlier run must not survive one that produced none.

    Otherwise the download shows questions the model no longer stands behind,
    and the manifest's `pairs: 0` contradicts the file beside it.
    """
    doc_id, _ = staged
    fake_model(monkeypatch, {0: pairs_json(("旧问题是什么？", "这是一段足够长的旧答案内容。")),
                             1: pairs_json(), 2: pairs_json()})
    assert qa.generate_for_document(doc_id, pairs_per_chunk=3).pairs

    fake_model(monkeypatch, {0: pairs_json(), 1: pairs_json(), 2: pairs_json()})
    assert qa.generate_for_document(doc_id, pairs_per_chunk=3).pairs == []

    assert qa.load_pairs(doc_id) == []
