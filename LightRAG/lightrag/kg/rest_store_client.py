"""A self-contained HTTP client for rag-store's `/v1` surface.

This module lives inside the vendored LightRAG tree, so it must not import
anything from the workbench: the tree is packaged and published on its own.
Everything here is `httpx` plus the standard library.

Only what LightRAG's storages need is implemented:

* a bearer token from a caller-supplied callable -- refresh and persistence
  belong to the application (which keeps a 0600 token file), so a 401
  invokes the caller's `refresh` once and retries with its answer;
* a TLS trust anchor passed as a `verify` path, turned into an
  `ssl.SSLContext` here because httpx deprecated passing the path itself;
* the gateway's error envelope (`{"error", "message", "detail"}`) mapped to
  `RestStoreError`, keeping `status` and `detail` so a caller can tell a 404
  from a failure;
* the audit headers the platform injects (`X-Rag-Doc-Id`, `X-Rag-Job-Id`,
  `X-Rag-Trace`), attached to every request so rag-store's audit table can be
  filtered by document.
"""
from __future__ import annotations

import logging
import ssl
from typing import Callable

import httpx

logger = logging.getLogger(__name__)

HEADER_DOC_ID = "X-Rag-Doc-Id"
HEADER_JOB_ID = "X-Rag-Job-Id"
HEADER_TRACE = "X-Rag-Trace"

# A `HEAD` has no body; these statuses carry no JSON either.
_EMPTY_STATUSES = {204, 205, 304}


class RestStoreError(RuntimeError):
    """A `/v1` call that did not succeed, with the gateway's own answer."""

    def __init__(self, status: int, message: str, detail=None,
                 error: str = "", path: str = ""):
        self.status = status
        self.message = message
        self.detail = detail
        self.error = error
        self.path = path
        label = f"{status} {error}".strip()
        super().__init__(f"{label}: {message}" if message else label)


def ssl_verify(verify: str | bool | ssl.SSLContext):
    """A CA path becomes a context; httpx deprecated passing the path itself.

    An empty string is the deployed default (`RAG_STORE_CA_CERT=`), and it must
    mean "trust the usual roots", never "verify nothing". Disabling
    verification is a choice a caller makes by passing `False` explicitly.
    """
    if isinstance(verify, ssl.SSLContext):
        return verify
    if verify is False or verify is None:
        return False
    if verify is True:
        return True
    if not str(verify).strip():
        return True
    return ssl.create_default_context(cafile=str(verify))


class RestStoreClient:
    """One call per method, with a single refresh-and-retry on a rejected token."""

    def __init__(self, base_url: str, token_provider: Callable[[], str], *,
                 refresh: Callable[[], str] | None = None,
                 verify: str | bool | ssl.SSLContext = True,
                 timeout: float = 30.0,
                 transport: httpx.BaseTransport | None = None,
                 audit_headers: dict[str, str] | None = None):
        self._base_url = base_url.rstrip("/")
        self._token_provider = token_provider
        self._refresh = refresh
        self._verify_source = verify
        self._verify = None
        self._timeout = timeout
        self._transport = transport
        self._audit_headers = dict(audit_headers or {})

    # ------------------------------------------------------------- transport
    def _http(self) -> httpx.Client:
        """A client per call.

        Building the trust context here rather than in `__init__` keeps a bad
        `RAG_STORE_CA_CERT` an error at the first call instead of an import- or
        construction-time crash, and reads the file once per client.
        """
        if self._verify is None:
            self._verify = ssl_verify(self._verify_source)
        return httpx.Client(base_url=self._base_url, verify=self._verify,
                            timeout=self._timeout, transport=self._transport)

    def _headers(self, token: str | None = None,
                 extra: dict | None = None) -> dict[str, str]:
        """Bearer plus audit headers, overridable per request.

        `token` lets the one retry carry the token `refresh` returned without
        the provider having to have been mutated. `extra` is where a caller
        names the document or job for THIS request; audit headers given at
        construction still apply to every call.
        """
        headers = {"Authorization": f"Bearer {token or self._token_provider()}"}
        headers.update({k: v for k, v in self._audit_headers.items() if v})
        if extra:
            headers.update({k: v for k, v in extra.items() if v is not None})
        return headers

    # ---------------------------------------------------------------- public
    def get(self, path: str, **kw) -> dict:
        return self.request("GET", path, **kw)

    def post(self, path: str, **kw) -> dict:
        return self.request("POST", path, **kw)

    def put(self, path: str, **kw) -> dict:
        return self.request("PUT", path, **kw)

    def delete(self, path: str, **kw) -> dict:
        return self.request("DELETE", path, **kw)

    def request(self, method: str, path: str, *, json: dict | None = None,
                params: dict | None = None,
                headers: dict | None = None) -> dict:
        token: str | None = None
        for attempt in (1, 2):
            with self._http() as client:
                response = client.request(method, path, json=json, params=params,
                                          headers=self._headers(token, headers))
            if response.status_code == 401 and attempt == 1 and self._refresh:
                # The caller's refresh returns the token to use next, and the
                # retry carries exactly that value: a refresh that works by
                # itself (no provider mutation) is within the contract. A raise
                # from it means re-authorization is needed, which is not an
                # outage and must reach the caller as itself.
                token = self._refresh() or None
                continue
            return self._decode(response, path)
        raise RestStoreError(401, "authentication failed after refresh",  # pragma: no cover
                             path=path)

    # ------------------------------------------------------------- internal
    @staticmethod
    def _decode(response: httpx.Response, path: str) -> dict:
        if response.status_code >= 400:
            error, message, detail = "", response.text, None
            try:
                body = response.json()
            except ValueError:
                body = None
            if isinstance(body, dict):
                error = str(body.get("error") or "")
                message = str(body.get("message") or message or "")
                detail = body.get("detail")
            raise RestStoreError(response.status_code, message, detail=detail,
                                 error=error, path=path)
        if response.status_code in _EMPTY_STATUSES or not response.content:
            return {}
        try:
            body = response.json()
        except ValueError as exc:
            raise RestStoreError(response.status_code,
                                 f"response was not JSON: {response.text[:200]}",
                                 error="invalid_response", path=path) from exc
        return body if isinstance(body, dict) else {"result": body}
