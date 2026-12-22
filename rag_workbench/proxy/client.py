"""The control plane's clients for the two services.

The control plane owns the browser-facing contract and the document table; the
split and ingest planes own their work. Every call from here answers one of two
ways: a parsed body, or a `ServiceError` that names the service and says what
went wrong. A caller never sees a bare `httpx` exception, because the route layer
has to turn one into a status code and a sentence, and "TimeoutException" tells a
user nothing.

The service token is not authentication. All three processes are expected to run
on one host behind one operator; `SERVICE_TOKEN` makes a stray request from
another loopback client fail loudly, and an empty value is allowed for a purely
local deployment. Treat it as a guard rail, not a boundary.
"""
from __future__ import annotations

import logging
from typing import Any

import httpx

from rag_workbench.config import settings

logger = logging.getLogger(__name__)


class ServiceError(RuntimeError):
    """A service call that did not produce a body.

    `status` is the HTTP status the service answered with, or `None` when there
    was no answer at all (refused, timed out). A caller that needs to tell "down"
    from "said no" tests for `None`.
    """

    def __init__(self, message: str, *, status: int | None = None,
                 service: str = "", detail: Any = None):
        super().__init__(message)
        self.status = status
        self.service = service
        self.detail = detail


def _derived_name(base_url: str) -> str:
    """A name good enough for an error message when none was given."""
    host = base_url.split("://", 1)[-1].split("/", 1)[0]
    return host or base_url


def _message_from_body(response: httpx.Response) -> str:
    """The service's own `detail`, else its status line."""
    try:
        body = response.json()
    except ValueError:
        return response.text.strip()[:300] or response.reason_phrase
    if isinstance(body, dict):
        detail = body.get("detail") or body.get("error")
        if isinstance(detail, str) and detail:
            return detail
    return str(body)[:300]


class ServiceClient:
    """One service's `/v1` surface, with every failure made readable."""

    def __init__(self, *, base_url: str, token: str = "", timeout: float = 1800,
                 name: str = "",
                 transport: httpx.BaseTransport | None = None):
        self.base_url = base_url.rstrip("/")
        self.token = token
        # A whole `Timeout` is kept as given (a health probe wants connect
        # bounded too); a number keeps the per-phase default from `_client`.
        self.timeout = (timeout if isinstance(timeout, httpx.Timeout)
                        else float(timeout))
        self.name = name or _derived_name(base_url)
        self._transport = transport

    def _client(self) -> httpx.Client:
        # A whole `Timeout` replaces every phase (a health probe must bound
        # connect too, and a 15s connect against a black-holed address is not
        # what a 3s probe asked for). A float keeps the old per-phase shape.
        timeout = (self.timeout if isinstance(self.timeout, httpx.Timeout)
                   else httpx.Timeout(self.timeout, connect=15))
        return httpx.Client(
            base_url=self.base_url,
            timeout=timeout,
            headers={"X-Service-Token": self.token},
            transport=self._transport,
        )

    def request(self, method: str, path: str, **kwargs) -> dict:
        """Call the service; return its JSON body or raise `ServiceError`."""
        try:
            with self._client() as client:
                response = client.request(method, path, **kwargs)
        except httpx.TimeoutException as exc:
            # `timeout` may be a whole `httpx.Timeout`, which has no numeric
            # format; describing the exception is enough either way.
            raise ServiceError(f"{self.name} timed out: {exc}",
                               service=self.name) from exc
        except httpx.HTTPError as exc:
            raise ServiceError(f"{self.name} unreachable: {exc}",
                               service=self.name) from exc

        if response.status_code >= 400:
            detail = _message_from_body(response)
            raise ServiceError(f"{self.name} answered {response.status_code}: {detail}",
                               status=response.status_code, service=self.name,
                               detail=detail)
        if not response.content:
            return {}
        try:
            return response.json()
        except ValueError as exc:
            raise ServiceError(f"{self.name} returned a non-JSON body",
                               status=response.status_code,
                               service=self.name) from exc

    def healthy(self) -> bool:
        """Whether the service answers its liveness probe right now."""
        try:
            self.request("GET", "/v1/healthz")
            return True
        except ServiceError as exc:
            logger.info("Service health check failed service=%s error=%s",
                        self.name, exc)
            return False


def split_client() -> ServiceClient:
    return ServiceClient(base_url=settings.split_service_url,
                         token=settings.service_token,
                         timeout=settings.service_call_timeout,
                         name="rag-split")


def ingest_client() -> ServiceClient:
    return ServiceClient(base_url=settings.ingest_service_url,
                         token=settings.service_token,
                         timeout=settings.service_call_timeout,
                         name="rag-ingest")


def control_client() -> ServiceClient:
    """The two services' client back to the control plane.

    Only the internal callbacks use it. The timeout is short: a callback is a
    notification, and blocking a finished split on an unreachable control plane
    would be worse than losing one update.
    """
    return ServiceClient(base_url=settings.control_service_url,
                         token=settings.service_token, timeout=30,
                         name="rag-workbench")
