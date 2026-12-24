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

from fastapi import FastAPI, Request

from rag_workbench.api import runtime
from rag_workbench.api.routes import chat, graph, jobs, services, system, usage
from rag_core import paths
from rag_core.config import settings
from rag_core.webui import install_cors, register_spa

logger = logging.getLogger("rag-workbench")

APP_VERSION = runtime.APP_VERSION


@asynccontextmanager
async def lifespan(_app: FastAPI):
    from rag_workbench.api.services import service_control
    from rag_core.config import settings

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

# The base UI is same-origin with this process, so the middleware is only
# relevant to a caller that reaches it from elsewhere; installed with the same
# setting as the two services so all three answer the same origin.
install_cors(app, settings.webui_base_origin_list)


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


app.include_router(system.router)
app.include_router(chat.router)
app.include_router(graph.router)
app.include_router(jobs.router)
app.include_router(usage.router)
app.include_router(services.router)

# The base UI is same-origin with itself, so an empty API base is what its page
# needs (`window.__API_BASE__ = ""` means "this origin"). Registered last, after
# every API router, so only otherwise-unmatched paths reach the fallback, which
# leaves `/api/*` a JSON 404. The build is resolved per request: a UI built
# after startup is served without a restart.
register_spa(app, dist=lambda: paths.WEBUI_BASE_DIST, api_base="",
             app_name="base", api_prefixes=("/api/",), root_in_schema=True)


def main() -> None:
    """Serve the workbench; host/port come from HOST / PORT in `.env`."""
    import uvicorn

    uvicorn.run("rag_workbench.api.app:app", host=os.getenv("HOST", "127.0.0.1"),
                port=int(os.getenv("PORT", "8000")), reload=False)


if __name__ == "__main__":
    main()
