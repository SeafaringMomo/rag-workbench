"""Start/stop routes: mapping the registry's outcomes onto HTTP."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from rag_workbench.api.app import app
from rag_workbench.api.routes import services as routes
from rag_workbench.api.services import ServiceBusy, ServiceConflict


class Fake:
    def __init__(self):
        self.calls: list[tuple] = []

    def status(self):
        return [{"name": "split", "label": "切分服务", "status": "running",
                 "managed": True, "pid": 11, "url": "http://127.0.0.1:8101",
                 "busy": 0, "error": ""}]

    def start(self, name):
        self.calls.append(("start", name))
        return {"name": name, "status": "running"}

    def stop(self, name, *, force=False):
        self.calls.append(("stop", name, force))
        return {"name": name, "status": "stopped"}


@pytest.fixture()
def fake(monkeypatch):
    instance = Fake()
    monkeypatch.setattr(routes, "service_control", lambda: instance)
    return instance


def test_status_lists_both_services(fake) -> None:
    body = TestClient(app).get("/api/services").json()
    assert body["services"][0]["name"] == "split"


def test_start_forwards_the_name(fake) -> None:
    response = TestClient(app).post("/api/services/split/start")
    assert response.status_code == 200
    assert fake.calls == [("start", "split")]


def test_stop_passes_force(fake) -> None:
    TestClient(app).post("/api/services/ingest/stop?force=true")
    assert fake.calls == [("stop", "ingest", True)]


def test_a_conflict_is_409(fake, monkeypatch) -> None:
    monkeypatch.setattr(fake, "stop", lambda *a, **k: (_ for _ in ()).throw(
        ServiceConflict("split was started outside the control plane")))
    response = TestClient(app).post("/api/services/split/stop")
    assert response.status_code == 409


def test_a_busy_stop_reports_the_count(fake, monkeypatch) -> None:
    monkeypatch.setattr(fake, "stop", lambda *a, **k: (_ for _ in ()).throw(
        ServiceBusy(3)))
    response = TestClient(app).post("/api/services/split/stop")
    assert response.status_code == 409
    assert response.json()["count"] == 3


def test_an_unknown_name_is_404(fake, monkeypatch) -> None:
    monkeypatch.setattr(fake, "start", lambda name: (_ for _ in ()).throw(KeyError(name)))
    assert TestClient(app).post("/api/services/worker/start").status_code == 404
