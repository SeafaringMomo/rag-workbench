"""`rag-split`: the split plane as its own process.

No storage client is ever constructed here. That is the point of the split: an
operator can upload documents, inspect and download the slices, and fix a
chunking setting while Milvus, Neo4j and the storage gateway are all down.

Its ledger is `SPLIT_LEDGER` (`data/split.sqlite3`), and the settings the split
page edits live in it too. The control plane is told how a document ended up
when it happens to be running, but this service never depends on that: the
split page calls it directly.
"""
from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from rag_core.logging_config import configure_logging
from rag_core.config import settings
from rag_core import ledger, paths
from rag_core.proxy.client import ServiceError
from rag_core.webui import install_cors, install_service_token, register_spa
from rag_split import conversions, jobs
from rag_split.conversions_routes import router as conversions_router
from rag_split.routes import router

logger = logging.getLogger(__name__)

APP_VERSION = "0.1.0"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    configure_logging()
    ledger.configure(settings.split_ledger_path)
    ledger.init_db()
    # A previous process may have been killed mid-split; its rows would otherwise
    # claim work is in progress for the life of this one.
    jobs.recover_orphans()
    conversions.recover_stale_conversions()
    yield
    jobs.shutdown()
    conversions.shutdown()


app = FastAPI(title="rag-split", version=APP_VERSION, lifespan=lifespan)

# The browser loads this page from the base UI's origin and calls this service
# cross-origin, so only that origin needs allowing. Empty list → no middleware.
install_cors(app, settings.webui_base_origin_list)
# With `SERVICE_TOKEN` set, only a caller carrying it is served (health
# checks stay open so a probe can tell "refused" from "not running").
install_service_token(app, settings.service_token)


@app.exception_handler(ServiceError)
async def service_error(_request: Request, exc: ServiceError) -> JSONResponse:
    """A control plane that cannot be reached is a 502, not a stack trace."""
    return JSONResponse(status_code=502, content={"detail": str(exc)})


app.include_router(router)
# Conversions are parsing work, so they belong to the plane that parses; the
# split page already calls this service directly.
app.include_router(conversions_router)

# This service's own page, told to call this service (`window.__API_BASE__`),
# not the base origin it appears to be loaded from inside the sandbox. Both are
# resolved per request, so a build added after startup is served and a test can
# point them at a temp build and URL.
register_spa(app, dist=lambda: paths.WEBUI_SPLIT_DIST,
             api_base=lambda: settings.split_public_url,
             app_name="split", api_prefixes=("/v1/",))


def recover_orphans() -> list[str]:
    """Fail jobs this process's predecessor left running (test seam)."""
    return jobs.recover_orphans()


def bind_host() -> str:
    """Where this service listens: `SPLIT_HOST`, else the loopback.

    Deliberately *not* `HOST`. `HOST` is the control plane's public address, and
    a browser has to reach this service directly (its SPA is loaded by the base
    shell but calls this process, see `window.__API_BASE__`). Making this
    service follow `HOST` put it on the LAN address while the control plane kept
    calling `127.0.0.1` (`SPLIT_SERVICE_URL`), so both the job list and the
    micro-app answered "unreachable" while the process was running.

    `127.0.0.1` is the safe default: a deployment that reaches the page from
    another machine sets `SPLIT_HOST=0.0.0.0` and opens the port, which keeps
    the exposure a deliberate act with a firewall rule behind it.
    """
    return os.getenv("SPLIT_HOST", "").strip() or "127.0.0.1"


def main() -> None:
    import uvicorn
    uvicorn.run("rag_split.app:app", host=bind_host(), port=8101, log_config=None)


if __name__ == "__main__":
    main()
