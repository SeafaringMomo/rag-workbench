"""The control plane's shared usage surface and its callback address.

These are contract tests with the services stubbed. The ingest proxy
(`/api/ingest/*`) this file once covered is retired: the ingest page calls
`rag-ingest` directly, so its `/v1/documents`, `/v1/jobs` and `/v1/targets`
tests now live in `tests/ingest/` (and `test_api_surface.py` pins their absence
here). What remains here is the usage endpoints reading this process's ledger,
the jobs list merging three ledgers, and the callback address.
"""
from __future__ import annotations

from types import SimpleNamespace

from fake_services import use_fake_services

import pytest
from fastapi.testclient import TestClient

from rag_workbench.api.app import app


@pytest.fixture()
def services(monkeypatch):
    """A stand-in for both services: the control plane calls them for everything."""
    return use_fake_services(monkeypatch)


@pytest.fixture()
def client(tmp_path, monkeypatch, services):
    """A client whose ledger is a temp database, never `data/usage.sqlite3`.

    The routes write real job rows, so without this the test suite would leave
    fabricated jobs in the developer's ledger and the running app would show a
    document that was never uploaded.
    """
    from rag_core import usage_store
    ledger = SimpleNamespace(database_path=str(tmp_path / "ledger.sqlite3"))
    monkeypatch.setattr(usage_store, "settings", ledger)
    usage_store.init_db()
    with TestClient(app) as test_client:
        yield test_client


# ------------------------------------------------------------ usage by domain
def test_usage_can_be_read_per_domain(client) -> None:
    """The split and ingest pages show their own cost, not the whole ledger."""
    from rag_core import usage_scope, usage_store

    with usage_scope.scoped("split"):
        usage_store.record_usage("m1", "chunking", input_tokens=10, output_tokens=5)
    with usage_scope.scoped("ingest"):
        usage_store.record_usage("m1", "lightrag", input_tokens=100, output_tokens=50)

    body = client.get("/api/usage?domain=split").json()

    assert body["totals"]["total_tokens"] == 15
    assert body["totals"]["calls"] == 1
    assert body["domain"] == "split"


def test_usage_rejects_an_unknown_domain(client) -> None:
    assert client.get("/api/usage?domain=nonsense").status_code == 422


def test_overall_usage_reports_every_domain(client) -> None:
    from rag_core import usage_scope, usage_store

    with usage_scope.scoped("chat"):
        usage_store.record_usage("m1", "chat", input_tokens=1, output_tokens=1)

    body = client.get("/api/usage").json()

    assert body["domains"]["chat"]["calls"] == 1
    assert "split" not in body["domains"] or body["domains"]["split"]["calls"] == 0


def test_a_jobs_usage_is_reported_by_job_id(client) -> None:
    from rag_core import usage_scope, usage_store

    with usage_scope.scoped("split", "job-42"):
        usage_store.record_usage("m1", "qa", input_tokens=7, output_tokens=3)

    body = client.get("/api/usage/jobs/job-42").json()

    assert body["total_tokens"] == 10
    assert body["job_id"] == "job-42"


def test_jobs_carry_usage_so_the_list_shows_this_runs_cost(client) -> None:
    """One grouped query, not one per row: the list already renders a table."""
    from rag_core import usage_scope, usage_store

    usage_store.create_job("job-u1", "split", {"chunker": "fixed"})
    usage_store.create_job("job-u2", "split", {"chunker": "fixed"})
    with usage_scope.scoped("split", "job-u1"):
        usage_store.record_usage("m1", "chunking", input_tokens=10, output_tokens=5)

    jobs = {job["id"]: job for job in client.get("/api/jobs?kind=split").json()}

    assert jobs["job-u1"]["usage"] == {"calls": 1, "total_tokens": 15}
    assert jobs["job-u2"]["usage"] == {"calls": 0, "total_tokens": 0}


def test_a_job_detail_reports_the_same_usage_as_the_list(client) -> None:
    from rag_core import usage_scope, usage_store

    usage_store.create_job("job-u3", "split", {})
    with usage_scope.scoped("split", "job-u3"):
        usage_store.record_usage("m1", "qa", input_tokens=4, output_tokens=6)

    detail = client.get("/api/jobs/job-u3").json()

    assert detail["usage"] == {"calls": 1, "total_tokens": 10}


def test_the_callback_url_follows_the_bind_address(monkeypatch) -> None:
    """A workbench bound to a LAN address is not reachable on the loopback.

    The default `CONTROL_SERVICE_URL` used to be a hardcoded 127.0.0.1, so a
    deployment with `HOST=192.168.137.96` had every split report back to a port
    nothing listened on, and the document stayed `splitting` with no error
    anywhere the user could see.
    """
    from rag_core import config

    monkeypatch.delenv("CONTROL_SERVICE_URL", raising=False)
    monkeypatch.setenv("HOST", "192.168.137.96")
    monkeypatch.setenv("PORT", "1579")
    assert config._control_url() == "http://192.168.137.96:1579"

    monkeypatch.setenv("HOST", "0.0.0.0")
    assert config._control_url() == "http://127.0.0.1:1579"



def test_the_env_template_does_not_pin_the_callback_to_the_loopback() -> None:
    """`cp .env.example .env` must not reproduce the callback bug.

    The template sets HOST to a LAN address; an explicit 127.0.0.1 callback
    there is unreachable, so a fresh install would leave documents at
    `splitting`. The key must be present (documented) but empty (derived).
    """
    from pathlib import Path

    template = (Path(__file__).resolve().parents[2] / ".env.example").read_text()
    lines = [line.strip() for line in template.splitlines()
             if line.strip().startswith("CONTROL_SERVICE_URL")]
    assert lines == ["CONTROL_SERVICE_URL="], lines
