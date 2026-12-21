"""The configuration one task runs with, read once and then frozen.

A knob has two possible sources (`.env` default, `app_settings` override), and
`core.runtime_settings` resolves them per call. A task that resolved per call
would see a value change halfway through if the settings page was saved while it
ran — the first half of a split using 1200-token slices and the second half 900.
`RunSettings.snapshot()` reads every knob once, at the task's start, and the task
carries that object to the end.

`None` at a service boundary means "take a snapshot now", so an existing caller
that has no snapshot behaves exactly as before.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from rag_workbench.core import runtime_settings


@dataclass(frozen=True)
class ChunkingSettings:
    """Applied by the fixed token splitter and by ingest's fallback."""

    token_size: int
    overlap: int


@dataclass(frozen=True)
class AISettings:
    """The semantic splitter's model window and its bounds."""

    model: str
    window_chars: int
    max_chars: int
    min_chars: int
    workers: int
    fallback_fixed: bool


@dataclass(frozen=True)
class QASettings:
    pairs_per_chunk: int
    max_pairs_per_chunk: int
    model: str
    workers: int


@dataclass(frozen=True)
class MineruSettings:
    backend: str
    parse_method: str
    lang: str
    formula_enable: bool
    table_enable: bool
    image_analysis: bool
    timeout: int
    fallback: bool


@dataclass(frozen=True)
class RunSettings:
    """Every UI-editable knob, frozen at one instant.

    Deployment values (MinerU's URL, the storage endpoints and credentials) are
    deliberately absent: they are not editable from the web UI, and every
    process reads them from the same `.env`.
    """

    chunking: ChunkingSettings
    ai_chunking: AISettings
    qa: QASettings
    mineru: MineruSettings

    @classmethod
    def snapshot(cls) -> "RunSettings":
        """Read each knob once. Call at a task's entry point, not per document."""
        return cls(
            chunking=ChunkingSettings(
                token_size=runtime_settings.chunk_token_size(),
                overlap=runtime_settings.chunk_overlap_token_size()),
            ai_chunking=AISettings(
                model=runtime_settings.ai_model(),
                window_chars=runtime_settings.ai_window_chars(),
                max_chars=runtime_settings.ai_max_chars(),
                min_chars=runtime_settings.ai_min_chars(),
                workers=runtime_settings.ai_workers(),
                fallback_fixed=runtime_settings.ai_fallback_fixed()),
            qa=QASettings(
                pairs_per_chunk=runtime_settings.qa_pairs_per_chunk(),
                max_pairs_per_chunk=runtime_settings.qa_max_pairs_per_chunk(),
                model=runtime_settings.qa_model(),
                workers=runtime_settings.qa_workers()),
            mineru=MineruSettings(
                backend=runtime_settings.mineru_backend(),
                parse_method=runtime_settings.mineru_parse_method(),
                lang=runtime_settings.mineru_lang(),
                formula_enable=runtime_settings.mineru_formula_enable(),
                table_enable=runtime_settings.mineru_table_enable(),
                image_analysis=runtime_settings.mineru_image_analysis(),
                timeout=runtime_settings.mineru_timeout(),
                fallback=runtime_settings.mineru_fallback()),
        )


def resolve(run: RunSettings | None) -> RunSettings:
    """A snapshot if one was supplied, else one taken right now."""
    return run if run is not None else RunSettings.snapshot()
