"""Filesystem anchors so nothing depends on the current working directory.

The project root is the directory that contains this package, so running from
the repository root, from a copy elsewhere, or through an installed console
script all resolve `webui/`, `data/` and `logs/` identically.
"""
from __future__ import annotations

from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
# The React frontend is an npm workspace: `webui/` holds no sources of its own,
# the control-plane UI lives in the `base` app and builds to `webui/base/dist`.
# The app serves that build when it exists and answers 503 at `/` with the
# build command when it does not — there is no second, prebuilt UI to fall back
# to. The split and ingest apps build beside it; each service serves its own
# `dist` from Task 14 on.
WEBUI_DIR = PROJECT_ROOT / "webui"
WEBUI_BASE_DIST = WEBUI_DIR / "base" / "dist"
WEBUI_SPLIT_DIST = WEBUI_DIR / "split" / "dist"
WEBUI_INGEST_DIST = WEBUI_DIR / "ingest" / "dist"
# Kept for callers written before the split: the control plane's UI is `base`.
WEBUI_DIST = WEBUI_BASE_DIST
DATA_DIR = PROJECT_ROOT / "data"
LOGS_DIR = PROJECT_ROOT / "logs"
ENV_FILE = PROJECT_ROOT / ".env"
# The tiktoken BPE files LightRAG's tokenizer needs, checked in so a copy of
# this folder works offline. Filenames are tiktoken's cache keys (sha1 of the
# download URL), not the upstream names -- see `vendor/README.md`.
TIKTOKEN_CACHE_DIR = PROJECT_ROOT / "rag_core" / "vendor" / "tiktoken"


def ensure_dirs() -> None:
    """Create runtime directories that must exist before the app starts."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
