"""One switch decides which adapter backs each port."""
from __future__ import annotations

import pytest

from rag_workbench import runtime


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.delenv("STORAGE_BACKEND", raising=False)
    monkeypatch.delenv("PORT_BACKENDS", raising=False)
    runtime.reset()
    yield
    runtime.reset()


def test_the_default_backend_is_store(monkeypatch) -> None:
    monkeypatch.setenv("STORAGE_BACKEND", "store")

    assert runtime.backend_for("vectors") == "store"


def test_port_backends_override_the_global_switch(monkeypatch) -> None:
    monkeypatch.setenv("STORAGE_BACKEND", "store")
    monkeypatch.setenv("PORT_BACKENDS", "graphs:direct,vectors:direct")

    assert runtime.backend_for("graphs") == "direct"
    assert runtime.backend_for("vectors") == "direct"
    assert runtime.backend_for("objects") == "store"


def test_kv_is_always_local(monkeypatch) -> None:
    monkeypatch.setenv("STORAGE_BACKEND", "store")
    monkeypatch.setenv("PORT_BACKENDS", "kv:store")

    assert runtime.backend_for("kv") == "local"


def test_an_unknown_backend_value_falls_back_to_store(monkeypatch) -> None:
    monkeypatch.setenv("STORAGE_BACKEND", "nonsense")

    assert runtime.backend_for("objects") == "store"


def test_an_unknown_port_override_is_ignored(monkeypatch) -> None:
    monkeypatch.setenv("STORAGE_BACKEND", "store")
    monkeypatch.setenv("PORT_BACKENDS", "nonsense:direct")

    assert runtime.backend_for("objects") == "store"


def test_the_runtime_returns_the_same_adapter_instance(monkeypatch) -> None:
    monkeypatch.setenv("STORAGE_BACKEND", "direct")

    assert runtime.runtime() is runtime.runtime()


def test_changing_the_selection_rebuilds_the_runtime(monkeypatch) -> None:
    monkeypatch.setenv("STORAGE_BACKEND", "direct")
    first = runtime.runtime()

    monkeypatch.setenv("PORT_BACKENDS", "vectors:store")
    second = runtime.runtime()

    assert first is not second


def test_direct_runtime_exposes_all_four_ports(monkeypatch) -> None:
    monkeypatch.setenv("STORAGE_BACKEND", "direct")

    rt = runtime.runtime()

    assert rt.objects() is not None
    assert rt.vectors() is not None
    assert rt.graphs() is not None
    assert rt.kv() is not None


def test_the_ports_are_the_direct_adapters(monkeypatch) -> None:
    monkeypatch.setenv("STORAGE_BACKEND", "direct")
    from rag_workbench.adapters.direct.objects import DirectObjectAdapter
    from rag_workbench.adapters.direct.vectors import DirectVectorAdapter

    rt = runtime.runtime()

    assert isinstance(rt.objects(), DirectObjectAdapter)
    assert isinstance(rt.vectors(), DirectVectorAdapter)


def test_the_store_ports_are_the_store_adapters(monkeypatch) -> None:
    monkeypatch.setenv("STORAGE_BACKEND", "store")
    from rag_workbench.adapters.store.objects import StoreObjectAdapter
    from rag_workbench.adapters.store.vectors import StoreVectorAdapter

    rt = runtime.runtime()

    assert isinstance(rt.objects(), StoreObjectAdapter)
    assert isinstance(rt.vectors(), StoreVectorAdapter)


def test_storage_mode_is_not_read_anywhere_else() -> None:
    """The whole point: one switch, not fourteen.

    `clients/` holds the retired MCP clients. They still define their own
    `storage_mode()`, but nothing calls it: the four services that did now ask
    the runtime. The directory is deleted with the rest of the MCP path.
    """
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[2] / "rag_workbench"
    hits = [str(p) for p in root.rglob("*.py")
            if "storage_mode()" in p.read_text(encoding="utf-8")
            and "adapters" not in p.parts
            and "clients" not in p.parts
            and p.parent.name != "runtime"]

    assert hits == []
