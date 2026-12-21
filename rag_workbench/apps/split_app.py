"""`rag-split`: the split plane as its own process.

No storage client is ever constructed here. That is the point of the split: an
operator can upload documents, inspect and download the slices, and fix a
chunking setting while Milvus, Neo4j and the storage gateway are all down.

Its ledger is `SPLIT_LEDGER` (`data/split.sqlite3`). The control plane keeps the
`documents` row and this process reports back to it; nothing else is shared.
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from rag_workbench.logging_config import configure_logging
from rag_workbench.config import settings
from rag_workbench.core import ledger
from rag_workbench.proxy.client import ServiceError
from rag_workbench.split_plane import jobs
from rag_workbench.split_plane.routes import router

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
    yield
    jobs.shutdown()


app = FastAPI(title="rag-split", version=APP_VERSION, lifespan=lifespan)


@app.exception_handler(ServiceError)
async def service_error(_request: Request, exc: ServiceError) -> JSONResponse:
    """A control plane that cannot be reached is a 502, not a stack trace."""
    return JSONResponse(status_code=502, content={"detail": str(exc)})


app.include_router(router)


def recover_orphans() -> list[str]:
    """Fail jobs this process's predecessor left running (test seam)."""
    return jobs.recover_orphans()


def main() -> None:
    import uvicorn
    uvicorn.run("rag_workbench.apps.split_app:app", host="127.0.0.1", port=8101,
                log_config=None)


if __name__ == "__main__":
    main()
