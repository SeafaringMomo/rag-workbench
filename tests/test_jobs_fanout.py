"""One service being down must not empty the jobs page."""
from __future__ import annotations

import pytest

from fastapi.testclient import TestClient

from rag_workbench.proxy import jobs as fanout
from rag_workbench.proxy.client import ServiceError


@pytest.fixture()
def client(tmp_path, monkeypatch):
    """The real app, with the route's fan-out narrowed to the control ledger."""
    from rag_workbench.api.app import app
    from rag_workbench.core import usage_store
    from types import SimpleNamespace

    monkeypatch.setattr(usage_store, "settings",
                        SimpleNamespace(database_path=str(tmp_path / "ledger.sqlite3")))
    usage_store.init_db()
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture(autouse=True)
def both_planes_remote(monkeypatch):
    """The fan-out tests here are about calling services, so both are remote.

    A plane in `local` mode is not asked at all (its jobs are in this
    process's ledger); `test_a_plane_that_runs_in_this_process_is_not_asked`
    and `test_a_remote_plane_is_asked` override this deliberately.
    """
    monkeypatch.setattr(fanout, "split_is_remote", lambda: True)
    monkeypatch.setattr(fanout, "ingest_is_remote", lambda: True)


def test_one_service_down_still_returns_the_others(monkeypatch) -> None:
    monkeypatch.setattr(fanout, "_fetch_split",
                        lambda kind, limit: (_ for _ in ()).throw(
                            ServiceError("rag-split unreachable", service="rag-split")))
    monkeypatch.setattr(fanout, "_fetch_ingest", lambda kind, limit: [{"id": "in_1"}])
    monkeypatch.setattr(fanout, "_fetch_control", lambda kind, limit: [{"id": "c1"}])

    result = fanout.aggregate(None, 10)

    assert {job["id"] for job in result["jobs"]} == {"in_1", "c1"}
    assert result["unavailable"] == ["split"]


def test_no_service_down_means_no_unavailable(monkeypatch) -> None:
    monkeypatch.setattr(fanout, "_fetch_split", lambda kind, limit: [])
    monkeypatch.setattr(fanout, "_fetch_ingest", lambda kind, limit: [])
    monkeypatch.setattr(fanout, "_fetch_control", lambda kind, limit: [])

    assert fanout.aggregate(None, 10)["unavailable"] == []


def test_the_merge_is_newest_first(monkeypatch) -> None:
    monkeypatch.setattr(fanout, "_fetch_split",
                        lambda kind, limit: [{"id": "sp_2", "created_at": "2026-12-21T10:00"}])
    monkeypatch.setattr(fanout, "_fetch_ingest",
                        lambda kind, limit: [{"id": "in_3", "created_at": "2026-12-21T12:00"}])
    monkeypatch.setattr(fanout, "_fetch_control",
                        lambda kind, limit: [{"id": "c1", "created_at": "2026-12-20T09:00"}])

    ids = [job["id"] for job in fanout.aggregate(None, 10)["jobs"]]

    assert ids == ["in_3", "sp_2", "c1"]


def test_the_merge_is_truncated_to_the_limit(monkeypatch) -> None:
    monkeypatch.setattr(fanout, "_fetch_split",
                        lambda kind, limit: [{"id": f"sp_{i}", "created_at": f"2026-12-2{i}"}
                                             for i in range(5)])
    monkeypatch.setattr(fanout, "_fetch_ingest", lambda kind, limit: [])
    monkeypatch.setattr(fanout, "_fetch_control", lambda kind, limit: [])

    assert len(fanout.aggregate(None, 2)["jobs"]) == 2


def test_the_limit_is_clamped(monkeypatch) -> None:
    """A caller asking for everything must not pull an unbounded list."""
    captured: dict = {}

    def spy(kind, limit):
        captured["limit"] = limit
        return []

    monkeypatch.setattr(fanout, "_fetch_split", spy)
    monkeypatch.setattr(fanout, "_fetch_ingest", lambda kind, limit: [])
    monkeypatch.setattr(fanout, "_fetch_control", lambda kind, limit: [])
    fanout.aggregate(None, 100000)

    assert captured["limit"] == 200


