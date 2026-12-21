"""The strategy registry.

Registration is the extension point: a new destination is a class implementing
`IndexStrategy`, a `register()` call, and nothing else. The dispatcher asks for a
strategy by name and never grows a branch per destination.

Strategies are looked up by name rather than imported at the call site so a
caller can be handed one (tests register a probe strategy to assert what the
dispatcher passed it) without the dispatcher knowing the class.
"""
from __future__ import annotations

import logging
import threading

from rag_workbench.strategies.base import (IndexRequest, IndexResult,
                                          IndexStrategy)

logger = logging.getLogger(__name__)

_strategies: dict[str, IndexStrategy] = {}
_lock = threading.Lock()


def register(strategy: IndexStrategy) -> None:
    """Add a strategy under its `name`; a re-registration replaces the old one.

    Replacement is deliberate: tests register a probe under their own name, and
    a reload of the module must not leave two entry points for one name.
    """
    with _lock:
        existing = _strategies.get(strategy.name)
        if existing is not None and type(existing) is not type(strategy):
            logger.warning("strategy %r replaced by %s",
                           strategy.name, type(strategy).__name__)
        _strategies[strategy.name] = strategy


def get(name: str) -> IndexStrategy:
    """The strategy registered under `name`; raises when there is none."""
    with _lock:
        strategy = _strategies.get(name)
    if strategy is None:
        raise KeyError(f"no such strategy: {name!r}; registered: "
                       f"{sorted(_strategies)}")
    return strategy


def names() -> list[str]:
    with _lock:
        return sorted(_strategies)


def unregister(name: str) -> None:
    """Drop a registration (tests only; the app registers at startup)."""
    with _lock:
        _strategies.pop(name, None)


def register_builtin() -> None:
    """Register the strategies this build ships.

    Called from the app's startup, not at import: a package that registered on
    import would make the registry's contents depend on which module happened to
    be imported first, and a test could observe a half-populated registry.
    Idempotent.
    """
    from rag_workbench.strategies.char_chunk import CharChunkStrategy
    from rag_workbench.strategies.lightrag_graph import LightRAGGraphStrategy

    for strategy in (CharChunkStrategy(), LightRAGGraphStrategy()):
        register(strategy)


__all__ = ["IndexRequest", "IndexResult", "IndexStrategy", "get", "names",
           "register", "register_builtin", "unregister"]
