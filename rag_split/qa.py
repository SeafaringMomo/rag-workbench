"""Question/answer pairs generated from a document's slices.

Each slice costs one model call. The model is asked for at most N pairs and may
return fewer — a short slice cannot support three distinct questions, and
padding it would only teach the evaluator to ignore the output.

What is stored is a plain JSONL file next to the chunk set, so a pair can be
traced to the slice that produced it and the whole set can be downloaded
without reaching for a database.
"""
from __future__ import annotations

import csv
import contextvars
import io
import json
import logging
import re
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone

from rag_core.shared.settings import RunSettings, resolve
from rag_core.shared import staging
from rag_split.chunking import Chunk

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """你是文档问答对生成器。只依据给定的文本切片生成问答对。

规则：
1. 问题必须能仅凭该切片回答，不得引入切片之外的事实；
2. 答案要具体，直接引用或复述切片中的关键信息，不要写「根据文档」「如上所述」；
3. 问题彼此不重复，尽量覆盖切片的不同信息点；
4. 只输出 JSON，不要 Markdown 代码块，不要任何解释。"""

USER_TEMPLATE = """文本切片（第 {index} 片{section}）：
\"\"\"
{content}
\"\"\"

请生成至多 {pairs} 个问答对，输出：
{{"pairs":[{{"question":"...","answer":"..."}}]}}"""

# A slice shorter than this cannot support more than one pair.
SHORT_SLICE_CHARS = 200
# Chinese questions are compact: "第一个问题？" is a complete question in six
# characters, so the floor is set for CJK, not for English words.
MIN_QUESTION_CHARS = 4
MAX_QUESTION_CHARS = 300
MIN_ANSWER_CHARS = 8
# Answers that open like this are refusals, not answers.
REFUSAL_PREFIXES = ("无法回答", "资料不足", "未提及", "文中没有", "没有提到",
                    "无法确定", "not enough", "cannot answer", "no information")


@dataclass
class QARun:
    """The outcome of one generation pass over a chunk set."""

    pairs: list[dict]
    calls: int = 0
    failed_chunks: list[int] = None  # type: ignore[assignment]
    truncated: int = 0

    def __post_init__(self) -> None:
        if self.failed_chunks is None:
            self.failed_chunks = []

    def manifest_fields(self) -> dict:
        return {"qa_pairs": len(self.pairs), "qa_calls": self.calls,
                "qa_failed_chunks": self.failed_chunks,
                "qa_truncated": self.truncated}


