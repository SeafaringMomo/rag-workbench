"""The rag-store client: token refresh, retry, and error mapping."""
from __future__ import annotations

import json
import threading

import httpx
import pytest

from rag_workbench.adapters.store.client import StoreClient
from rag_workbench.adapters.store.token_store import TokenStore
from rag_workbench.ports.errors import UpstreamError


class FakeTokens:
    """A token source with the two methods the client touches."""

    def __init__(self):
        self.value = "t1"
        self.refreshes = 0
        self._lock = threading.Lock()

    def access_token(self):
        return self.value

    def invalidate(self):
        with self._lock:
            self.refreshes += 1
        self.value = "t2"


def make_client(handler, tokens):
    return StoreClient(base_url="https://store.test:8765",
                       token_provider=tokens,
                       transport=httpx.MockTransport(handler))


def test_a_successful_call_returns_the_json_body() -> None:
    tokens = FakeTokens()

    def handler(request):
        return httpx.Response(200, json={"status": "connected"})

    assert make_client(handler, tokens).health()["status"] == "connected"


def test_the_bearer_header_carries_the_current_token() -> None:
    tokens = FakeTokens()
    seen: list[str] = []

    def handler(request):
        seen.append(request.headers["authorization"])
        return httpx.Response(200, json={})

    make_client(handler, tokens).request("GET", "/v1/health")

    assert seen == ["Bearer t1"]


def test_a_401_invalidates_and_retries_once() -> None:
    tokens = FakeTokens()
    calls: list[str] = []

    def handler(request):
        calls.append(request.headers["authorization"])
        if len(calls) == 1:
            return httpx.Response(401, json={"error": "invalid_token"})
        return httpx.Response(200, json={"ok": True})

    body = make_client(handler, tokens).request("GET", "/v1/health")

    assert body == {"ok": True}
    assert tokens.refreshes == 1
    assert calls == ["Bearer t1", "Bearer t2"]


def test_a_persistent_401_raises_upstream_error() -> None:
    tokens = FakeTokens()

    def handler(request):
        return httpx.Response(401, json={"error": "invalid_token",
                                         "message": "Authentication required"})

    with pytest.raises(UpstreamError, match="invalid_token") as exc:
        make_client(handler, tokens).request("GET", "/v1/health")

    assert exc.value.status == 401


def test_a_401_is_retried_only_once() -> None:
    tokens = FakeTokens()
    calls: list[str] = []

    def handler(request):
        calls.append(request.headers["authorization"])
        return httpx.Response(401, json={"error": "invalid_token"})

    with pytest.raises(UpstreamError):
        make_client(handler, tokens).request("GET", "/v1/health")

    assert len(calls) == 2


@pytest.mark.parametrize("status,error", [
    (403, "insufficient_scope"), (404, "not_found"),
    (422, "invalid_request"), (502, "upstream_error"),
])
def test_error_bodies_are_mapped_to_upstream_error(status, error) -> None:
    tokens = FakeTokens()

    def handler(request):
        return httpx.Response(status, json={"error": error, "message": "detail"})

    with pytest.raises(UpstreamError, match=error) as exc:
        make_client(handler, tokens).request("GET", "/v1/health")

    assert exc.value.status == status


def test_a_413_exposes_the_presign_endpoint() -> None:
    tokens = FakeTokens()

    def handler(request):
        return httpx.Response(413, json={
            "error": "payload_too_large",
            "detail": {"presign_endpoint": "/v1/objects/k/presign"}})

    with pytest.raises(UpstreamError) as exc:
        make_client(handler, tokens).request("GET", "/v1/objects/k")

    assert exc.value.detail["presign_endpoint"] == "/v1/objects/k/presign"


def test_a_429_carries_the_retry_after() -> None:
    tokens = FakeTokens()

    def handler(request):
        return httpx.Response(429, json={"error": "too_many_requests",
                                         "message": "quota"},
                              headers={"Retry-After": "30"})

    with pytest.raises(UpstreamError, match="retry after 30s"):
        make_client(handler, tokens).request("GET", "/v1/health")


