"""LLM-assisted splitting: the model names boundaries, the text is cut as-is.

A fixed window cuts wherever the token count runs out, which can split a
sentence or an argument in half. This module asks a model where the *topic*
changes and then cuts the original text at those positions.

Two rules make that safe:

* **The model never produces body text.** It returns short anchors — the first
  12–20 characters of the paragraph that starts a new section. The slice body
  is always a substring of the original, so a hallucination cannot enter the
  index or a question/answer pair.
* **The model cannot set a position.** It only quotes; the server locates the
  quote with ``str.find`` and converts it to an absolute offset. An anchor that
  does not occur in the original is dropped and counted, never trusted.

The result is a list of :class:`~rag_split.chunking.Chunk` with
character offsets, so it can be fed to the same storage, download and QA steps
as a fixed split. When anything fails the caller can fall back to the fixed
chunker; the manifest records that this happened.
"""
from __future__ import annotations

import contextvars
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field

from rag_core.shared.settings import RunSettings, resolve
from rag_core.parsing.document_parser import chunk_provenance, document_text
from rag_core.chunkers.units import MAX_ANCHOR_CHARS, MIN_ANCHOR_CHARS
from rag_split.chunking import Chunk

logger = logging.getLogger(__name__)
# Two boundaries closer than this are the same place: the model often quotes
# the same paragraph twice when it appears in two overlapping windows.
MIN_BOUNDARY_GAP = 20
# Slices shorter than this are folded into a neighbour unless that would
# exceed the maximum; the floor keeps tiny headings from becoming a slice.
HARD_MIN_SLICE_CHARS = 40

SYSTEM_PROMPT = """你是文档结构分析器。任务是找出文本中语义上适合断开的位置。

规则：
1. 只在话题切换、章节过渡、论证段落之间给出断开点；
2. 每个断开点用「新段落开头的连续 12–20 个字符」作为 anchor，必须与原文逐字一致；
3. 不要在句子中间、列表中间、表格中间断开；
4. 没有合适的断点时返回空数组；
5. 只输出 JSON，不要 Markdown 代码块，不要任何解释。"""

USER_TEMPLATE = """文档：《{filename}》
窗口 {index}/{total}（这是全文的一部分，仅用于判断断点；不要改写它）：

\"\"\"
{window}
\"\"\"

输出格式：
{{"boundaries":[{{"anchor":"...","title":"新段落的标题或主题","confidence":"high"}}]}}
没有任何合适的断点时输出：{{"boundaries":[]}}"""


@dataclass
class SemanticResult:
    """Slices plus what the manifest needs to describe how they were made."""

    chunks: list[Chunk]
    model: str = ""
    windows: int = 0
    llm_calls: int = 0
    boundaries: int = 0
    dropped_anchors: int = 0
    failed_windows: int = 0
    fallback: str = ""

    def manifest_fields(self) -> dict:
        return {
            "chunker": "llm_semantic",
            "semantic_model": self.model,
            "semantic_windows": self.windows,
            "llm_calls": self.llm_calls,
            "boundaries": self.boundaries,
            "dropped_anchors": self.dropped_anchors,
            "failed_windows": self.failed_windows,
            "fallback": self.fallback or None,
        }


class SemanticChunkError(RuntimeError):
    """The model failed in a way that is not worth silently working around."""


def chunk_semantic(document: dict, *, text: str | None = None,
                   options: dict | None = None, progress=None,
                   fallback_engine: str = "lightrag",
                   run: RunSettings | None = None) -> list[Chunk]:
    """Semantic split of `document`, falling back to the fixed chunker.

    `options` keys: ``model``, ``window_chars``, ``max_chars``, ``min_chars``,
    ``workers``, ``fallback_fixed``. Missing keys take the ``AI_CHUNK_*``
    settings.
    """
    result = split_semantic(document, text=text, options=options,
                            progress=progress, fallback_engine=fallback_engine,
                            run=run)
    return result.chunks