def generate_for_document(doc_id: str, *, pairs_per_chunk: int | None = None,
                          model: str | None = None, chunks: list[Chunk] | None = None,
                          filename: str = "", workers: int | None = None,
                          snapshot: RunSettings | None = None,
                          progress=None) -> QARun:
    """Generate pairs for one staged document and write `qa/qa.jsonl`."""
    snapshot = resolve(snapshot)
    slices = chunks if chunks is not None else staging.load_chunks(doc_id)
    manifest = staging.load_manifest(doc_id) if not filename else {}
    name = filename or manifest.get("filename") or ""
    # `0` is a meaningful request ("generate none"), so it must not be folded
    # into the default by `or`.
    target = (snapshot.qa.pairs_per_chunk
              if pairs_per_chunk is None else int(pairs_per_chunk))
    target = max(0, min(int(target), snapshot.qa.max_pairs_per_chunk))
    if target == 0:
        return QARun(pairs=[])

    run = QARun(pairs=[])
    if not slices:
        _write(doc_id, run, model or _model_name(model, snapshot), target)
        return run

    # A short slice is asked for fewer pairs up front, rather than being asked
    # for the full count and then truncated: a slice that cannot support three
    # questions should not encourage the model to invent two.
    pair_limit = {chunk.index: _limit_for(chunk, target) for chunk in slices}
    prompts = {chunk.index: _messages(chunk, pair_limit[chunk.index])
               for chunk in slices}

    def ask(chunk: Chunk) -> tuple[int, list[dict]]:
        from rag_core.model_registry import registry
        response = registry.chat(model or None, prompts[chunk.index], task="qa",
                                 response_format={"type": "json_object"})
        content = response.choices[0].message.content or ""
        return chunk.index, parse_pairs(content, limit=pair_limit[chunk.index])

    worker_count = max(1, int(workers or snapshot.qa.workers))
    results: dict[int, list[dict]] = {}
    if worker_count == 1 or len(slices) == 1:
        for chunk in slices:
            try:
                index, pairs = ask(chunk)
            except Exception as exc:
                logger.warning("QA generation failed chunk=%s error=%s", chunk.index, exc)
                run.failed_chunks.append(chunk.index)
                if progress:
                    progress("qa", f"第 {chunk.index} 片生成失败：{exc}")
                continue
            run.calls += 1
            results[index] = pairs
            if progress:
                progress("qa", f"第 {chunk.index + 1}/{len(slices)} 片完成，"
                                f"{len(pairs)} 对")
    else:
        # `submit()` does not copy the caller's context, so a QA call issued
        # from this pool would record `other` instead of the split domain. Each
        # submission takes its own snapshot: one shared `Context` cannot be
        # entered by two threads at once.
        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            futures = {pool.submit(contextvars.copy_context().run, ask, chunk): chunk
                       for chunk in slices}
            for future in as_completed(futures):
                chunk = futures[future]
                try:
                    index, pairs = future.result()
                except Exception as exc:
                    logger.warning("QA generation failed chunk=%s error=%s",
                                   chunk.index, exc)
                    run.failed_chunks.append(chunk.index)
                    if progress:
                        progress("qa", f"第 {chunk.index} 片生成失败：{exc}")
                    continue
                run.calls += 1
                results[index] = pairs
                if progress:
                    progress("qa", f"已完成 {len(results)}/{len(slices)} 片")

    seen: set[str] = set()
    for chunk in slices:
        for pair in results.get(chunk.index, []):
            key = normalise_question(pair["question"])
            if key in seen:
                continue
            seen.add(key)
            run.pairs.append({
                "id": f"{doc_id}-{chunk.index}-{len(run.pairs)}",
                "doc_id": doc_id,
                "filename": name,
                "chunk_index": chunk.index,
                "page": chunk.page,
                "section": chunk.section,
                "question": pair["question"],
                "answer": pair["answer"],
                "model": model or _model_name(model, snapshot),
                "created_at": datetime.now(timezone.utc).isoformat(),
            })
    run.failed_chunks.sort()
    _write(doc_id, run, model or _model_name(model, snapshot), target)
    logger.info("QA generated doc_id=%s pairs=%d calls=%d failed=%d",
                doc_id, len(run.pairs), run.calls, len(run.failed_chunks))
    return run


def parse_pairs(payload: str, *, limit: int | None = None) -> list[dict]:
    """Read the model's JSON into validated, non-refusing pairs."""
    data = _load(payload)
    if data is None:
        return []
    items = data.get("pairs") if isinstance(data, dict) else data
    if not isinstance(items, list):
        return []
    pairs: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        question = str(item.get("question") or "").strip()
        answer = str(item.get("answer") or "").strip()
        if not _valid(question, answer):
            continue
        pairs.append({"question": question, "answer": answer})
        if limit is not None and len(pairs) >= limit:
            break
    return pairs


def normalise_question(question: str) -> str:
    """Fold whitespace, punctuation and case so duplicates collapse."""
    return re.sub(r"[\s\W_]+", "", question).lower()


def load_pairs(doc_id: str) -> list[dict]:
    path = staging.document_dir(doc_id) / "qa" / "qa.jsonl"
    if not path.is_file():
        return []
    pairs = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            pairs.append(json.loads(line))
    return pairs


def build_zip(doc_id: str) -> bytes:
    """JSONL for programs, CSV for review, a manifest for provenance.

    When there are no pairs the archive carries `manifest.json` and a `README.txt`
    saying why, instead of a pair of files with nothing in them. A reviewer who
    unzips an empty download needs to learn that the model produced no usable
    answers (or that every call failed), not to wonder whether the download broke.
    """
    pairs = load_pairs(doc_id)
    directory = staging.document_dir(doc_id) / "qa"
    manifest_path = directory / "manifest.json"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        if pairs:
            archive.writestr("qa.jsonl", "".join(
                json.dumps(pair, ensure_ascii=False) + "\n" for pair in pairs))
            archive.writestr("qa.csv", _csv(pairs))
        if manifest_path.is_file():
            archive.writestr("manifest.json", manifest_path.read_bytes())
        if not pairs:
            archive.writestr("README.txt", _empty_note(manifest_path))
    return buffer.getvalue()


