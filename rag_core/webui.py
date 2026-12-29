"""Serve one built Vite app at `/` and tell it where its API lives.

All three processes serve a UI from a Vite build (`webui/{base,split,ingest}/dist`),
and each must hand its own page the address it should call. The base is
same-origin with itself, so it injects an empty base; the split and ingest apps
run inside the base's micro-app sandbox, where `window.location.origin` is the
*base's* origin, so a relative `/v1/jobs` would reach the wrong host. The
injected `window.__API_BASE__` is what `client.ts` prefixes every request with.

The pieces are deliberately small so the three apps register the identical seam:
`spa_index` renders one page, `mount_assets` mounts Vite's `assets/`, and
`register_spa` wires `/` plus the client-side fallback for one app.
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Callable, Sequence

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

logger = logging.getLogger(__name__)

# A path, or a zero-argument callable that returns one. The callable form is how
# a route re-resolves the build on every request: a test can point the service
# at a temp directory, and a build made after startup is picked up without a
# restart.
DistSource = Path | Callable[[], Path]
TextSource = str | Callable[[], str]


def _resolve(source):
    return source() if callable(source) else source


def spa_index(dist: DistSource, api_base: TextSource, app_name: str) -> HTMLResponse | JSONResponse:
    """`index.html` with `window.__API_BASE__` set, or a 503 naming the build.

    The script is inserted immediately after `<head>`. Vite puts its deferred
    `type="module"` script in the `<head>` too, and a classic inline script runs
    before a deferred module script, so the value is in place by the time
    `client.ts` reads it on the first request.

    The URL is JSON-encoded rather than hand-quoted, and `<` is escaped to
    `\\u003c` afterwards: JSON leaves `<` alone, so a value containing
    `</script>` would otherwise close the element and inject markup. The
    `<head>` match allows attributes but not a longer tag name, so `<header>`
    is not mistaken for it; a build with no `<head>` at all answers 503 rather
    than a page with no API base.
    """
    index = Path(_resolve(dist)) / "index.html"
    if not index.is_file():
        return JSONResponse(
            status_code=503,
            content={"detail": (
                f"The {app_name} Web UI has not been built. Run "
                f"`cd webui && npm run build -w {app_name}` and restart.")})
    html = index.read_text(encoding="utf-8")
    encoded = json.dumps(_resolve(api_base)).replace("<", "\\u003c")
    script = f"<script>window.__API_BASE__ = {encoded};</script>"
    # A lambda replacement: the script may contain backslashes (a JSON-escaped
    # one), which `re.sub` would otherwise read as group references.
    injected, count = re.subn(r"<head(?:\s[^>]*)?>", lambda m: f"{m.group(0)}\n    {script}",
                              html, count=1)
    if not count:
        logger.error("%s UI: %s has no <head>; cannot inject __API_BASE__",
                     app_name, index)
        return JSONResponse(
            status_code=503,
            content={"detail": (
                f"The {app_name} Web UI build has no <head> to inject the API "
                f"base into. Rebuild with `cd webui && npm run build -w {app_name}` "
                "and restart.")})
    return HTMLResponse(injected)


def mount_assets(app: FastAPI, dist: DistSource) -> None:
    """Mount Vite's `assets/` next to `index.html` at `/assets`.

    Registered with `check_dir=False` so an unbuilt checkout starts normally and
    answers 503 from `/` instead of failing at import. The directory is resolved
    once, at registration: the build root does not move in a deployment.
    """
    app.mount("/assets",
              StaticFiles(directory=str(Path(_resolve(dist)) / "assets"),
                          check_dir=False),
              name="webui-assets")


def _blocks(path: str, api_prefixes: Sequence[str]) -> bool:
    """Whether a request path belongs to an API rather than a client route."""
    head = path.strip("/")
    for prefix in api_prefixes:
        name = prefix.strip("/")
        if name and (head == name or head.startswith(name + "/")):
            return True
    return False


def register_spa(app: FastAPI, *, dist: DistSource, api_base: TextSource,
                 app_name: str, api_prefixes: Sequence[str],
                 root_in_schema: bool = False) -> None:
    """Serve `dist` at `/`, with the client-side fallback and the injected base.

    `GET /` and any otherwise-unmatched GET get `index.html` with
    `window.__API_BASE__` injected. A path under one of `api_prefixes`
    (`/api/` for the control plane, `/v1/` for the two services) is refused with
    a 404 instead, so a typo there stays JSON rather than becoming HTML the
    client would try to parse.

    `dist` and `api_base` may be callables, resolved per request: a test points
    the app at a temp build and a specific URL without re-registering routes.
    The shell is not API surface, so it is hidden from OpenAPI unless the caller
    pins it there (`root_in_schema`; the control plane's `/` is part of its
    browser contract).
    """
    mount_assets(app, dist)
    resolved_now = Path(_resolve(dist))
    if (resolved_now / "index.html").is_file():
        logger.info("%s UI: serving the React build from %s", app_name, resolved_now)
    else:
        logger.warning(
            "%s UI: no build at %s; `/` answers 503 until "
            "`cd webui && npm run build -w %s` has been run.",
            app_name, resolved_now, app_name)

    @app.get("/", include_in_schema=root_in_schema, name="spa-root")
    def spa_root():
        return spa_index(dist, api_base, app_name)

    @app.get("/{path:path}", include_in_schema=False, name="spa-fallback")
    def spa_fallback(path: str):
        if _blocks(path, api_prefixes):
            raise HTTPException(404, "Not found")
        return spa_index(dist, api_base, app_name)


def install_cors(app: FastAPI, origins: Sequence[str]) -> None:
    """Allow the base UI's origin to call this service cross-origin.

    The browser loads the base page from one origin and the two micro-apps call
    their own service from another, so split and ingest must answer CORS
    preflights. An empty `allow_origins` matches no origin at all, which would
    block every cross-origin call while looking configured, so the middleware
    is omitted when there is nothing to allow. There are no cookies, so
    credentials are not enabled.
    """
    allowed = [origin.strip().rstrip("/") for origin in origins
               if origin and origin.strip()]
    if not allowed:
        return
    app.add_middleware(CORSMiddleware, allow_origins=allowed,
                       allow_methods=["*"], allow_headers=["*"])


# --------------------------------------------------------------- service auth
SERVICE_TOKEN_HEADER = "X-Service-Token"


def install_service_token(app: FastAPI, token: str,
                          *, exempt_paths: Sequence[str] = ("/v1/healthz",)) -> None:
    """Refuse a request that does not carry the control plane's token.

    The two services have no authentication of their own, so a bound-to-LAN
    deployment was open to anything that could reach port 8101/8102. `SERVICE_TOKEN`
    used to be sent by the control plane and ignored here — a guard that only
    looked configured. With a token set, every request must carry it; health
    checks are exempt so a probe can still tell "refused" from "not running".

    An **empty** token leaves the service open, on purpose: it keeps a loopback
    deployment (the default) working without configuration. Exposure is then
    bounded by the bind address and firewall, which the README says.
    """
    if not token:
        return

    from starlette.middleware.base import BaseHTTPMiddleware
    from starlette.requests import Request as StarletteRequest
    from starlette.responses import JSONResponse

    exempt = set(exempt_paths)

    class _ServiceTokenMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request: StarletteRequest, call_next):
            if request.url.path in exempt:
                return await call_next(request)
            if request.headers.get(SERVICE_TOKEN_HEADER) != token:
                return JSONResponse(
                    status_code=401,
                    content={"detail": "missing or invalid service token"})
            return await call_next(request)

    app.add_middleware(_ServiceTokenMiddleware)
