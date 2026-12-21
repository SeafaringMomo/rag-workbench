"""`/api/health` is cached; `/api/health/check` must bypass that cache.

The Overview page polls the cached GET (a probe calls every model, so it is far
too expensive to run on every visit) and offers a "重新检测" button wired to the
POST. If the POST reuses the cache the button silently does nothing until the
TTL lapses, which is what this pins.
"""
from __future__ import annotations

import asyncio

from fastapi.testclient import TestClient

from rag_workbench.api import runtime
from rag_workbench.api.app import app


def _reset_cache(monkeypatch) -> None:
    monkeypatch.setattr(runtime, "health_cache", {"time": 0.0, "value": None})


def test_get_serves_the_cached_report(monkeypatch) -> None:
    _reset_cache(monkeypatch)
    report = {"models": [], "services": [{"name": "Milvus", "status": "connected"}]}
    runtime.health_cache.update(time=1e12, value=report)  # never stale
    calls: list[str] = []

    async def fake_probe() -> list[dict]:
        calls.append("probed")
        return []

    monkeypatch.setattr("rag_workbench.api.routes.system.service_health", fake_probe)
    response = TestClient(app).get("/api/health")
    assert response.status_code == 200
    assert response.json() == report
    assert calls == [], "a warm cache must not re-probe"


def test_post_forces_a_fresh_probe(monkeypatch) -> None:
    _reset_cache(monkeypatch)
    runtime.health_cache.update(time=1e12, value={"models": [], "services": []})
    calls: list[str] = []

    async def fake_probe() -> list[dict]:
        calls.append("probed")
        return [{"name": "MinerU", "status": "connected"}]

    monkeypatch.setattr("rag_workbench.api.routes.system.service_health", fake_probe)
    monkeypatch.setattr("rag_workbench.api.routes.system.registry.health", lambda: [])
    response = TestClient(app).post("/api/health/check")
    assert response.status_code == 200
    assert calls == ["probed"], "the explicit check must not reuse the cache"
    assert response.json()["services"][0]["name"] == "MinerU"


def test_the_lock_is_asyncio_not_threading() -> None:
    """The probe holds its lock across awaits, so it cannot be a threading.Lock."""
    from rag_workbench.api.routes import system

    assert isinstance(system._probe_lock, asyncio.Lock)


# ---------------------------------------------------- the two service planes
def test_service_health_names_both_planes(monkeypatch) -> None:
    """Each plane is its own process; the report says whether each one answers."""
    from rag_workbench.api.routes import system

    class FakeClient:
        def __init__(self, *, down: bool):
            self.down = down
            self.timeout = None
            self.paths: list[str] = []

        def request(self, method, path, **kwargs):
            self.paths.append(path)
            if self.down:
                from rag_workbench.proxy.client import ServiceError
                raise ServiceError("rag-split unreachable", service="rag-split")
            return {"status": "ok"}

    monkeypatch.setattr(system, "split_is_remote", lambda: True)
    monkeypatch.setattr(system, "ingest_is_remote", lambda: True)
    split = FakeClient(down=True)
    ingest = FakeClient(down=False)
    monkeypatch.setattr(system, "split_client", lambda: split)
    monkeypatch.setattr(system, "ingest_client", lambda: ingest)

    services = asyncio.run(system.service_health())

    by_name = {row["name"]: row for row in services}
    assert by_name["切分服务"]["status"] == "error"
    assert "unreachable" in by_name["切分服务"]["error"]
    assert by_name["入库服务"]["status"] == "connected"
    assert split.paths == ["/v1/healthz"]
    assert ingest.paths == ["/v1/healthz"]


def test_the_service_probe_does_not_inherit_the_ingest_timeout(monkeypatch) -> None:
    """`SERVICE_CALL_TIMEOUT` is 30 minutes for an ingest; a health check is not."""
    from rag_workbench.api.routes import system

    seen: list[float] = []

    class FakeClient:
        def __init__(self):
            self._timeout = None

        @property
        def timeout(self):
            return self._timeout

        @timeout.setter
        def timeout(self, value):
            self._timeout = value
            seen.append(value)

        def request(self, method, path, **kwargs):
            return {}

    monkeypatch.setattr(system, "split_is_remote", lambda: True)
    monkeypatch.setattr(system, "ingest_is_remote", lambda: True)
    monkeypatch.setattr(system, "split_client", lambda: FakeClient())
    monkeypatch.setattr(system, "ingest_client", lambda: FakeClient())

    asyncio.run(system.service_health())

    assert seen
    for value in seen:
        # A whole Timeout (see the connect-bound test below) with a short read.
        assert value.read is not None and value.read <= 5


def test_a_local_plane_is_not_probed(monkeypatch) -> None:
    """Local mode runs the plane here: no service exists, so nothing is asked."""
    from rag_workbench.api.routes import system

    monkeypatch.setattr(system, "split_is_remote", lambda: False)
    monkeypatch.setattr(system, "ingest_is_remote", lambda: False)
    monkeypatch.setattr(system, "split_client", lambda: _fail("split must not be probed"))
    monkeypatch.setattr(system, "ingest_client", lambda: _fail("ingest must not be probed"))

    rows = asyncio.run(system._service_rows())

    assert rows == [{"name": "切分服务", "status": "local"},
                    {"name": "入库服务", "status": "local"}]


def test_the_remote_probe_bounds_connect_as_well_as_read(monkeypatch) -> None:
    """`ServiceClient` defaults connect to 15s; a whole `Timeout` must replace it.

    Setting only the float leaves connect at 15, and a black-holed address
    holds the health route (and `_probe_lock`) for that long.
    """
    import httpx

    from rag_workbench.api.routes import system

    assigned: list[object] = []

    class FakeClient:
        def __init__(self):
            self.timeout = None

        def request(self, method, path, **kwargs):
            assigned.append(self.timeout)
            return {}

    monkeypatch.setattr(system, "split_is_remote", lambda: True)
    monkeypatch.setattr(system, "ingest_is_remote", lambda: True)
    monkeypatch.setattr(system, "split_client", FakeClient)
    monkeypatch.setattr(system, "ingest_client", FakeClient)

    asyncio.run(system._service_rows())

    assert len(assigned) == 2
    for value in assigned:
        assert isinstance(value, httpx.Timeout), f"expected a whole Timeout, got {value!r}"
        assert value.connect is not None and value.connect <= system.SERVICE_PROBE_TIMEOUT


def _fail(message: str):
    raise AssertionError(message)
