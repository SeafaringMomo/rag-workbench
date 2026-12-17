"""HTTP client for the rag-store `/v1` surface.

One place that knows the transport concerns, so the four adapters above it only
deal with request shapes:

* the bearer header and the 401 → refresh → retry-once cycle;
* a TLS trust anchor (`RAG_STORE_CA_CERT`) passed as `verify`, rather than
  `SSL_CERT_FILE`, which is process-global and would also change how the
  workbench reaches the model provider;
* the gateway's error envelope (`{"error", "message", "detail"}`) mapped to
  `UpstreamError`, keeping `status` and `detail` so a caller can act on a 413's
  `presign_endpoint` or tell a 404 from a failure;
* `x-request-id` passthrough, so a workbench log line and a gateway audit row
  name the same call.
"""
from __future__ import annotations

import logging
from typing import Callable

import httpx

from rag_workbench.adapters.store.token_store import StoreReconnectNeeded
from rag_workbench.ports.errors import UpstreamError

logger = logging.getLogger(__name__)


def _ssl_verify(verify: str | bool):
    """A CA path becomes a context; httpx deprecated passing the path itself.

    Doing it here, once per client, also means the file is read once rather
    than per request.
    """
    if not verify:
        return False
    if verify is True:
        return True
    import ssl

    return ssl.create_default_context(cafile=str(verify))


class StoreClient:
    """A thin, synchronous `/v1` client.

    `token_provider` is either a callable returning an access token, or an
    object with `access_token()` and optionally `invalidate()`. The object form
    is what lets a 401 invalidate the cached token instead of retrying with the
    same rejected value.
    """

    def __init__(self, base_url: str, token_provider, *,
                 verify: str | bool = True, timeout: float = 30.0,
                 transport: httpx.BaseTransport | None = None):
        self._base_url = base_url.rstrip("/")
        self._token_provider = token_provider
        self._verify = _ssl_verify(verify)
        self._timeout = timeout
        self._transport = transport

    # ------------------------------------------------------------- transport
    def _http(self) -> httpx.Client:
        return httpx.Client(base_url=self._base_url, verify=self._verify,
                            timeout=self._timeout, transport=self._transport)

    def _token(self) -> str:
        source = self._token_provider
        try:
            if callable(source):
                return source()
            return source.access_token()
        except StoreReconnectNeeded as exc:
            # Not an outage: the gateway may be perfectly healthy and simply has
            # nobody authorized *this process* yet. Keep them distinguishable.
            raise UpstreamError(str(exc), status=401) from exc

    def _headers(self, extra: dict | None = None) -> dict:
        headers = {"Authorization": f"Bearer {self._token()}"}
        if extra:
            headers.update({k: v for k, v in extra.items() if v is not None})
        return headers

    # ---------------------------------------------------------------- public
    def request(self, method: str, path: str, *, json: dict | None = None,
                params: dict | None = None,
                headers: dict | None = None) -> dict:
        """One call, with one refresh-and-retry if the token was rejected."""
        return self.request_with_headers(method, path, json=json, params=params,
                                         headers=headers)[0]

    def request_with_headers(self, method: str, path: str, *,
                             json: dict | None = None,
                             params: dict | None = None,
                             headers: dict | None = None) -> tuple[dict, dict]:
        """`(body, response headers)`.

        A `HEAD` has no body by definition -- its answers (size, etag, type) are
        headers -- so the caller needs them rather than a decoded `{}`.
        """
        for attempt in (1, 2):
            with self._http() as client:
                response = client.request(method, path, json=json, params=params,
                                          headers=self._headers(headers))
            if response.status_code == 401 and attempt == 1:
                self._invalidate_token()
                continue
            return self._decode(response), dict(response.headers)
        raise UpstreamError("unreachable")  # pragma: no cover

    def health(self) -> dict:
        return self.request("GET", "/v1/health")

    def me(self) -> dict:
        """The caller's own identity and grants (`/v1/me`)."""
        return self.request("GET", "/v1/me")

    # ------------------------------------------------------------- internal
    def _invalidate_token(self) -> None:
        source = self._token_provider
        invalidate = getattr(source, "invalidate", None)
        if callable(invalidate):
            invalidate()

    def _decode(self, response: httpx.Response) -> dict:
        if response.status_code < 400:
            if not response.content:
                return {}
            try:
                return response.json()
            except ValueError as exc:
                raise UpstreamError(
                    f"store returned a non-JSON body for {response.request.url}",
                    status=response.status_code) from exc

        body: dict = {}
        try:
            body = response.json()
        except ValueError:
            body = {}
        error = str(body.get("error") or f"http_{response.status_code}")
        message = str(body.get("message") or response.text[:200])
        detail = body.get("detail")
        detail_dict = detail if isinstance(detail, dict) else {"detail": detail}
        if response.status_code == 429:
            retry_after = response.headers.get("Retry-After", "")
            message = f"{message} (retry after {retry_after or '?'}s)"
        raise UpstreamError(f"{error}: {message}", status=response.status_code,
                            detail=detail_dict)


def client_from_settings(token_store=None) -> StoreClient:
    """The client wired to the configured gateway and CA."""
    from rag_workbench.config import settings

    provider = token_store if token_store is not None else _dev_token_provider()
    return StoreClient(base_url=settings.gateway_base_url, token_provider=provider,
                       verify=settings.rag_store_ca_cert or True)


def _dev_token_provider():
    from rag_workbench.config import settings

    def provide() -> str:
        return settings.gateway_dev_token

    return provide
