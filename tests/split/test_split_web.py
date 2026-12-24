"""The split service serves its own SPA, with its own API base injected.

The split page runs inside the base UI's micro-app sandbox, where
`window.location.origin` is the *base's* origin, so a relative `/v1/jobs` would
reach the control plane instead of this service. The shell it serves therefore
names this service's own public address in `window.__API_BASE__`, and it must do
so before the module script runs (`client.ts` reads it on the first request).

Every test here builds a three-line `index.html` in a temp directory and points
the service at it, so the suite does not need `npm run build` to have run.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import rag_split.app as split_app
from rag_core import ledger, paths

SPLIT_BASE = "http://127.0.0.1:8101"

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


def _dist_with(tmp_path, html: str):
    """A one-file build, for a test that calls `spa_index` directly."""
    root = tmp_path / "direct"
    root.mkdir()
    (root / "index.html").write_text(html, encoding="utf-8")
    return root


@pytest.fixture()
def client(tmp_path, monkeypatch):
    """The split app against a temp ledger, staging root and UI build."""
    class FakeSettings:
        staging_dir = str(tmp_path / "staging")
        upload_dir = str(tmp_path / "uploads")
        max_upload_mb = 10
        conversion_workers = 1
        split_ledger_path = str(tmp_path / "split.sqlite3")
        split_public_url = SPLIT_BASE

    (tmp_path / "uploads").mkdir()
    from rag_split import routes as split_routes

    monkeypatch.setattr(split_app, "settings", FakeSettings)
    monkeypatch.setattr(split_routes, "settings", FakeSettings)
    monkeypatch.setattr(paths, "WEBUI_SPLIT_DIST", _write_dist(tmp_path))
    ledger.configure(FakeSettings.split_ledger_path)
    ledger.init_db()
    with TestClient(split_app.app) as test_client:
        yield test_client


def test_the_split_service_injects_its_own_api_base(client) -> None:
    response = client.get("/")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    html = response.text
    assert f'window.__API_BASE__ = "{SPLIT_BASE}";' in html
    # A classic inline script runs before a deferred module script, so being
    # ahead of the module tag is what guarantees the value is set in time.
    assert html.index("window.__API_BASE__") < html.index('type="module"')
    assert '<div id="root">' in html


def test_a_client_route_gets_the_shell_with_the_same_injection(client) -> None:
    response = client.get("/split/deep/link")

    assert response.status_code == 200
    assert f'window.__API_BASE__ = "{SPLIT_BASE}";' in response.text


def test_an_unbuilt_service_explains_how_to_build_it(client, tmp_path,
                                                     monkeypatch) -> None:
    """The dist is resolved per request, so a missing build is a 503, not a 500."""
    monkeypatch.setattr(paths, "WEBUI_SPLIT_DIST", tmp_path / "nothing-here")

    response = client.get("/")

    assert response.status_code == 503
    assert "npm run build -w split" in response.json()["detail"]


def test_an_unknown_api_path_is_404_not_html(client) -> None:
    response = client.get("/v1/definitely-not-a-route")

    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/json")


def test_cors_allows_the_base_ui_origin(client) -> None:
    """The base's page calls this service cross-origin; the middleware echoes it."""
    from rag_core.config import settings

    origin = settings.webui_base_origin_list[0]
    response = client.get("/v1/healthz", headers={"Origin": origin})

    assert response.status_code == 200
    assert response.headers.get("access-control-allow-origin") == origin


def test_cors_is_not_installed_when_no_origin_is_configured() -> None:
    """An empty `allow_origins` would block every cross-origin call; omit instead.

    The same gate is used by all three apps, so this helper-level check covers
    the control plane and `rag-ingest` too.
    """
    from fastapi import FastAPI

    from rag_core.webui import install_cors

    bare = FastAPI()

    @bare.get("/ping")
    def ping():
        return {"ok": True}

    install_cors(bare, [])
    response = TestClient(bare).get("/ping", headers={"Origin": "http://x.example"})

    assert "access-control-allow-origin" not in response.headers


def test_the_injected_url_is_json_encoded(tmp_path) -> None:
    """A quote or backslash in the base must not break out of the script."""
    import json

    from rag_core.webui import spa_index

    base = 'http://x.example/a"b\\c&d'
    html = spa_index(_dist_with(tmp_path, INDEX), base, "split").body.decode()

    assert f"window.__API_BASE__ = {json.dumps(base)};" in html
    assert html.count("window.__API_BASE__") == 1


def test_an_index_without_a_plain_head_still_gets_the_injection(tmp_path) -> None:
    from rag_core.webui import spa_index

    root = _dist_with(
        tmp_path,
        "<!doctype html>\n<html><head lang=\"zh\">\n"
        '<script type="module" src="/assets/index.js"></script>\n'
        "</head><body></body></html>\n")

    html = spa_index(root, "http://127.0.0.1:8101", "split").body.decode()

    assert "<head lang=\"zh\">" in html
    assert html.index("window.__API_BASE__") < html.index('type="module"')


def test_a_header_is_not_mistaken_for_the_head(tmp_path) -> None:
    """`<header>` is a different element; injecting into it would be invisible."""
    from rag_core.webui import spa_index

    root = _dist_with(
        tmp_path,
        "<!doctype html>\n<html><body><header class=\"x\"></header>"
        "<script type=\"module\" src=\"/assets/index.js\"></script>"
        "</body></html>\n")

    response = spa_index(root, "http://127.0.0.1:8101", "split")

    assert response.status_code == 503
    assert "no <head>" in response.body.decode()


def test_an_index_without_any_head_is_a_503_not_a_broken_page(tmp_path) -> None:
    """A page with no `<head>` cannot receive the API base; say so."""
    from rag_core.webui import spa_index

    root = _dist_with(tmp_path, "<!doctype html>\n<html><body></body></html>\n")

    response = spa_index(root, "http://127.0.0.1:8101", "split")

    assert response.status_code == 503
    assert "split" in response.body.decode()


def test_a_script_tag_in_the_base_cannot_break_out(tmp_path) -> None:
    """JSON leaves `<` alone, so `</script>` would end the element and inject.

    The public URL is deployable configuration, not trusted markup; escaping `<`
    to `\\u003c` keeps the whole value inside one script element.
    """
    from rag_core.webui import spa_index

    base = "http://x.example/</script><script>alert(1)</script>"
    html = spa_index(_dist_with(tmp_path, INDEX), base, "split").body.decode()

    assert html.count("<script") == 2  # Vite's one module script + the injected one
    assert "</script><script>alert" not in html
    assert "\\u003c/script" in html
