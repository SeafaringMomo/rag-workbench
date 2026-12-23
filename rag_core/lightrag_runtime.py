"""Import LightRAG straight from its checkout — no install, no server.

LightRAG is a sibling checkout under the project root (``LightRAG/``). It is
not a dependency of this package: packaging it would mean maintaining a fork of
a third-party tree, and the upstream ``lightrag-server`` entry point pulls in a
server stack (auth, upload limits, web UI) the workbench never uses.

The resolution order is deliberate:

1. an already-importable ``lightrag`` (someone installed it, or a test put it on
   the path) wins, so the behaviour is unchanged for that setup;
2. otherwise the checkout is appended to ``sys.path`` and imported from there;
3. otherwise raise, naming the expected location — a missing checkout is an
   operator problem and must not look like a missing document.

Import is idempotent and cheap after the first call. Every module that needs
LightRAG goes through :func:`ensure_importable` before its first import so a
single process can never end up with two different ``lightrag`` packages.
"""
from __future__ import annotations

import importlib
import logging
import sys
import threading
from pathlib import Path

from rag_core.paths import PROJECT_ROOT

logger = logging.getLogger(__name__)

CHECKOUT = PROJECT_ROOT / "LightRAG"

_lock = threading.Lock()
_resolved_path: str | None = None


class LightRAGRuntimeError(RuntimeError):
    """The LightRAG package cannot be imported."""


def checkout_path() -> Path:
    return CHECKOUT


def ensure_importable() -> str:
    """Make ``import lightrag`` work; return the package's file path.

    Raises :class:`LightRAGRuntimeError` when neither an installed package nor
    the checkout is available.
    """
    global _resolved_path
    with _lock:
        if _resolved_path is not None:
            return _resolved_path

        module = _installed_module()
        if module is None:
            module = _checkout_module()
        _resolved_path = str(getattr(module, "__file__", "") or "")
        return _resolved_path


def is_available() -> bool:
    """Whether LightRAG can be imported, without raising."""
    try:
        ensure_importable()
        return True
    except LightRAGRuntimeError:
        return False


def _installed_module():
    """An already-importable ``lightrag``, or None."""
    existing = sys.modules.get("lightrag")
    if existing is not None:
        return existing
    try:
        return importlib.import_module("lightrag")
    except ImportError:
        return None


def _checkout_module():
    package = CHECKOUT / "lightrag" / "__init__.py"
    if not package.is_file():
        raise LightRAGRuntimeError(
            f"LightRAG is not importable and no checkout was found at {CHECKOUT}. "
            "Clone the LightRAG repository there (see README) or install the "
            "`lightrag-hku` package.")
    path = str(CHECKOUT)
    if path not in sys.path:
        # Insert rather than append: the checkout is the project's declared
        # source, so it should win over an unrelated site-packages copy that
        # failed to import for a different reason.
        sys.path.insert(0, path)
    try:
        module = importlib.import_module("lightrag")
    except ImportError as exc:
        sys.path.remove(path)
        raise LightRAGRuntimeError(
            f"LightRAG checkout at {CHECKOUT} could not be imported: {exc}") from exc
    logger.info("LightRAG imported from checkout: %s", module.__file__)
    return module


def reset_for_tests() -> None:
    """Forget the cached resolution (tests only)."""
    global _resolved_path
    with _lock:
        _resolved_path = None