def split_semantic(document: dict, *, text: str | None = None,
                   options: dict | None = None, progress=None,
                   fallback_engine: str = "lightrag",
                   run: RunSettings | None = None) -> SemanticResult:
    """As :func:`chunk_semantic`, but returns the counters too."""
    run = resolve(run)
    opts = _options(options, run)
    body = text if text is not None else document_text(document)
    if not body.strip():
        return SemanticResult(chunks=[], model=opts["model"])

    windows = make_windows(body, opts["window_chars"])
    result = SemanticResult(chunks=[], model=opts["model"], windows=len(windows))

    boundaries: list[int] = []
    try:
        boundaries, metrics = _collect_boundaries(body, windows, document, opts)
        result.llm_calls = metrics["calls"]
        result.dropped_anchors = metrics["dropped"]
        result.failed_windows = metrics["failed"]
    except SemanticChunkError as exc:
        logger.warning("Semantic chunking failed: %s", exc)
        if not opts["fallback_fixed"]:
            raise
        return SemanticResult(chunks=_fixed(document, fallback_engine, run),
                              model=opts["model"], windows=len(windows),
                              llm_calls=result.llm_calls, fallback="fixed")

    offsets = _merge_offsets(boundaries, len(body))
    result.boundaries = len(offsets)
    slices = _cut(body, offsets, opts["max_chars"])
    slices = _merge_short(slices, opts["min_chars"], opts["max_chars"])

    if not slices:
        if opts["fallback_fixed"]:
            logger.warning("Semantic chunking produced no slices; falling back")
            result.fallback = "fixed"
            return SemanticResult(chunks=_fixed(document, fallback_engine, run),
                                  model=opts["model"], windows=len(windows),
                                  llm_calls=result.llm_calls,
                                  dropped_anchors=result.dropped_anchors,
                                  failed_windows=result.failed_windows,
                                  fallback="fixed")
        return result

    provenance = _provenance(document, body, [item["content"] for item in slices])
    result.chunks = [
        Chunk(index=index, content=item["content"], tokens=None,
              page=(provenance[index] or {}).get("page"),
              section=(provenance[index] or {}).get("section"),
              start=item["start"], end=item["end"])
        for index, item in enumerate(slices)
    ]
    if progress:
        progress("split", f"语义切分完成：{len(result.chunks)} 片，"
                          f"{result.boundaries} 个边界，丢弃 {result.dropped_anchors} 个锚点")
    return result


def estimate_calls(text: str, window_chars: int | None = None,
                   run: RunSettings | None = None) -> int:
    """How many model calls a document of this size would cost."""
    size = int(window_chars or resolve(run).ai_chunking.window_chars)
    return len(make_windows(text, size))


# ------------------------------------------------------------------ windows
def make_windows(text: str, window_chars: int) -> list[dict]:
    """Split `text` into paragraph-aligned windows for the model.

    Windows are context, not slices: they are cut on paragraph boundaries so a
    quoted anchor is never itself split by the window edge. Each window
    overlaps the previous one by a paragraph, because a boundary between two
    windows can only be found by a window that contains both sides.
    """
    size = max(200, int(window_chars))
    paragraphs = _paragraphs(text)
    windows: list[dict] = []
    current: list[tuple[int, int]] = []
    length = 0
    for start, end in paragraphs:
        piece = end - start
        if current and length + piece > size:
            windows.append({"start": current[0][0], "end": current[-1][1],
                            "text": text[current[0][0]:current[-1][1]]})
            # Keep the last paragraph as context for the next window.
            current = current[-1:]
            length = current[0][1] - current[0][0]
        current.append((start, end))
        length += piece
    if current:
        windows.append({"start": current[0][0], "end": current[-1][1],
                        "text": text[current[0][0]:current[-1][1]]})
    if not windows:
        windows = [{"start": 0, "end": len(text), "text": text}]
    for index, window in enumerate(windows):
        window["index"] = index
        window["total"] = len(windows)
    return windows


def _paragraphs(text: str) -> list[tuple[int, int]]:
    """Non-empty paragraph spans, keeping the original offsets."""
    spans: list[tuple[int, int]] = []
    position = 0
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if stripped:
            start = position + (len(line) - len(line.lstrip()))
            spans.append((start, position + len(line.rstrip())))
        position += len(line)
    if not spans and text.strip():
        spans = [(0, len(text))]
    return spans


