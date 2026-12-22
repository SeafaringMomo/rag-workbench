"""The token chunker works without network access.

The whole suite depends on this: a missing encoding does not fail, it makes
every chunking test block for minutes on a DNS lookup that cannot succeed. So
the cache is checked before any test runs (see `tests/conftest.py`), and this
module pins the adoption rules and a genuinely offline load.
"""
from __future__ import annotations

import hashlib
import os
import subprocess
import sys

import pytest

from rag_workbench import paths
from rag_workbench.split_plane import chunking

ENCODINGS = {
    "o200k_base": (
        "https://openaipublic.blob.core.windows.net/encodings/o200k_base.tiktoken",
        "446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d"),
    "cl100k_base": (
        "https://openaipublic.blob.core.windows.net/encodings/cl100k_base.tiktoken",
        "223921b76ee99bde995b7ff738513eef100fb51d18c93597a113bcffe865b2a7"),
}


def cache_key(url: str) -> str:
    """tiktoken names a cache entry sha1 of the download URL."""
    return hashlib.sha1(url.encode()).hexdigest()


@pytest.fixture()
def clean_env(monkeypatch):
    monkeypatch.delenv("TIKTOKEN_CACHE_DIR", raising=False)
    monkeypatch.delenv("DATA_GYM_CACHE_DIR", raising=False)
    return monkeypatch


# --------------------------------------------------------- the cache itself
def test_the_vendored_encodings_are_present_and_intact() -> None:
    """Right name and right bytes; a truncated file tokenises wrongly."""
    missing = []
    for name, (url, digest) in ENCODINGS.items():
        path = paths.TIKTOKEN_CACHE_DIR / cache_key(url)
        if not path.is_file():
            missing.append(f"{name}: no {path.name}")
            continue
        actual = hashlib.sha256(path.read_bytes()).hexdigest()
        if actual != digest:
            missing.append(f"{name}: sha256 {actual} != {digest}")

    assert missing == [], (
        "vendored tiktoken encodings are missing or corrupt:\n  "
        + "\n  ".join(missing)
        + "\nsee rag_workbench/vendor/tiktoken/README.md for how to restore them")


# --------------------------------------------------------------- adoption
def test_the_vendored_cache_is_adopted(clean_env) -> None:
    adopted = chunking.use_vendored_tokenizer_cache()

    assert adopted == str(paths.TIKTOKEN_CACHE_DIR)
    assert os.environ["TIKTOKEN_CACHE_DIR"] == str(paths.TIKTOKEN_CACHE_DIR)


def test_an_explicit_cache_dir_wins(clean_env) -> None:
    """An operator who configured tiktoken meant it."""
    clean_env.setenv("TIKTOKEN_CACHE_DIR", "/somewhere/else")

    assert chunking.use_vendored_tokenizer_cache() is None
    assert os.environ["TIKTOKEN_CACHE_DIR"] == "/somewhere/else"


def test_data_gym_cache_dir_also_wins(clean_env) -> None:
    clean_env.setenv("DATA_GYM_CACHE_DIR", "/somewhere/else")

    assert chunking.use_vendored_tokenizer_cache() is None
    assert "TIKTOKEN_CACHE_DIR" not in os.environ


# ---------------------------------------------------------------- offline
def test_the_tokenizer_builds_offline() -> None:
    """With the guard in conftest, this proves the files actually load."""
    tokenizer = chunking.lightrag_tokenizer()

    assert tokenizer.encode("hello 世界")


def test_a_fresh_process_can_chunk_with_no_network(clean_env) -> None:
    """A fresh interpreter is the only way to prove nothing leaked in from a
    previous test: the adoption must happen before LightRAG builds the tokenizer,
    with DNS disabled."""
    script = (
        "import socket\n"
        "def refuse(*a, **k):\n"
        "    raise OSError('network disabled for this test')\n"
        "socket.getaddrinfo = refuse\n"
        "import tiktoken\n"
        "from rag_workbench.split_plane import chunking\n"
        "chunking.use_vendored_tokenizer_cache()\n"
        "print(tiktoken.get_encoding('o200k_base').n_vocab)\n"
    )
    result = subprocess.run([sys.executable, "-c", script],
                            capture_output=True, text=True, timeout=120)

    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout.strip().isdigit()


def test_the_guard_fails_fast_instead_of_downloading(tmp_path) -> None:
    """The conftest guard is what turns a 3-minute hang into one clear line."""
    # A cache dir that exists but holds nothing: tiktoken would go to the
    # network, and with getaddrinfo patched out it must fail at once.
    script = (
        "import socket, sys\n"
        "def refuse(*a, **k):\n"
        "    raise OSError('network disabled for this test')\n"
        "socket.getaddrinfo = refuse\n"
        "import tiktoken\n"
        "try:\n"
        "    tiktoken.get_encoding('o200k_base')\n"
        "except Exception as exc:\n"
        "    print('refused:', type(exc).__name__)\n"
        "    raise SystemExit(0)\n"
        "raise SystemExit('the network was reached despite the empty cache')\n"
    )
    result = subprocess.run([sys.executable, "-c", script],
                            capture_output=True, text=True, timeout=60,
                            env={**os.environ, "TIKTOKEN_CACHE_DIR": str(tmp_path)})

    assert result.returncode == 0, result.stderr[-1000:]
