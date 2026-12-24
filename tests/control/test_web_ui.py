"""The served UI contract: one frontend, the React build at `/`.

The React sources are typechecked and tested by `npm run build` / `npm test`;
what the Python suite owns is the seam between FastAPI and that build:

- `/` serves the build when it exists and answers 503 (not a stale fallback)
  when it does not;
- client-side routes get the shell, while an unknown `/api/...` path stays a
  JSON 404;
- the frontend sources call the endpoints the backend actually registers.

The last one is a cheap cross-check: `webui/base/src/api/endpoints.ts` is the
single place URLs are written, so every path it contains must exist in the
OpenAPI document. Since the UI is an npm workspace (`webui/{shared,base,split,
ingest}`), the control-plane pages live in the `base` app; the split and ingest
apps get their own reconciliation in Task 15.
"""
from __future__ import annotations

import re

from fastapi.testclient import TestClient

from rag_workbench.api.app import app
from rag_core.paths import WEBUI_DIR, WEBUI_DIST

ENDPOINT_RE = re.compile(r"""['"`](/api/[^'"`?\s]*)""")


def built() -> bool:
    return (WEBUI_DIST / "index.html").is_file()


def test_the_frontend_has_exactly_one_entrypoint() -> None:
    """The `base` app is the control plane's only UI; no second copy may drift."""
    base = WEBUI_DIR / "base"
    assert (base / "index.html").is_file()
    assert (base / "src" / "main.tsx").is_file()
    assert not (WEBUI_DIR.parent / "web").exists(), "legacy web/ must stay deleted"


def test_the_root_serves_the_build_or_explains_how_to_make_it() -> None:
    response = TestClient(app).get("/")

    if built():
        assert response.status_code == 200
        assert "text/html" in response.headers["content-type"]
        assert '<div id="root">' in response.text
    else:
        # A fresh checkout has no dist/: saying so beats serving nothing.
        assert response.status_code == 503
        assert "npm run build" in response.json()["detail"]


def test_the_base_ui_is_told_to_call_its_own_origin() -> None:
    """The base is same-origin with itself, so its API base stays empty.

    The split and ingest apps inject their service's own URL here — inside the
    sandbox `location.origin` is the *base's*, so they cannot rely on it. The
    base can: `""` makes `client.ts` send `/api/...` to this very origin.
    """
    if not built():
        return
    html = TestClient(app).get("/").text

    assert 'window.__API_BASE__ = "";' in html
    # A classic inline script runs before a deferred module script, so being
    # ahead of the module tag is what guarantees it is set before the first call.
    assert html.index("window.__API_BASE__") < html.index('type="module"')


def test_client_routes_get_the_shell_but_api_typos_stay_404() -> None:
    client = TestClient(app)
    if built():
        deep_link = client.get("/chat")
        assert deep_link.status_code == 200
        assert '<div id="root">' in deep_link.text
    else:
        assert client.get("/chat").status_code == 503

    api_typo = client.get("/api/definitely-not-a-route")
    assert api_typo.status_code == 404
    assert api_typo.headers["content-type"].startswith("application/json")


def test_every_frontend_endpoint_exists_on_the_server() -> None:
    """A renamed backend route must fail here, not in the browser."""
    source = (WEBUI_DIR / "base" / "src" / "api" / "endpoints.ts").read_text(encoding="utf-8")
    paths = sorted(set(ENDPOINT_RE.findall(source)))
    assert paths, "endpoints.ts must contain absolute /api URLs"

    spec = TestClient(app).get("/openapi.json").json()["paths"]
    missing = []
    for path in paths:
        # `/api/split/documents/${docId}/chunks?offset=0` → a concrete instance
        # to compare against the OpenAPI template (`{doc_id}`).
        literal = re.sub(r"\$\{[^}]+\}", "x", path.split("?")[0])
        if not any(_matches(template, literal) for template in spec):
            missing.append(path)
    assert not missing, f"frontend calls unregistered paths: {missing}"


def _matches(template: str, literal: str) -> bool:
    """Whether a concrete path fits a FastAPI path template."""
    pattern = re.sub(r"\{[^}]+\}", "[^/]+", re.escape(template).replace(r"\{", "{").replace(r"\}", "}"))
    return re.fullmatch(pattern, literal) is not None


def test_config_reports_the_app_version_for_the_header() -> None:
    """/api/config feeds the header's version badge; without the key it shows '—'."""
    from rag_workbench.api import runtime
    response = TestClient(app).get("/api/config")
    assert response.status_code == 200
    assert response.json()["version"] == runtime.APP_VERSION


def test_the_public_addresses_follow_the_bind_address(monkeypatch) -> None:
    """Each page is told to call its own service, derived from HOST.

    A wildcard bind is not an address a browser can dial, so it falls back to
    the loopback. The documented defaults are computed once at import (like
    every other `.env` value here), so the derivation is checked directly; the
    base origin is a property and is checked per access.
    """
    from rag_core import config as config_module

    monkeypatch.setenv("HOST", "0.0.0.0")
    monkeypatch.setenv("PORT", "1579")

    assert config_module._public_url(8101) == "http://127.0.0.1:8101"
    assert config_module._public_url(8102) == "http://127.0.0.1:8102"
    assert config_module.Settings(webui_base_origin="").webui_base_origin_list \
        == ["http://127.0.0.1:1579"]

    monkeypatch.setenv("HOST", "192.168.1.5")
    assert config_module._public_url(8101) == "http://192.168.1.5:8101"
    assert config_module.Settings(
        webui_base_origin="http://a.example:1, http://b.example:2/"
    ).webui_base_origin_list == ["http://a.example:1", "http://b.example:2"]
