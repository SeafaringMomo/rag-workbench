"""Where a request runs: in this process or in the plane's own service.

One switch per plane, and one place that reads it. The block runs inside the
control plane and proxies to `rag-split`/`rag-ingest`; with the switch off it
calls the same functions here, which is how the suite runs without two servers
and how a single-process deployment still works.

Every helper raises `ServiceError`, so a route has one failure type to turn into
a status code whether the work ran here or over HTTP.
"""
from __future__ import annotations

from typing import Any, Callable

from rag_workbench.config import settings
from rag_workbench.proxy.client import ServiceError, ingest_client, split_client

REMOTE = "remote"


def split_is_remote() -> bool:
    return (settings.split_service_mode or "").strip().lower() == REMOTE


def ingest_is_remote() -> bool:
    return (settings.ingest_service_mode or "").strip().lower() == REMOTE


def either_on(method: str, path: str, *, local: Callable[[], Any],
              client: Callable[[], Any], **request) -> Any:
    """Call the service when the plane is remote, else the local function.

    A local failure is wrapped in `ServiceError` so a route does not need two
    exception handlers for the same problem.
    """
    if client is not None:
        return client().request(method, path, **request)
    try:
        return local()
    except ServiceError:
        raise
    except Exception as exc:
        raise ServiceError(str(exc)) from exc


def split_call(method: str, path: str, *, local: Callable[[], Any],
               **request) -> Any:
    return either_on(method, path, local=local,
                     client=split_client if split_is_remote() else None,
                     **request)


def ingest_call(method: str, path: str, *, local: Callable[[], Any],
                **request) -> Any:
    return either_on(method, path, local=local,
                     client=ingest_client if ingest_is_remote() else None,
                     **request)
