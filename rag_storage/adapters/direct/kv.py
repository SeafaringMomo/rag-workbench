"""A local key-value store, one JSON file per namespace.

LightRAG keeps its document and chunk KV as JSON files and rag-store exposes no
KV surface, so this port has one implementation. Writing it here rather than
letting the strategy reach into `data/lightrag/` keeps the strategy free of
filesystem layout, and gives a future backend somewhere to plug in.

A namespace maps to one file. Writes are atomic (`tmp` then rename) because a
reader in another thread must never see a half-written file.
"""
from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from typing import Iterator

logger = logging.getLogger(__name__)


class JsonKVAdapter:
    """`KVPort` over `<root>/<namespace>.json`."""

    def __init__(self, root: str | Path):
        self._root = Path(root)
        self._lock = threading.Lock()

    # ------------------------------------------------------------- helpers
    def _path(self, namespace: str) -> Path:
        name = "".join(ch for ch in namespace if ch.isalnum() or ch in "._-")
        if not name:
            raise ValueError(f"namespace {namespace!r} is not usable as a file name")
        return self._root / f"{name}.json"

    def _read(self, namespace: str) -> dict:
        path = self._path(namespace)
        if not path.is_file():
            return {}
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.warning("kv namespace %s is unreadable; treating as empty",
                           namespace)
            return {}

    def _write(self, namespace: str, data: dict) -> None:
        path = self._path(namespace)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(json.dumps(data, ensure_ascii=False),
                             encoding="utf-8")
        os.replace(temporary, path)

    # ---------------------------------------------------------------- port
    def get(self, namespace: str, key: str) -> dict | None:
        with self._lock:
            return self._read(namespace).get(key)

    def put(self, namespace: str, key: str, value: dict) -> None:
        with self._lock:
            data = self._read(namespace)
            data[key] = value
            self._write(namespace, data)

    def delete(self, namespace: str, key: str) -> None:
        with self._lock:
            data = self._read(namespace)
            if data.pop(key, None) is None:
                return
            self._write(namespace, data)

    def iter(self, namespace: str) -> Iterator[tuple[str, dict]]:
        with self._lock:
            snapshot = list(self._read(namespace).items())
        yield from snapshot
