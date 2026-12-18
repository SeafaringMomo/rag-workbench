"""Filesystem anchors so nothing depends on the current working directory.

The project root is the directory that contains the `rag_workbench` package, so
running from the repository root, from a copy elsewhere, or through an
installed console script all resolve `webui/`, `data/` and `logs/` identically.
"""
from __future__ import annotations

from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
# The React frontend: sources in `webui/src`, build output in `webui/dist`.
# The app serves the build when it exists and answers 503 at `/` with the
# build command when it does not — there is no second, prebuilt UI to fall back
# to.
WEBUI_DIR = PROJECT_ROOT / "webui"
WEBUI_DIST = WEBUI_DIR / "dist"
DATA_DIR = PROJECT_ROOT / "data"
LOGS_DIR = PROJECT_ROOT / "logs"
ENV_FILE = PROJECT_ROOT / ".env"
# The tiktoken BPE files LightRAG's tokenizer needs, checked in so a copy of
# this folder works offline. Filenames are tiktoken's cache keys (sha1 of the
# download URL), not the upstream names -- see `vendor/README.md`.
TIKTOKEN_CACHE_DIR = PROJECT_ROOT / "rag_workbench" / "vendor" / "tiktoken"


def ensure_dirs() -> None:
    """Create runtime directories that must exist before the app starts."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
