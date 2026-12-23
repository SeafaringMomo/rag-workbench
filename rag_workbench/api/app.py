"""FastAPI application: assembly only.

Route behaviour lives in `rag_workbench.api.routes.*`; shared singletons (the
health cache, the logger) in `rag_workbench.api.runtime`. This module mounts
them, installs the request-id middleware and serves the static UI.

Conversions and splitting are `rag-split`'s now, and their routes are at `/v1`
on that service; this process no longer mounts them.
"""
from __future__ import annotations

import logging
import os
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from rag_workbench.api import runtime
from rag_workbench.api.routes import (chat, documents, graph,
                                      ingest, internal, jobs,
                                      services, settings as settings_routes,
                                      system, usage)
from rag_core.paths import WEBUI_DIST

logger = logging.getLogger("rag-workbench")

APP_VERSION = runtime.APP_VERSION


@asynccontextmanager
async def lifespan(_app: FastAPI):
    from rag_workbench import strategies
    from rag_workbench.api.services import service_control
    from rag_core.config import settings

    strategies.register_builtin()
    runtime.startup()
    # The services are child processes of this one, so a failure to start them
    # is logged and the control plane still serves: without it there is no way
    # to reach the button that would fix them.
    try:
        if settings.auto_start_services:
            service_control().autostart()
    except Exception:
        logger.exception("could not start the services")
    yield
    try:
        service_control().shutdown()
    except Exception:
        logger.exception("could not stop the services")
    runtime.shutdown()


app = FastAPI(title="RAG Model Workbench", version=APP_VERSION, lifespan=lifespan)


@app.middleware("http")
async def request_log(request: Request, call_next):
    request_id = uuid.uuid4().hex[:12]
    started = time.monotonic()
    try:
        response = await call_next(request)
        logger.info("request_id=%s method=%s path=%s status=%d latency_ms=%d",
                    request_id, request.method, request.url.path, response.status_code,
                    int((time.monotonic() - started) * 1000))
        response.headers["X-Request-ID"] = request_id
        return response
    except Exception:
        logger.exception("request_id=%s method=%s path=%s failed",
                         request_id, request.method, request.url.path)
        raise


@app.get("/")
async def home():
    """Serve the built React UI, or explain how to build it."""
    index = WEBUI_DIST / "index.html"
    if index.is_file():
        return FileResponse(index)
    return JSONResponse(
        status_code=503,
        content={"detail": "The Web UI has not been built. Run "
                           "`npm ci && npm run build` in webui/ and restart."})


app.include_router(system.router)
app.include_router(internal.router)
app.include_router(chat.router)
app.include_router(documents.router)
app.include_router(graph.router)
app.include_router(jobs.router)
app.include_router(ingest.router)
app.include_router(settings_routes.router)
app.include_router(usage.router)
app.include_router(services.router)


def _mount_webui() -> None:
    """Mount the React build's static assets when it has been built.

    Vite emits `assets/` next to `index.html`. The asset mount is always
    registered (with `check_dir=False`) so a build made after the server
    started is picked up on the next reload rather than requiring an import
    order change; the fallback route below then serves `index.html` for the
    client-side routes.
    """
    if (WEBUI_DIST / "index.html").is_file():
        logger.info("Web UI: serving the React build from %s", WEBUI_DIST)
    else:
        logger.warning(
            "Web UI: no React build at %s; `/` answers 503 until "
            "`npm ci && npm run build` has been run in webui/.",
            WEBUI_DIST)


_mount_webui()
app.mount("/assets", StaticFiles(directory=str(WEBUI_DIST / "assets"),
                                 check_dir=False), name="webui-assets")


@app.get("/{path:path}")
async def spa_fallback(path: str):
    """Serve the React shell for client-side routes (`/split`, `/settings/qa`).

    Registered after every API router, so only otherwise-unmatched paths reach
    it. `api/` is excluded explicitly: a typo there must stay a 404 rather than
    return HTML that the client would try to parse as JSON.
    """
    if path.startswith("api/"):
        raise HTTPException(404, "Not found")
    index = WEBUI_DIST / "index.html"
    if not index.is_file():
        raise HTTPException(503, "The Web UI has not been built")
    return FileResponse(index)


def main() -> None:
    """Serve the workbench; host/port come from HOST / PORT in `.env`."""
    import uvicorn

    uvicorn.run("rag_workbench.api.app:app", host=os.getenv("HOST", "127.0.0.1"),
                port=int(os.getenv("PORT", "8000")), reload=False)


if __name__ == "__main__":
    main()
