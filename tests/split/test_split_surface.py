"""`rag-split`'s `/v1` surface, pinned.

The split page calls this service directly, so the paths it offers are a
contract between two processes rather than an internal detail. The assertion is a
subset check: a service may add an endpoint without touching this test, but a
path the page depends on disappearing fails here rather than in the browser.
"""
from __future__ import annotations


def test_split_surface() -> None:
    from fastapi.testclient import TestClient

    from rag_split.app import app

    paths = set(TestClient(app).get("/openapi.json").json()["paths"])

    assert {
        "/v1/jobs",
        "/v1/documents/{doc_id}/chunks",
        "/v1/settings/groups",
        "/v1/conversions",
        "/v1/estimate",
        "/v1/staging",
    } <= paths
    # The control plane's browser contract is not this service's surface.
    assert not {p for p in paths if p.startswith("/api/")}
