"""The lifespan starts the services when asked and stops only what it started."""
from __future__ import annotations

import dataclasses

import pytest
from fastapi.testclient import TestClient

from rag_workbench.api import services as services_module


def _ctrl(calls: list[str]):
    """A stand-in for `service_control` that records the lifecycle calls."""
    class Fake:
        def autostart(self):
            calls.append("autostart")

        def shutdown(self):
            calls.append("shutdown")

    return lambda: Fake()


def test_the_suite_never_autostarts() -> None:
    """conftest sets AUTO_START_SERVICES=false before config is imported."""
    from rag_workbench.config import settings
    assert settings.auto_start_services is False


def test_lifespan_autostarts_and_shuts_down_managed_services(monkeypatch) -> None:
    calls: list[str] = []
    # The lifespan imports `service_control` from the module, so that is the
    # name to replace.
    monkeypatch.setattr(services_module, "service_control", _ctrl(calls))
    # The suite turns autostart off globally; this test is the one that checks
    # what happens when a deployment leaves it on.
    import rag_workbench.config as config
    monkeypatch.setattr(config, "settings", dataclasses.replace(
        config.settings, auto_start_services=True))
    from rag_workbench.api.app import app
    with TestClient(app):
        pass
    assert calls == ["autostart", "shutdown"]


def test_autostart_failure_does_not_fail_startup(monkeypatch) -> None:
    class Fake:
        def autostart(self):
            raise RuntimeError("ports taken")

        def shutdown(self):
            return None

    monkeypatch.setattr(services_module, "service_control", lambda: Fake())
    from rag_workbench.api.app import app
    with TestClient(app) as client:
        assert client.get("/api/config").status_code == 200
