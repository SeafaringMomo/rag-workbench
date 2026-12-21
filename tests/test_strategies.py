"""A registered strategy is schedulable without touching the dispatcher."""
from __future__ import annotations

import pytest

from rag_workbench.shared.settings import RunSettings
from rag_workbench.strategies import (IndexRequest, IndexResult, get, names,
                                      register, unregister)


class ProbeStrategy:
    """The smallest thing that satisfies the protocol."""

    name = "probe"
    engine = "native"

    def index(self, request, progress=None):
        return IndexResult(doc_id=request.doc_id, indexed=False, chunks=0,
                           profile="archive")


@pytest.fixture(autouse=True)
def clean_registry():
    yield
    unregister("probe")


def test_a_registered_strategy_is_reachable_by_name() -> None:
    register(ProbeStrategy())

    assert "probe" in names()
    assert get("probe").name == "probe"


def test_an_unknown_strategy_is_refused_loudly() -> None:
    """A typo must not silently write nowhere."""
    with pytest.raises(KeyError, match="no such strategy"):
        get("does-not-exist")


def test_the_error_names_what_is_registered() -> None:
    register(ProbeStrategy())

    with pytest.raises(KeyError, match="probe"):
        get("typo")


def test_a_registered_strategy_satisfies_the_protocol() -> None:
    from rag_workbench.strategies.base import IndexStrategy

    assert isinstance(ProbeStrategy(), IndexStrategy)


def test_registering_again_replaces_quietly() -> None:
    """Module reload must not leave two entry points for one name."""
    register(ProbeStrategy())
    second = ProbeStrategy()

    register(second)

    assert get("probe") is second
    assert names().count("probe") == 1


def test_a_request_carries_the_snapshot() -> None:
    """A strategy reads its knobs from the request, never from the live store."""
    run = RunSettings.snapshot()
    request = IndexRequest(doc_id="d1", filename="a.md", chunks=["x"],
                           text="x", manifest={}, targets={}, run=run)

    assert request.run is run
