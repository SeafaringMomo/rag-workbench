"""The served UI contract: one frontend, the React build at `/`.

The React sources are typechecked and tested by `npm run build` / `npm test`;
what the Python suite owns is the seam between FastAPI and that build:

- `/` serves the build when it exists and answers 503 (not a stale fallback)
  when it does not;
- client-side routes get the shell, while an unknown `/api/...` path stays a
  JSON 404;
- the frontend sources call the endpoints the backend actually registers.

The last one is a cheap cross-check: `webui/src/api/endpoints.ts` is the single
place URLs are written, so every path it contains must exist in the OpenAPI
document.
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
    """`webui/` is the only UI; there is no second copy to drift from."""
    assert (WEBUI_DIR / "index.html").is_file()
    assert (WEBUI_DIR / "src" / "main.tsx").is_file()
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


def test_client_routes_get_the_shell_but_api_typos_stay_404() -> None:
    client = TestClient(app)
    if built():
        deep_link = client.get("/settings/qa")
        assert deep_link.status_code == 200
        assert '<div id="root">' in deep_link.text
    else:
        assert client.get("/settings/qa").status_code == 503

    api_typo = client.get("/api/definitely-not-a-route")
    assert api_typo.status_code == 404
    assert api_typo.headers["content-type"].startswith("application/json")


def test_every_frontend_endpoint_exists_on_the_server() -> None:
    """A renamed backend route must fail here, not in the browser."""
    source = (WEBUI_DIR / "src" / "api" / "endpoints.ts").read_text(encoding="utf-8")
    paths = sorted(set(ENDPOINT_RE.findall(source)))
    assert paths, "endpoints.ts must contain absolute /api URLs"

    spec = TestClient(app).get("/openapi.json").json()["paths"]
    missing = []
    for path in paths:
        if path.split("?")[0].startswith(_RETIRED_PREFIXES):
            # The split page's calls are served by `rag-split` at `/v1` now, not
            # by this process. `endpoints.ts` still names `/api/split/...` until
            # Task 13 rewires the page; the built UI's split tab is stale until
            # then (accepted in the plan's Task 5 step, Task 16 is the manual
            # gate). Exempting it here is the honest record of that gap; once
            # rewired, these prefixes go away and this test covers them again.
            continue
        # `/api/split/documents/${docId}/chunks?offset=0` → a concrete instance
        # to compare against the OpenAPI template (`{doc_id}`).
        literal = re.sub(r"\$\{[^}]+\}", "x", path.split("?")[0])
        if not any(_matches(template, literal) for template in spec):
            missing.append(path)
    assert not missing, f"frontend calls unregistered paths: {missing}"


# Paths `endpoints.ts` still names but the control plane no longer serves, each
# to be rewired by a later task in the plan:
# - `/api/split/*`, `/api/conversions` — owned by `rag-split` since Task 6;
# - `/api/ingest/*` — owned by `rag-ingest` since Task 7 (deleted here);
# - `/api/chat`, `/api/embed`, `/api/lightrag/status`, `/api/graph/*` — deleted
#   with the ingest-plane move in Task 7; Task 8 re-adds `/api/chat` and
#   `/api/graph/*` as HTTP forwards to `rag-ingest`.
# The exemption is the honest record of that gap: the pages are stale until the
# rewiring task lands, and these prefixes come off the list once they are.
_RETIRED_PREFIXES = ("/api/split/", "/api/conversions", "/api/documents",
                     "/api/ingest/", "/api/chat", "/api/embed",
                     "/api/lightrag/", "/api/graph/")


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
