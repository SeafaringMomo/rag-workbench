"""The adapter client is self-contained: no platform imports, no shared code."""
from __future__ import annotations

import pathlib

import httpx
import pytest


def test_the_adapter_tree_imports_no_platform_code() -> None:
    """A vendored tree that imported rag_workbench could not ship as a wheel.

    Anchored at this file, not the process cwd: run from anywhere else a
    relative glob matches nothing and the guard would pass without looking.
    """
    root = pathlib.Path(__file__).resolve().parents[2] / "LightRAG" / "lightrag" / "kg"
    sources = sorted(root.glob("rest_store_*.py"))
    assert sources, f"no adapter files found under {root}"
    hits = [str(p) for p in sources if "rag_workbench" in p.read_text()]
    assert hits == []


def test_a_401_refreshes_once_and_retries() -> None:
    from lightrag.kg.rest_store_client import RestStoreClient

    tokens = {"value": "old"}
    calls: list[str] = []

    def handler(request):
        calls.append(request.headers["authorization"])
        if len(calls) == 1:
            return httpx.Response(401, json={"error": "invalid_token"})
        return httpx.Response(200, json={"ok": True})

    def refresh() -> str:
        tokens["value"] = "new"
        return tokens["value"]

    client = RestStoreClient(base_url="https://store.test:8765",
                             token_provider=lambda: tokens["value"],
                             refresh=refresh,
                             transport=httpx.MockTransport(handler))

    assert client.get("/v1/health") == {"ok": True}
    assert calls == ["Bearer old", "Bearer new"]


def test_a_persistent_401_raises_after_one_retry() -> None:
    from lightrag.kg.rest_store_client import RestStoreClient, RestStoreError

    calls: list[str] = []

    def handler(request):
        calls.append(request.headers["authorization"])
        return httpx.Response(401, json={"error": "invalid_token",
                                         "message": "Authentication required"})

    def refresh() -> str:
        return "new"

    client = RestStoreClient(base_url="https://store.test:8765",
                             token_provider=lambda: "old", refresh=refresh,
                             transport=httpx.MockTransport(handler))

    with pytest.raises(RestStoreError) as exc:
        client.get("/v1/health")

    assert exc.value.status == 401
    assert len(calls) == 2


def test_the_audit_headers_ride_on_every_request() -> None:
    """rag-store's audit table filters by doc_id; the values must be on the wire."""
    from lightrag.kg.rest_store_client import (HEADER_DOC_ID, HEADER_JOB_ID,
                                               HEADER_TRACE, RestStoreClient)

    seen: dict[str, str] = {}

    def handler(request):
        seen.update({key: request.headers[key]
                     for key in (HEADER_DOC_ID, HEADER_JOB_ID, HEADER_TRACE)})
        return httpx.Response(200, json={})

    client = RestStoreClient(base_url="https://store.test:8765",
                             token_provider=lambda: "t",
                             transport=httpx.MockTransport(handler),
                             audit_headers={HEADER_DOC_ID: "d1",
                                            HEADER_JOB_ID: "in_1",
                                            HEADER_TRACE: "tr-1"})
    client.post("/v1/vector/chunks/search", json={})

    assert seen == {HEADER_DOC_ID: "d1", HEADER_JOB_ID: "in_1",
                    HEADER_TRACE: "tr-1"}


def test_an_error_body_keeps_the_status_and_detail() -> None:
    from lightrag.kg.rest_store_client import RestStoreClient, RestStoreError

    def handler(request):
        return httpx.Response(422, json={"error": "invalid_request",
                                         "message": "unknown field 'entity_name'",
                                         "detail": {"field": "entity_name"}})

    client = RestStoreClient(base_url="https://store.test:8765",
                             token_provider=lambda: "t",
                             transport=httpx.MockTransport(handler))

    with pytest.raises(RestStoreError) as exc:
        client.put("/v1/vector/collections/c/documents/d1/chunks", json={})

    assert exc.value.status == 422
    assert "entity_name" in str(exc.value)
    assert exc.value.detail == {"field": "entity_name"}


def test_a_ca_path_becomes_a_verify_context(tmp_path) -> None:
    """httpx deprecated passing the path itself; a context is built once."""
    from lightrag.kg.rest_store_client import RestStoreClient

    client = RestStoreClient(base_url="https://store.test:8765",
                             token_provider=lambda: "t",
                             verify=str(tmp_path / "missing-ca.pem"))

    with pytest.raises(Exception):
        # The file does not exist, so building the context must fail loudly
        # rather than silently trusting every certificate.
        client._http()


def test_per_request_headers_reach_the_wire() -> None:
    """The audit header is per call for an adapter that knows the document then.

    Accepting `headers=` and dropping it would lose audit attribution silently,
    which is worse than not offering the parameter.
    """
    from lightrag.kg.rest_store_client import HEADER_DOC_ID, RestStoreClient

    seen: list[str] = []

    def handler(request):
        seen.append(request.headers.get(HEADER_DOC_ID, ""))
        return httpx.Response(200, json={})

    client = RestStoreClient(base_url="https://store.test:8765",
                             token_provider=lambda: "t",
                             transport=httpx.MockTransport(handler))
    client.put("/v1/vector/collections/c/documents/d1/chunks", json={},
               headers={HEADER_DOC_ID: "doc-9"})

    assert seen == ["doc-9"]


def test_the_retry_uses_the_token_refresh_returns() -> None:
    """The documented contract is "retry with its answer", not "call it and hope".

    A caller that returns a new token without mutating its provider is within
    the contract; discarding the return value sends the stale bearer twice.
    """
    from lightrag.kg.rest_store_client import RestStoreClient, RestStoreError

    tokens: list[str] = []

    def handler(request):
        tokens.append(request.headers["authorization"])
        if len(tokens) == 1:
            return httpx.Response(401, json={"error": "invalid_token"})
        return httpx.Response(200, json={"ok": True})

    client = RestStoreClient(base_url="https://store.test:8765",
                             token_provider=lambda: "stale",
                             refresh=lambda: "fresh-returned",
                             transport=httpx.MockTransport(handler))

    assert client.get("/v1/health") == {"ok": True}
    assert tokens == ["Bearer stale", "Bearer fresh-returned"]


def test_an_empty_ca_path_does_not_disable_verification() -> None:
    """`RAG_STORE_CA_CERT=` ships empty; that must mean "default trust", not "none"."""
    from lightrag.kg.rest_store_client import ssl_verify

    assert ssl_verify("") is not False
