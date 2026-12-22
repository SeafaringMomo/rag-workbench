"""Shared test isolation.

`core/runtime_settings` resolves UI-editable knobs from the developer's own
`data/usage.sqlite3`. A test must not depend on whatever the running instance
happened to save, so every knob defaults to its `.env` value here unless a test
installs its own store.

The tiktoken check below runs before the rest of the suite: a missing encoding
does not fail a test, it makes every chunking test block for minutes on network
timeouts that cannot succeed.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

# The control plane starts the two services on startup, which is right for a
# deployment and wrong for the suite: every `TestClient(app)` would spawn real
# processes. This has to be set before `rag_workbench.config` is imported.
os.environ["AUTO_START_SERVICES"] = "false"

import pytest

from rag_workbench.core import runtime_settings
from rag_workbench.paths import TIKTOKEN_CACHE_DIR

_TIKTOKEN_ENCODINGS = {
    "o200k_base": (
        "https://openaipublic.blob.core.windows.net/encodings/o200k_base.tiktoken",
        "446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d"),
    "cl100k_base": (
        "https://openaipublic.blob.core.windows.net/encodings/cl100k_base.tiktoken",
        "223921b76ee99bde995b7ff738513eef100fb51d18c93597a113bcffe865b2a7"),
}


def _missing_encodings(cache_dir: Path) -> list[str]:
    problems = []
    for name, (url, digest) in _TIKTOKEN_ENCODINGS.items():
        # tiktoken names a cache entry sha1 of the download URL.
        path = cache_dir / hashlib.sha1(url.encode()).hexdigest()
        if not path.is_file():
            problems.append(f"{name}: missing {path}")
        elif hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            problems.append(f"{name}: {path} does not match its sha256")
    return problems


def pytest_configure(config):
    """Refuse to start rather than hang on a network fetch.

    The token chunker needs a tiktoken encoding; without the vendored copy (or
    a populated cache directory) the first chunking test blocks on a DNS lookup.
    Stopping here costs one line and names the fix.

    An empty `TIKTOKEN_CACHE_DIR=""` is tiktoken's "disable caching" switch, so
    every load would fetch. That is not a cache to trust, and the guard treats
    it as unconfigured -- it exists to catch exactly that.
    """
    import os

    configured = [os.environ[name] for name in
                  ("TIKTOKEN_CACHE_DIR", "DATA_GYM_CACHE_DIR")
                  if os.environ.get(name)]
    if configured:
        return
    problems = _missing_encodings(TIKTOKEN_CACHE_DIR)
    if problems:
        raise pytest.UsageError(
            "the vendored tiktoken encodings are missing or corrupt, so the "
            "chunking tests would hang on a download:\n  "
            + "\n  ".join(problems)
            + f"\nrestore them from the URLs in {TIKTOKEN_CACHE_DIR / 'README.md'}"
            "\n(or set TIKTOKEN_CACHE_DIR to a complete cache)")


@pytest.fixture(autouse=True)
def isolated_runtime_settings(monkeypatch):
    """Make the settings store look empty for every test."""
    monkeypatch.setattr(runtime_settings, "_stored", lambda key: "")
    yield


@pytest.fixture(autouse=True)
def isolated_ledger():
    """A test that configures a ledger must not point the next one at it.

    `ledger.configure()` is process-global on purpose -- a service sets it once
    at startup -- so a test that sets it leaves every later test writing to a
    temp file that has since been deleted.
    """
    from rag_workbench.core import ledger
    previous = ledger._configured
    yield
    ledger._configured = previous
