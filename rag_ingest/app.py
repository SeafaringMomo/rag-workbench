"""`rag-ingest`: the ingest plane as its own process.

This is the process that owns the LightRAG engines and the connections to
Milvus, Neo4j and MinIO. The control plane no longer constructs any of them, so
a chat request or a page render cannot be blocked by a storage outage it does
not need, and an engine's working directory has exactly one owner.

Its ledger is `INGEST_LEDGER` (`data/ingest.sqlite3`), and it owns both of the
groups the ingest page edits (`ingest` and `ingest-model`), so the page is usable
while the control plane is down. The documents it writes get a row here too --
that is what keeps a written document off its pick list and lets the model
consistency check read the embedding model it was indexed with.
"""
from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from rag_core.config import settings
from rag_core import ledger, paths
from rag_ingest import jobs
from rag_ingest.routes import router
from rag_core.logging_config import configure_logging
from rag_core.proxy.client import ServiceError
from rag_core.webui import install_cors, install_service_token, register_spa
from rag_ingest.strategies import register_builtin

logger = logging.getLogger(__name__)

APP_VERSION = "0.1.0"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    configure_logging()
    ledger.configure(settings.ingest_ledger_path)
    ledger.init_db()
    register_builtin()
    jobs.recover_orphans()
    yield
    jobs.shutdown()
    from rag_ingest.strategies.engine_cache import shutdown_cache
    shutdown_cache()


app = FastAPI(title="rag-ingest", version=APP_VERSION, lifespan=lifespan)

# The browser loads this page from the base UI's origin and calls this service
# cross-origin, so only that origin needs allowing. Empty list → no middleware.
install_cors(app, settings.webui_base_origin_list)
# With `SERVICE_TOKEN` set, only a caller carrying it is served (health
# checks stay open so a probe can tell "refused" from "not running").
install_service_token(app, settings.service_token)


@app.exception_handler(ServiceError)
async def service_error(_request: Request, exc: ServiceError) -> JSONResponse:
    return JSONResponse(status_code=502, content={"detail": str(exc)})


app.include_router(router)

# This service's own page, told to call this service (`window.__API_BASE__`),
# not the base origin it appears to be loaded from inside the sandbox. Both are
# resolved per request, so a build added after startup is served and a test can
# point them at a temp build and URL.
register_spa(app, dist=lambda: paths.WEBUI_INGEST_DIST,
             api_base=lambda: settings.ingest_public_url,
             app_name="ingest", api_prefixes=("/v1/",))


def recover_orphans() -> list[str]:
    """Fail jobs this process's predecessor left running (test seam)."""
    return jobs.recover_orphans()


def bind_host() -> str:
    """Where this service listens: `INGEST_HOST`, else the loopback.

    Deliberately *not* `HOST`, for the same reason as `rag_split.app`: this
    service's SPA is loaded by the base shell but calls this process directly,
    while the control plane reaches it at `INGEST_SERVICE_URL` (the loopback).
    Following `HOST` split those two addresses and made a running service
    answer "unreachable". A LAN deployment sets `INGEST_HOST=0.0.0.0` and opens
    the port itself.
    """
    return os.getenv("INGEST_HOST", "").strip() or "127.0.0.1"


def main() -> None:
    import uvicorn
    uvicorn.run("rag_ingest.app:app", host=bind_host(), port=8102, log_config=None)


if __name__ == "__main__":
    main()