@pytest.mark.parametrize("job_id,where", [
    ("sp_1", "split"), ("qa_1", "split"),
    ("in_1", "ingest"),
    ("abc", "control"), ("", "control"),
])
def test_a_job_id_routes_by_its_prefix(job_id: str, where: str) -> None:
    assert fanout.route_by_prefix(job_id) == where


def test_a_split_job_is_fetched_from_the_split_service(monkeypatch) -> None:
    seen: list[str] = []

    class Fake:
        def request(self, method, path, **kw):
            seen.append(path)
            return {"id": "sp_1"}

    monkeypatch.setattr(fanout, "split_client", lambda: Fake())

    assert fanout.fetch_job("sp_1") == {"id": "sp_1"}
    assert seen == ["/v1/jobs/sp_1"]


def test_a_missing_job_answers_none_not_an_error(monkeypatch) -> None:
    class Fake:
        def request(self, method, path, **kw):
            raise ServiceError("not found", status=404, service="rag-ingest")

    monkeypatch.setattr(fanout, "ingest_client", lambda: Fake())

    assert fanout.fetch_job("in_missing") is None


def test_an_unreachable_service_raises_at_detail_time(monkeypatch) -> None:
    """A detail page for a service that is down has no answer to give."""
    class Fake:
        def request(self, method, path, **kw):
            raise ServiceError("down", service="rag-split")

    monkeypatch.setattr(fanout, "split_client", lambda: Fake())

    with pytest.raises(ServiceError):
        fanout.fetch_job("sp_1")


def test_the_route_reports_an_outage_in_a_header(client, monkeypatch) -> None:
    """The body stays a list; the outage travels beside it.

    The overview page renders the list directly, so the response shape cannot
    change. A header still tells the UI that one page's history is incomplete.
    """
    from rag_workbench.proxy import jobs as jobs_module

    monkeypatch.setattr(jobs_module, "_fetch_split",
                        lambda kind, limit: (_ for _ in ()).throw(
                            ServiceError("rag-split unreachable", service="rag-split")))
    monkeypatch.setattr(jobs_module, "_fetch_ingest", lambda kind, limit: [])
    monkeypatch.setattr(jobs_module, "_fetch_control", lambda kind, limit: [])

    response = client.get("/api/jobs")

    assert response.status_code == 200
    assert response.json() == []
    assert response.headers["X-Unavailable-Services"] == "split"


def test_a_plane_that_runs_in_this_process_is_not_asked(monkeypatch) -> None:
    """Local mode runs the plane here: no service exists to call or to miss.

    With the shipped `.env` neither mode switch is set, so both planes run
    inside the control process. Probing 8101/8102 anyway would mark every
    page's history incomplete and paint both health rows red while nothing is
    actually missing.
    """
    monkeypatch.setattr(fanout, "split_is_remote", lambda: False)
    monkeypatch.setattr(fanout, "ingest_is_remote", lambda: False)
    called: list[str] = []
    monkeypatch.setattr(fanout, "_fetch_split", lambda kind, limit: called.append("split") or [])
    monkeypatch.setattr(fanout, "_fetch_ingest", lambda kind, limit: called.append("ingest") or [])
    monkeypatch.setattr(fanout, "_fetch_control", lambda kind, limit: [{"id": "sp_1"}])

    result = fanout.aggregate(None, 10)

    assert called == []
    assert result["unavailable"] == []
    assert [job["id"] for job in result["jobs"]] == ["sp_1"]


def test_a_remote_plane_is_asked(monkeypatch) -> None:
    monkeypatch.setattr(fanout, "split_is_remote", lambda: True)
    monkeypatch.setattr(fanout, "ingest_is_remote", lambda: False)
    called: list[str] = []
    monkeypatch.setattr(fanout, "_fetch_split", lambda kind, limit: called.append("split") or [])
    monkeypatch.setattr(fanout, "_fetch_ingest", lambda kind, limit: called.append("ingest") or [])
    monkeypatch.setattr(fanout, "_fetch_control", lambda kind, limit: [])

    fanout.aggregate(None, 10)

    assert called == ["split"]
