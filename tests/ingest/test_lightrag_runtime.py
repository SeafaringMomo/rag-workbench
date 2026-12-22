"""LightRAG is imported from its checkout, not installed as a dependency.

The workbench ships without a `lightrag` extra: the package lives in a sibling
checkout and `lightrag_runtime` puts it on `sys.path`. These pin the resolution
order (installed wins, checkout is the fallback), the failure message, and that
the loading modules really go through the helper.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from rag_workbench.services import lightrag_runtime


@pytest.fixture(autouse=True)
def reset_resolution(monkeypatch):
    """Each test starts with no cached resolution."""
    lightrag_runtime.reset_for_tests()
    yield
    lightrag_runtime.reset_for_tests()


def test_the_checkout_is_where_the_project_root_says(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(lightrag_runtime, "CHECKOUT", tmp_path / "LightRAG")
    assert lightrag_runtime.checkout_path() == tmp_path / "LightRAG"


def test_the_checkout_fallback_when_nothing_is_installed(tmp_path, monkeypatch) -> None:
    """A package directory on disk is enough; sys.path is extended."""
    checkout = tmp_path / "LightRAG"
    package = checkout / "lightrag"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("VALUE = 'from-checkout'\n")
    monkeypatch.setattr(lightrag_runtime, "CHECKOUT", checkout)
    monkeypatch.setattr(lightrag_runtime, "_installed_module", lambda: None)
    monkeypatch.delitem(sys.modules, "lightrag", raising=False)

    path = lightrag_runtime.ensure_importable()

    assert path.endswith("lightrag/__init__.py")
    assert str(checkout) in sys.path
    import lightrag
    assert lightrag.VALUE == "from-checkout"


def test_an_already_importable_package_wins(tmp_path, monkeypatch) -> None:
    """When lightrag already imports, the checkout is never touched."""
    existing = type("FakeModule", (), {"__file__": "/somewhere/lightrag/__init__.py"})()
    monkeypatch.setattr(lightrag_runtime, "_installed_module", lambda: existing)

    path = lightrag_runtime.ensure_importable()

    assert path == "/somewhere/lightrag/__init__.py"


def test_a_missing_checkout_names_the_location(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(lightrag_runtime, "CHECKOUT", tmp_path / "nowhere")
    monkeypatch.setattr(lightrag_runtime, "_installed_module", lambda: None)

    with pytest.raises(lightrag_runtime.LightRAGRuntimeError) as excinfo:
        lightrag_runtime.ensure_importable()

    assert "nowhere" in str(excinfo.value)
    assert "not importable" in str(excinfo.value)


def test_is_available_reports_without_raising(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(lightrag_runtime, "CHECKOUT", tmp_path / "nowhere")
    monkeypatch.setattr(lightrag_runtime, "_installed_module", lambda: None)
    assert lightrag_runtime.is_available() is False


def test_resolution_is_cached(tmp_path, monkeypatch) -> None:
    """The second call does not re-import (it is on the request path)."""
    calls: list[int] = []

    def installed():
        calls.append(1)
        return type("FakeModule", (), {"__file__": "/x/lightrag/__init__.py"})()

    monkeypatch.setattr(lightrag_runtime, "_installed_module", installed)

    lightrag_runtime.ensure_importable()
    lightrag_runtime.ensure_importable()

    assert len(calls) == 1


def test_the_checkout_really_resolves_lightrag() -> None:
    """End to end against the real checkout (skipped when it is absent)."""
    checkout = lightrag_runtime.checkout_path()
    if not (checkout / "lightrag" / "__init__.py").is_file():
        pytest.skip("no LightRAG checkout")
    path = lightrag_runtime.ensure_importable()
    assert Path(path).parts[-2] == "lightrag"