# ---------------------------------------------------------------- boundaries
def _collect_boundaries(body: str, windows: list[dict], document: dict,
                        opts: dict) -> tuple[list[int], dict]:
    """Ask the model about each window; return absolute offsets and counters."""
    from rag_core.model_registry import registry

    filename = (document.get("source") or {}).get("filename") \
        or document.get("filename") or "document"
    metrics = {"calls": 0, "dropped": 0, "failed": 0, "last_error": ""}
    offsets: list[int] = []
    dropped: list[int] = []

    def ask(window: dict) -> list[int]:
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": USER_TEMPLATE.format(
                filename=filename, index=window["index"] + 1,
                total=window["total"], window=window["text"])},
        ]
        response = registry.chat(opts["model"] or None, messages, task="chunking",
                                 response_format={"type": "json_object"})
        metrics["calls"] += 1
        content = response.choices[0].message.content or ""
        found, missed = _locate(content, body, window)
        dropped.append(missed)
        return found

    workers = max(1, int(opts["workers"]))
    if workers == 1 or len(windows) == 1:
        for window in windows:
            try:
                offsets.extend(ask(window))
            except Exception as exc:
                metrics["failed"] += 1
                metrics["last_error"] = str(exc)[:200]
                logger.warning("Semantic window failed index=%s error=%s",
                               window["index"], exc)
    else:
        # See `qa.py`: `submit()` drops the caller's context, so each window
        # takes its own snapshot or the domain is lost.
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(contextvars.copy_context().run, ask, window): window
                       for window in windows}
            for future in as_completed(futures):
                window = futures[future]
                try:
                    offsets.extend(future.result())
                except Exception as exc:
                    metrics["failed"] += 1
                    metrics["last_error"] = str(exc)[:200]
                    logger.warning("Semantic window failed index=%s error=%s",
                                   window["index"], exc)

    if metrics["failed"] and metrics["failed"] == len(windows):
        # Every call failed: the useful behaviour is the fixed fallback, not a
        # one-slice document. The message names the likely cause and the knob
        # that would have absorbed it -- "every semantic window failed" alone
        # leaves an operator with no next step when the real problem is a model
        # gateway timeout (each window is one chat call, so a gateway that is
        # down fails all of them at once).
        last = metrics.get("last_error") or "unknown error"
        raise SemanticChunkError(
            f"every semantic window failed ({metrics['failed']} of {len(windows)}; "
            f"last error: {last}). The AI splitter asks the model once per "
            "window; check the model gateway, or enable "
            "「失败时回退为迅速切分」/ AI_CHUNK_FALLBACK_FIXED so a failed window "
            "falls back to fixed splitting instead of failing the job.")

    metrics["dropped"] = sum(dropped)
    return offsets, metrics


def _locate(payload: str, body: str, window: dict) -> tuple[list[int], int]:
    """Convert the model's anchors into absolute character offsets.

    Returns the offsets and the number of anchors that could not be located.
    A miss is dropped rather than trusted: the anchor is the model's claim, and
    a claim that is not in the original is a hallucination by definition. The
    search floor is the window start, so an anchor never resolves to an earlier
    occurrence of the same text.
    """
    data = parse_boundaries(payload)
    offsets: list[int] = []
    missed = 0
    for item in data:
        anchor = (item.get("anchor") or "").strip()
        if not (MIN_ANCHOR_CHARS <= len(anchor) <= MAX_ANCHOR_CHARS):
            missed += 1
            continue
        found = body.find(anchor, window["start"], window["end"] + len(anchor))
        if found < 0:
            # The anchor may straddle the window edge; search the whole body
            # from the window start as a second chance.
            found = body.find(anchor, window["start"])
        if found < 0:
            missed += 1
            continue
        offsets.append(found)
    return offsets, missed


def parse_boundaries(payload: str) -> list[dict]:
    """Read the model's JSON, tolerating the usual malformed variants."""
    for loader in (_json_loads, _json_repair, _first_object):
        try:
            data = loader(payload)
        except Exception:
            continue
        if data is None:
            continue
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
        if isinstance(data, dict):
            items = data.get("boundaries") or data.get("splits") or []
            if isinstance(items, list):
                return [item for item in items if isinstance(item, dict)]
    return []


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
    match = re.search(r"\{.*\}", payload, re.S)
    if not match:
        return None
    return json.loads(match.group(0))


# -------------------------------------------------------------------- cuts
def _merge_offsets(offsets: list[int], length: int) -> list[int]:
    """Sort, dedupe and drop positions that would not leave a real slice."""
    result: list[int] = []
    for offset in sorted(set(offsets)):
        if offset <= 0 or offset >= length:
            continue
        if result and offset - result[-1] < MIN_BOUNDARY_GAP:
            continue
        if length - offset < HARD_MIN_SLICE_CHARS:
            continue
        result.append(offset)
    return result


