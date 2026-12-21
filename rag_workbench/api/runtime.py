"""Process-wide state shared by the route modules.

The application object and the routers both need a handful of singletons: the
conversion worker pool, the health cache, the logger, and the two startup and
shutdown hooks. They live here rather than in `app.py` so a router module can
import them without importing the application (which would be a cycle).
"""
from __future__ import annotations

import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor

from rag_workbench import runtime
from rag_workbench.config import settings
from rag_workbench.core.usage_store import init_db, list_conversions, update_conversion
from rag_workbench.logging_config import configure_logging
from rag_workbench.proxy.dispatch import ingest_is_remote
from rag_workbench.services import lightrag_engine
from rag_workbench.services.conversions import run_conversion

configure_logging()
logger = logging.getLogger("rag-workbench")

APP_VERSION = "v0.1.0"

# Health probes touch both storage backends; caching keeps a dashboard polling
# `/api/health` from opening a connection per request.
health_cache: dict = {"time": 0.0, "value": None}
health_lock = threading.Lock()

# Conversions are parsed on a bounded pool instead of Starlette BackgroundTasks:
# a batch of 20 PDFs would otherwise all hit MinerU at once and sit in its queue,
# and in-flight work would be lost between requests on reload.
conversion_pool = ThreadPoolExecutor(max_workers=max(1, settings.conversion_workers),
                                     thread_name_prefix="convert")


def submit_conversion(conversion_id: str, path: str, filename: str, payload: bytes,
                      content_type: str) -> None:
    """Queue a conversion and remove its temp file whatever the outcome."""
    def job():
        try:
            run_conversion(conversion_id, path, filename, payload, content_type)
        except Exception:
            logger.exception("Conversion task failed conversion_id=%s", conversion_id)
        finally:
            if os.path.exists(path):
                os.unlink(path)
    conversion_pool.submit(job)


def recover_stale_conversions() -> None:
    """Mark conversions interrupted by a restart as failed so they can be retried.

    Conversion jobs live in an in-process pool; whatever was in flight when the
    process died will never finish, and a record stuck at `processing` blocks
    both retry and the stale-job guard in `index_conversion`.
    """
    stale = [c for c in list_conversions(limit=500) if c["status"] in {"processing", "indexing"}]
    for conversion in stale:
        if conversion["status"] == "indexing" and conversion.get("json_key"):
            # Artifacts already exist; only the vector write was cut off, so a
            # re-index is enough and re-parsing would be wasted work.
            update_conversion(conversion["id"], status="converted", stage="index_failed",
                              message="服务重启，入库中断，可重新入库",
                              error="服务重启，入库未完成")
        else:
            update_conversion(conversion["id"], status="failed", stage="failed",
                              message="服务重启，转换中断，可重试", error="服务重启，任务未完成")
    if stale:
        logger.warning("Recovered %d interrupted conversions", len(stale))


def startup() -> None:
    init_db()
    os.makedirs(settings.upload_dir, exist_ok=True)
    os.makedirs(settings.staging_dir, exist_ok=True)
    recover_stale_conversions()
    # A callback can be lost; settle documents this process believes are in
    # flight before serving the page that shows them.
    from rag_workbench.core import reconcile
    reconcile.reconcile()


def shutdown() -> None:
    conversion_pool.shutdown(wait=False, cancel_futures=True)
    # Only a process that owns engines may close them. In the three-process
    # deployment this one owns none, and `rag-ingest` holds the connections;
    # shutting down here would close another process's engines by name, which
    # does nothing, and hiding that behind "harmless" makes the next reader
    # think this process still has them.
    if not ingest_is_remote():
        from rag_workbench.ingest_plane import ingest
        ingest.shutdown_pool()
        lightrag_engine.shutdown_engine()
    # Store calls go through one short-lived httpx client per request
    # (`adapters/store/client.py`), so there is no pooled session to close.
    runtime.reset()
