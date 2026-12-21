"""`rag-ingest`: the ingest plane as its own process.

This is the process that owns the LightRAG engines and the connections to
Milvus, Neo4j and MinIO. The control plane no longer constructs any of them, so
a chat request or a page render cannot be blocked by a storage outage it does
not need, and an engine's working directory has exactly one owner.

Its ledger is `INGEST_LEDGER` (`data/ingest.sqlite3`). It writes no document
rows: the control plane owns those and this process reports back to it.
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from rag_workbench.config import settings
from rag_workbench.core import ledger
from rag_workbench.ingest_plane import jobs
from rag_workbench.ingest_plane.routes import router
from rag_workbench.logging_config import configure_logging
from rag_workbench.proxy.client import ServiceError
from rag_workbench.strategies import register_builtin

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
    from rag_workbench.strategies.engine_cache import shutdown_cache
    shutdown_cache()


app = FastAPI(title="rag-ingest", version=APP_VERSION, lifespan=lifespan)


@app.exception_handler(ServiceError)
async def service_error(_request: Request, exc: ServiceError) -> JSONResponse:
    return JSONResponse(status_code=502, content={"detail": str(exc)})


app.include_router(router)


def recover_orphans() -> list[str]:
    """Fail jobs this process's predecessor left running (test seam)."""
    return jobs.recover_orphans()


def main() -> None:
    import uvicorn
    uvicorn.run("rag_workbench.apps.ingest_app:app", host="127.0.0.1", port=8102,
                log_config=None)


if __name__ == "__main__":
    main()