def _cut(body: str, offsets: list[int], max_chars: int) -> list[dict]:
    """Cut the original at the offsets, hard-splitting anything over the cap."""
    edges = [0, *offsets, len(body)]
    slices: list[dict] = []
    for start, end in zip(edges, edges[1:]):
        content = body[start:end].strip()
        if not content:
            continue
        # Re-anchor the strip so offsets stay exact.
        delta = body[start:end].find(content)
        start += delta
        end = start + len(content)
        if len(content) <= max_chars:
            slices.append({"start": start, "end": end, "content": content})
            continue
        for piece_start, piece_end in _hard_split(body, start, end, max_chars):
            piece = body[piece_start:piece_end].strip()
            if piece:
                delta = body[piece_start:piece_end].find(piece)
                slices.append({"start": piece_start + delta,
                               "end": piece_start + delta + len(piece),
                               "content": piece})
    return slices


def _hard_split(body: str, start: int, end: int, max_chars: int) -> list[tuple[int, int]]:
    """Split an oversized span on paragraph, then sentence, then character."""
    span = body[start:end]
    if len(span) <= max_chars:
        return [(start, end)]
    pieces: list[tuple[int, int]] = []
    cursor = start
    while cursor < end:
        limit = min(cursor + max_chars, end)
        if limit == end:
            pieces.append((cursor, end))
            break
        cut = _best_cut(body, cursor, limit)
        pieces.append((cursor, cut))
        cursor = cut
    return pieces


def _best_cut(body: str, start: int, limit: int) -> int:
    """The last natural break before `limit`, or `limit` itself."""
    floor = start + max(1, (limit - start) // 2)
    for needle in ("\n\n", "\n", "。", ". ", "！", "？", ";", "；", "，", ",", " "):
        position = body.rfind(needle, floor, limit)
        if position > floor:
            return position + len(needle)
    return limit


def _merge_short(slices: list[dict], min_chars: int, max_chars: int) -> list[dict]:
    """Fold slices under the floor into a neighbour when the result fits."""
    if not slices:
        return slices
    merged: list[dict] = []
    for item in slices:
        if not merged:
            merged.append(dict(item))
            continue
        previous = merged[-1]
        too_short = len(previous["content"]) < min_chars
        if too_short and len(previous["content"]) + 1 + len(item["content"]) <= max_chars:
            previous["content"] = previous["content"] + "\n\n" + item["content"]
            previous["end"] = item["end"]
            continue
        merged.append(dict(item))
    # A trailing runt still gets folded backwards.
    if len(merged) > 1 and len(merged[-1]["content"]) < min_chars:
        tail = merged.pop()
        if len(merged[-1]["content"]) + 1 + len(tail["content"]) <= max_chars:
            merged[-1]["content"] = merged[-1]["content"] + "\n\n" + tail["content"]
            merged[-1]["end"] = tail["end"]
        else:
            merged.append(tail)
    return merged


def _provenance(document: dict, body: str, contents: list[str]) -> list[dict | None]:
    """Page/section for each slice, from the parsed structure."""
    try:
        return chunk_provenance(document, contents)
    except Exception:  # pragma: no cover - provenance is best effort
        logger.debug("Semantic provenance unavailable", exc_info=True)
        return [None] * len(contents)


def _fixed(document: dict, engine: str, run: RunSettings) -> list[Chunk]:
    from rag_split import chunking
    return chunking.chunk_document(engine, document,
                                   run.chunking.token_size,
                                   run.chunking.overlap)


def _options(options: dict | None, run: RunSettings) -> dict:
    provided = options or {}
    # The split service's own model is the last fallback: the request, then the
    # snapshot's AI model, then the model picked on this service's settings page.
    from rag_split.settings import split_chat_model
    return {
        "model": provided.get("model") or run.ai_chunking.model
                 or split_chat_model(),
        "window_chars": int(provided.get("window_chars")
                            or run.ai_chunking.window_chars),
        "max_chars": int(provided.get("max_chars") or run.ai_chunking.max_chars),
        "min_chars": int(provided.get("min_chars") or run.ai_chunking.min_chars),
        "workers": int(provided.get("workers") or run.ai_chunking.workers),
        # `fallback_fixed` may legitimately be False, so it cannot be folded by
        # `or` — only an explicit value in `provided` wins.
        "fallback_fixed": provided["fallback_fixed"]
                          if "fallback_fixed" in provided
                          else run.ai_chunking.fallback_fixed,
    }
