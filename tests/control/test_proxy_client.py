"""A service call fails readably, never by timing out the request thread."""
from __future__ import annotations

import httpx
import pytest

from rag_workbench.proxy.client import ServiceClient, ServiceError


def make(handler, *, name: str = "rag-split") -> ServiceClient:
    return ServiceClient(base_url="http://split.test:8101", token="t",
                         timeout=5, name=name,
                         transport=httpx.MockTransport(handler))


def test_the_service_token_travels_as_a_header() -> None:
    seen: list[str] = []

    def handler(request):
        seen.append(request.headers.get("x-service-token", ""))
        return httpx.Response(200, json={"ok": True})

    make(handler).request("GET", "/v1/healthz")

    assert seen == ["t"]


def test_a_5xx_becomes_a_readable_error() -> None:
    def handler(request):
        return httpx.Response(503, json={"detail": "index store unavailable"})

    with pytest.raises(ServiceError, match="index store unavailable") as exc:
        make(handler).request("GET", "/v1/status")

    assert exc.value.status == 503


def test_a_connection_refusal_names_the_service() -> None:
    """The message must say which service, or an operator has to guess."""
    def handler(request):
        raise httpx.ConnectError("connection refused")

    with pytest.raises(ServiceError, match="rag-split"):
        make(handler).request("GET", "/v1/healthz")


def test_a_connection_refusal_has_no_status() -> None:
    """`status is None` is how a caller tells "down" from "answered 500"."""
    def handler(request):
        raise httpx.ConnectError("connection refused")

    with pytest.raises(ServiceError) as exc:
        make(handler).request("GET", "/v1/healthz")

    assert exc.value.status is None


def test_a_timeout_is_a_readable_error() -> None:
    def handler(request):
        raise httpx.ReadTimeout("timed out")

    with pytest.raises(ServiceError, match="timed out"):
        make(handler).request("GET", "/v1/jobs")


def test_a_4xx_carries_the_service_message() -> None:
    def handler(request):
        return httpx.Response(409, json={"detail": "document already indexed"})

    with pytest.raises(ServiceError, match="already indexed") as exc:
        make(handler).request("GET", "/v1/jobs")

    assert exc.value.status == 409


def test_healthy_is_false_when_the_service_is_down() -> None:
    def handler(request):
        raise httpx.ConnectError("refused")

    assert make(handler).healthy() is False


def test_healthy_is_true_on_a_200() -> None:
    assert make(lambda request: httpx.Response(200, json={"status": "ok"})).healthy()


def test_the_service_name_is_derived_from_the_url_when_absent() -> None:
    """An unnamed client still says something useful in its error."""
    client = ServiceClient(base_url="http://ingest.test:8102", token="t",
                           timeout=5,
                           transport=httpx.MockTransport(
                               lambda request: (_ for _ in ()).throw(
                                   httpx.ConnectError("refused"))))

    with pytest.raises(ServiceError, match="ingest.test"):
        client.request("GET", "/v1/healthz")


def test_a_whole_timeout_is_honoured_including_connect() -> None:
    """Assigning an `httpx.Timeout` must bound every phase, not just read.

    `ServiceClient._client()` always passes `connect=15`, so a whole Timeout has
    to replace the entire object rather than fill in one field. Passing one to
    the old code raised `AssertionError` from httpx — with an empty message,
    which is why the health rows read `error: ""`.
    """
    import httpx

    from rag_workbench.proxy.client import ServiceClient

    client = ServiceClient(base_url="http://127.0.0.1:1", name="probe")
    client.timeout = httpx.Timeout(3.0)

    # A refused port surfaces as `ServiceError` (the client's contract), not a
    # bare httpx error, and — the point of this test — not an AssertionError.
    with pytest.raises(ServiceError, match="probe unreachable"):
        client.request("GET", "/v1/healthz")


def test_a_whole_timeout_can_be_passed_to_the_constructor() -> None:
    """The health probe constructs with a whole Timeout, not a float.

    `ServiceClient._client()` already honours one; the constructor used to
    coerce it with `float()`, so passing a `httpx.Timeout` raised TypeError at
    construction — which is how a spawned service's health poll died.
    """
    import httpx

    from rag_workbench.proxy.client import ServiceClient

    client = ServiceClient(base_url="http://127.0.0.1:1",
                           timeout=httpx.Timeout(2.0), name="probe")

    assert isinstance(client.timeout, httpx.Timeout)
    with pytest.raises(ServiceError):
        client.request("GET", "/v1/healthz")


def test_a_timeout_raises_service_error_even_with_a_whole_timeout() -> None:
    """The timeout message must not assume the timeout is a number.

    `_healthy()` constructs with `httpx.Timeout(2.0)`; the error path formatted
    `self.timeout` with `:.0f`, which raises TypeError for a Timeout. That
    escaped `_healthy`'s `except ServiceError`, so a spawned service that was
    slow to answer made `start()` return 500 after the process was already up.
    """
    import httpx

    from rag_workbench.proxy.client import ServiceClient, ServiceError

    client = ServiceClient(base_url="http://127.0.0.1:1",
                           timeout=httpx.Timeout(0.01), name="probe")
    transport_error = httpx.ConnectTimeout("timed out")
    monkeypatch_transport = httpx.MockTransport(
        lambda request: (_ for _ in ()).throw(transport_error))
    client._transport = monkeypatch_transport

    with pytest.raises(ServiceError, match="timed out"):
        client.request("GET", "/v1/healthz")
