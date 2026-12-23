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
from rag_core import ledger
from rag_core.proxy.client import ServiceError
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


@app.exception_handler(ServiceError)
async def service_error(_request: Request, exc: ServiceError) -> JSONResponse:
    """A control plane that cannot be reached is a 502, not a stack trace."""
    return JSONResponse(status_code=502, content={"detail": str(exc)})


app.include_router(router)
# Conversions are parsing work, so they belong to the plane that parses; the
# split page already calls this service directly.
app.include_router(conversions_router)


def recover_orphans() -> list[str]:
    """Fail jobs this process's predecessor left running (test seam)."""
    return jobs.recover_orphans()


def main() -> None:
    import uvicorn
    # `SPLIT_HOST` lets an operator bind the split service apart from the
    # control plane's `HOST`; unset, it follows the same address.
    host = os.getenv("SPLIT_HOST") or os.getenv("HOST", "127.0.0.1")
    uvicorn.run("rag_split.app:app", host=host, port=8101, log_config=None)


if __name__ == "__main__":
    main()
