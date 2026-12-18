"""The token chunker works without network access.

LightRAG's tokenizer downloads its BPE file on first use. The encodings are
vendored, and these tests pin both that the directory is adopted and that a
fresh process cannot fall back to the network.
"""
from __future__ import annotations

import os
import subprocess
import sys

import pytest

from rag_workbench import paths
from rag_workbench.services import chunking


@pytest.fixture()
def clean_env(monkeypatch):
    monkeypatch.delenv("TIKTOKEN_CACHE_DIR", raising=False)
    monkeypatch.delenv("DATA_GYM_CACHE_DIR", raising=False)
    return monkeypatch


def test_the_vendored_encodings_are_present_with_tiktoken_cache_keys() -> None:
    """tiktoken looks files up by sha1 of the URL, not by the upstream name."""
    import hashlib

    expected = {
        hashlib.sha1(b"https://openaipublic.blob.core.windows.net/encodings/"
                     b"o200k_base.tiktoken").hexdigest(),
        hashlib.sha1(b"https://openaipublic.blob.core.windows.net/encodings/"
                     b"cl100k_base.tiktoken").hexdigest(),
    }
    present = {name for name in os.listdir(paths.TIKTOKEN_CACHE_DIR)
               if len(name) == 40 and not name.endswith(".md")}

    assert expected <= present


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


def test_the_tokenizer_builds_offline() -> None:
    """The real assertion: encoding loads from the vendored files, no network."""
    tokenizer = chunking.lightrag_tokenizer()

    assert tokenizer.encode("hello 世界")


def test_a_fresh_process_can_chunk_with_no_network(clean_env) -> None:
    """`use_vendored_tokenizer_cache` runs before LightRAG builds the tokenizer.

    A fresh interpreter is the only way to prove the adoption is not a
    side effect of a directory a previous test left in the environment.
    """
    script = (
        "import socket\n"
        "def refuse(*a, **k):\n"
        "    raise OSError('network disabled for this test')\n"
        "socket.getaddrinfo = refuse\n"
        "import tiktoken\n"
        "from rag_workbench.services import chunking\n"
        "chunking.use_vendored_tokenizer_cache()\n"
        "print(tiktoken.get_encoding('o200k_base').n_vocab)\n"
    )
    result = subprocess.run([sys.executable, "-c", script],
                            capture_output=True, text=True, timeout=120)

    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout.strip().isdigit()
