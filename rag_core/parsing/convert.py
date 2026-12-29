"""Route a file to the parser that can read it.

Every format the workbench accepts is parsed by one of three local parsers in
`document_parser`, or by the MinerU service. This module is the one place that
decides which, so the split service and the control plane's legacy conversion
path cannot parse the same file differently.

It lives in `rag_core.parsing` because it is a parsing decision with no storage
dependency: the split plane needs it and must not import the control plane, and
the control plane needs it until the legacy conversion path is retired.
"""
from __future__ import annotations

import logging
import os

from rag_core.shared.settings import RunSettings, resolve

logger = logging.getLogger(__name__)

# Plain text handled locally; no network service and no MarkItDown dependency.
TEXT_EXTENSIONS = {".txt", ".md", ".markdown", ".csv", ".json", ".log"}


def parse_document(path: str, filename: str, raw: bytes | None = None,
                   progress=None, force_mineru: bool = False,
                   mineru_options: dict | None = None,
                   snapshot: RunSettings | None = None) -> dict:
    """Convert any supported file into the unified document JSON.

    Routing order: plain text -> MinerU (when configured for the extension) ->
    MarkItDown -> plain text fallback. MinerU failures fall back to a local
    converter only when `MINERU_FALLBACK_TO_MARKITDOWN` is enabled; the
    resulting `source.converter` records which path was actually used.
    `progress(task)` is forwarded to the MinerU client for queue reporting.

    `force_mineru=True` makes the split page's explicit checkbox authoritative:
    MinerU is tried for every extension it supports, regardless of the
    extension-routing setting. Extensions it does not support (Markdown, plain
    text) still use the local parser, because sending them upstream can only
    fail. `mineru_options` carries the split page's inline choices (backend,
    parse method) and wins over the settings page for this one document.
    """
    from rag_core.parsing import document_parser, mineru_client
    snapshot = resolve(snapshot)
    ext = os.path.splitext(filename)[1].lower()

    if ext in TEXT_EXTENSIONS and not (force_mineru
                                       and ext in mineru_client.mineru_supported_extensions()):
        return document_parser.parse_text_file(path, filename, raw)

    wants_mineru = (mineru_client.should_use_mineru(filename)
                    or (force_mineru
                        and ext in mineru_client.mineru_supported_extensions()
                        and mineru_client.mineru_available()))
    if wants_mineru:
        try:
            return mineru_client.parse_with_mineru(path, filename, raw,
                                                    progress=progress,
                                                    overrides=mineru_options,
                                                    run=snapshot)
        except mineru_client.MinerUError as exc:
            fallback = ((mineru_options or {}).get("fallback")
                        if (mineru_options or {}).get("fallback") is not None
                        else snapshot.mineru.fallback)
            if not fallback:
                raise
            logger.warning("MinerU unavailable, falling back to MarkItDown filename=%s error=%s",
                           filename, exc)
    try:
        return document_parser.parse_with_markitdown(path, filename, raw)
    except Exception as exc:
        logger.warning("MarkItDown failed filename=%s error=%s", filename, exc)
        if ext in {".txt", ".md", ".markdown", ".csv"}:
            return document_parser.parse_text_file(path, filename, raw)
        raise