def _empty_note(manifest_path) -> str:
    """Why this archive has no pairs, in the words a reader of the zip needs."""
    reason = "这个文档没有生成任何问答对。"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        manifest = {}
    failed = manifest.get("failed_chunks") or []
    if failed:
        reason += (f"\n{len(failed)} 个切片的模型调用失败（切块编号："
                   f"{', '.join(str(i) for i in failed[:20])}"
                   f"{' …' if len(failed) > 20 else ''}）。"
                   "\n通常是模型网关超时或不可用；重试该文档的问答对生成即可。")
    elif manifest.get("calls"):
        reason += ("\n模型调用成功了，但每个回答都没通过校验（过短，或是一句"
                   "「无法回答 / 资料不足」之类的拒答）。\n换一个能覆盖正文的切分"
                   "方式，或换一个更强的问答模型。")
    else:
        reason += ("\n没有发起任何模型调用：文档可能没有切出可用切片。"
                   "\n检查切分结果后再生成一次。")
    return reason + "\n\n详情见 manifest.json。\n"


# ------------------------------------------------------------------ helpers
def _messages(chunk: Chunk, target: int) -> list[dict]:
    section = f"，{chunk.section}" if chunk.section else ""
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": USER_TEMPLATE.format(
            index=chunk.index, section=section, content=chunk.content,
            pairs=target)},
    ]


def _limit_for(chunk: Chunk, target: int) -> int:
    """Short slices get a lower cap instead of padded questions."""
    if len(chunk.content) < SHORT_SLICE_CHARS:
        return 1
    return target


def _valid(question: str, answer: str) -> bool:
    if not (MIN_QUESTION_CHARS <= len(question) <= MAX_QUESTION_CHARS):
        return False
    if len(answer) < MIN_ANSWER_CHARS:
        return False
    if answer.lower().startswith(REFUSAL_PREFIXES):
        return False
    return True


def _load(payload: str):
    for loader in (_json_loads, _json_repair, _first_object):
        try:
            data = loader(payload)
        except Exception:
            continue
        if data is not None:
            return data
    return None


def _json_loads(payload: str):
    return json.loads(payload.strip())


def _json_repair(payload: str):
    try:
        import json_repair
    except ImportError:
        return None
    repaired = json_repair.loads(payload)
    return repaired if repaired not in ({}, "") else None


def _first_object(payload: str):
    match = re.search(r"[\[{].*[\]}]", payload, re.S)
    if not match:
        return None
    return json.loads(match.group(0))


def _write(doc_id: str, run: QARun, model: str, target: int) -> None:
    """Write `qa/qa.jsonl` and its manifest.

    A run that produced **no pairs** writes no `qa.jsonl` at all, and removes one
    a previous run left behind. An empty file is worse than a missing one:
    `build_zip` happily packages a 0-byte `qa.jsonl`, so a document whose every
    model answer was a refusal (or whose every call failed) downloads as a zip
    that "has files but no content" — which is exactly how it was reported.
    `load_pairs` already treats a missing file as "no pairs", so callers are
    unaffected.
    """
    directory = staging.ensure_document_dir(doc_id) / "qa"
    directory.mkdir(parents=True, exist_ok=True)
    pairs_path = directory / "qa.jsonl"
    if run.pairs:
        pairs_path.write_text(
            "".join(json.dumps(pair, ensure_ascii=False) + "\n" for pair in run.pairs),
            encoding="utf-8")
    elif pairs_path.exists():
        # A stale set from an earlier run must not survive a run that produced
        # nothing, or the download would show pairs the model no longer stands by.
        pairs_path.unlink()
    (directory / "manifest.json").write_text(json.dumps({
        "doc_id": doc_id, "model": model, "pairs_per_chunk": target,
        "pairs": len(run.pairs), "calls": run.calls,
        "failed_chunks": run.failed_chunks,
        # Why there are no pairs, in one line: the manifest is what a download
        # carries back, so "0 pairs" must not be the only thing it says.
        "status": ("ok" if run.pairs else
                   "failed" if run.failed_chunks and len(run.failed_chunks)
                   else "empty"),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }, ensure_ascii=False, indent=2), encoding="utf-8")


def _csv(pairs: list[dict]) -> str:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=[
        "chunk_index", "page", "section", "question", "answer", "model"],
        extrasaction="ignore")
    writer.writeheader()
    for pair in pairs:
        writer.writerow(pair)
    return buffer.getvalue()


def _model_name(model: str | None, snapshot: RunSettings) -> str:
    # The split service's own model is the last fallback: the request, then the
    # snapshot's QA model, then the model picked on this service's settings page.
    from rag_split.settings import split_chat_model
    return model or snapshot.qa.model or split_chat_model()
