"""The ingest service serves its own SPA, with its own API base injected.

Mirrors `tests/split/test_split_web.py`: the ingest page runs inside the base's
micro-app sandbox, so its shell must name `rag-ingest`'s own public address
rather than relying on `location.origin`, and an unknown `/v1/...` path must
stay a JSON 404 instead of the HTML shell.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import rag_ingest.app as ingest_app
from rag_core import ledger, paths

INGEST_BASE = "http://127.0.0.1:8102"

INDEX = (
    "<!doctype html>\n<html lang=\"zh-CN\"><head>\n"
    '<script type="module" crossorigin src="/assets/index.js"></script>\n'
    "</head><body><div id=\"root\"></div></body></html>\n"
)


def _write_dist(tmp_path):
    root = tmp_path / "dist"
    (root / "assets").mkdir(parents=True)
    (root / "index.html").write_text(INDEX, encoding="utf-8")
    return root


@pytest.fixture()
def client(tmp_path, monkeypatch):
    """The ingest app against a temp ledger, staging root and UI build."""
    class FakeSettings:
        staging_dir = str(tmp_path / "staging")
        upload_dir = str(tmp_path / "uploads")
        ingest_ledger_path = str(tmp_path / "ingest.sqlite3")
        ingest_public_url = INGEST_BASE

    (tmp_path / "uploads").mkdir()
    from rag_ingest import routes as ingest_routes

    monkeypatch.setattr(ingest_app, "settings", FakeSettings)
    monkeypatch.setattr(ingest_routes, "settings", FakeSettings, raising=False)
    monkeypatch.setattr(paths, "WEBUI_INGEST_DIST", _write_dist(tmp_path))
    ledger.configure(FakeSettings.ingest_ledger_path)
    ledger.init_db()
    with TestClient(ingest_app.app) as test_client:
        yield test_client


def test_the_ingest_service_injects_its_own_api_base(client) -> None:
    response = client.get("/")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    html = response.text
    assert f'window.__API_BASE__ = "{INGEST_BASE}";' in html
    assert html.index("window.__API_BASE__") < html.index('type="module"')
    assert '<div id="root">' in html


def test_a_client_route_gets_the_shell_with_the_same_injection(client) -> None:
    response = client.get("/ingest/deep/link")

    assert response.status_code == 200
    assert f'window.__API_BASE__ = "{INGEST_BASE}";' in response.text


def test_an_unknown_api_path_is_404_not_html(client) -> None:
    response = client.get("/v1/definitely-not-a-route")

    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/json")
