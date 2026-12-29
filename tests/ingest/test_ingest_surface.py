"""`rag-ingest`'s `/v1` surface, pinned.

The ingest page calls this service directly and the control plane forwards chat
and graph reads to it, so these paths are a contract between processes. The
settings groups are addressed through one template route
(`/v1/settings/{group}`), so the group named here is checked by a real GET rather
than by a path string that OpenAPI would never contain.
"""
from __future__ import annotations


def test_ingest_surface() -> None:
    from fastapi.testclient import TestClient

    from rag_ingest.app import app

    client = TestClient(app)
    paths = set(client.get("/openapi.json").json()["paths"])

    assert {
        "/v1/documents",
        "/v1/settings/groups",
        "/v1/targets",
        "/v1/query",
        "/v1/graph/status",
        "/v1/graph/workspaces",
    } <= paths
    # The control plane's browser contract is not this service's surface.
    assert not {p for p in paths if p.startswith("/api/")}
    # `ingest-model` is one of the two groups this service owns; it is reached
    # through the template, so it is asserted by behaviour.
    assert client.get("/v1/settings/ingest-model").status_code == 200
