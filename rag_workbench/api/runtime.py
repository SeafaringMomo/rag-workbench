"""Process-wide state shared by the route modules.

The application object and the routers both need a handful of singletons: the
health cache, the logger, and the two startup and shutdown hooks. They live here
rather than in `app.py` so a router module can import them without importing the
application (which would be a cycle).

The conversion pool is not here any more: conversions run in `rag-split`, which
owns its own pool (in the `rag-split` service).
"""
from __future__ import annotations

import logging
import os
import threading

from rag_storage import runtime
from rag_core.config import settings
from rag_core.usage_store import init_db
from rag_core.logging_config import configure_logging

configure_logging()
logger = logging.getLogger("rag-workbench")

APP_VERSION = "v0.1.0"

# Health probes touch both storage backends; caching keeps a dashboard polling
# `/api/health` from opening a connection per request.
health_cache: dict = {"time": 0.0, "value": None}
health_lock = threading.Lock()


def startup() -> None:
    init_db()
    os.makedirs(settings.upload_dir, exist_ok=True)
    os.makedirs(settings.staging_dir, exist_ok=True)
    # No reconciliation here: the services report a document's outcome and the
    # `/internal` callback is retired, so there is no in-flight row this process
    # could settle. A document's state is read back from the service's own job,
    # not repaired from a callback that may have been lost.


def shutdown() -> None:
    # This process owns no LightRAG engines: `rag-ingest` holds them, and its
    # own lifespan closes them. Closing "by name" here would either do nothing
    # or close a different process's working directory, which is exactly the
    # conflict `SharedNamespaceBackingConflictError` exists to prevent.
    #
    # Store calls go through one short-lived httpx client per request
    # (`adapters/store/client.py`), so there is no pooled session to close.
    runtime.reset()