def test_a_non_json_success_body_is_an_upstream_error() -> None:
    tokens = FakeTokens()

    def handler(request):
        return httpx.Response(200, content=b"<html>not json</html>")

    with pytest.raises(UpstreamError, match="non-JSON"):
        make_client(handler, tokens).request("GET", "/v1/health")


def test_x_request_id_is_forwarded() -> None:
    tokens = FakeTokens()
    seen: list[str] = []

    def handler(request):
        seen.append(request.headers.get("x-request-id", ""))
        return httpx.Response(200, json={})

    make_client(handler, tokens).request("GET", "/v1/health",
                                         headers={"x-request-id": "wb-1"})

    assert seen == ["wb-1"]


def test_me_returns_the_caller_identity() -> None:
    tokens = FakeTokens()

    def handler(request):
        return httpx.Response(200, json={"subject": "admin", "role": "admin"})

    assert make_client(handler, tokens).me()["role"] == "admin"


# ------------------------------------------------------------- token store
def _store(tmp_path, refresh, seed: dict | None = None):
    path = tmp_path / "tokens.json"
    if seed is not None:
        path.write_text(json.dumps(seed), encoding="utf-8")
    return TokenStore(str(path), refresh=refresh), path


def test_the_token_store_persists_with_0600(tmp_path) -> None:
    store, path = _store(tmp_path, refresh=lambda old: {
        "access_token": "a", "refresh_token": "r", "expires_in": 3600})

    # The first token comes from the authorization flow, not from a refresh:
    # there is nothing to refresh with until one is stored.
    store.seed({"access_token": "a", "refresh_token": "r", "expires_in": 3600})

    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert json.loads(path.read_text())["access_token"] == "a"
    assert store.access_token() == "a"


def test_a_first_read_without_a_stored_token_asks_for_a_reconnect(tmp_path) -> None:
    from rag_workbench.adapters.store.token_store import _ReconnectNeeded

    store, _ = _store(tmp_path, refresh=lambda old: {})

    with pytest.raises(_ReconnectNeeded, match="authorization flow"):
        store.access_token()


def test_the_token_store_refreshes_before_expiry(tmp_path) -> None:
    calls: list[str] = []

    def refresh(old):
        calls.append(old)
        return {"access_token": "new", "refresh_token": "r2", "expires_in": 3600}

    store, _ = _store(tmp_path, refresh=refresh,
                      seed={"access_token": "old", "refresh_token": "r",
                            "expires_at": 0})

    assert store.access_token() == "new"
    assert calls == ["r"]


def test_a_valid_token_is_not_refreshed(tmp_path) -> None:
    calls: list[str] = []

    def refresh(old):
        calls.append(old)
        return {"access_token": "new", "expires_in": 3600}

    store, _ = _store(tmp_path, refresh=refresh,
                      seed={"access_token": "still-good", "refresh_token": "r",
                            "expires_at": 9999999999})

    assert store.access_token() == "still-good"
    assert calls == []


def test_concurrent_readers_refresh_only_once(tmp_path) -> None:
    """rag-store rotates the refresh token, so a second use would be refused."""
    from concurrent.futures import ThreadPoolExecutor

    calls: list[str] = []
    lock = threading.Lock()

    def refresh(old):
        with lock:
            calls.append(old)
        return {"access_token": "new", "refresh_token": "r2", "expires_in": 3600}

    store, path = _store(tmp_path, refresh=refresh,
                         seed={"access_token": "old", "refresh_token": "r",
                               "expires_at": 0})

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: store.access_token(), range(8)))

    assert set(results) == {"new"}
    assert len(calls) == 1


def test_invalidate_forces_the_next_read_to_refresh(tmp_path) -> None:
    store, _ = _store(tmp_path, refresh=lambda old: {
        "access_token": "second", "expires_in": 3600},
        seed={"access_token": "first", "refresh_token": "r",
              "expires_at": 9999999999})

    store.invalidate()

    assert store.access_token() == "second"


def test_a_missing_refresh_token_asks_for_a_reconnect(tmp_path) -> None:
    from rag_workbench.adapters.store.token_store import _ReconnectNeeded

    store, _ = _store(tmp_path, refresh=lambda old: {}, seed={})

    with pytest.raises(_ReconnectNeeded, match="authorization flow"):
        store.access_token()
