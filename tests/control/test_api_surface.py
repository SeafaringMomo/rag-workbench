"""The public HTTP surface, pinned.

`app.py` is assembly-only; a router that is not included, or one included twice,
is invisible in a diff of the module and silent at runtime. This snapshot makes
the surface itself the thing under test.
"""
from __future__ import annotations

from fastapi.testclient import TestClient

from rag_workbench.api.app import app


def endpoint_list() -> list[tuple[str, str]]:
    spec = TestClient(app).get("/openapi.json").json()["paths"]
    return [(method.upper(), path) for path, operations in spec.items()
            for method in operations]


def endpoint_pairs() -> set[tuple[str, str]]:
    return set(endpoint_list())


def test_document_surface() -> None:
    assert {
        ("GET", "/api/documents"),
        ("POST", "/api/documents"),
        ("DELETE", "/api/documents/{doc_id}"),
        ("POST", "/api/documents/{doc_id}/reindex"),
        # Chunk-only ("split now, index later") endpoints.
        ("POST", "/api/documents/{doc_id}/materialize"),
        ("GET", "/api/documents/{doc_id}/chunkset"),
        ("GET", "/api/documents/{doc_id}/chunkset/download"),
        ("GET", "/api/ingest-tasks"),
        ("GET", "/api/ingest-tasks/{task_id}"),
        ("GET", "/api/engines"),
    } <= endpoint_pairs()


def test_conversions_are_served_by_the_split_service() -> None:
    """Conversion routes are not this process's surface any more.

    They moved to `rag-split` at `/v1/conversions` (and `POST .../index` was
    retired), so the control plane must not answer them and the split app must.
    The split side's own contract test lives in
    `tests/split/test_conversions_local.py`; this half pins the removal.
    """
    control = endpoint_pairs()
    assert not {(method, path) for method, path in control
                if path.startswith("/api/conversions")}
    assert not {(method, path) for method, path in control
                if path.startswith("/v1/conversions")}


def test_chat_system_and_usage_surface() -> None:
    assert {
        ("POST", "/api/chat"),
        ("POST", "/api/embed"),
        ("POST", "/api/lightrag/status"),
        ("GET", "/api/config"),
        ("PUT", "/api/settings/models"),
        ("GET", "/api/storage"),
        ("PUT", "/api/storage"),
        ("POST", "/api/storage/probe"),
        ("POST", "/api/storage/reset"),
        ("GET", "/api/services"),
        ("POST", "/api/services/{name}/start"),
        ("POST", "/api/services/{name}/stop"),
        ("GET", "/api/health"),
        ("POST", "/api/health/check"),
        ("GET", "/api/usage"),
        ("GET", "/api/usage/jobs/{job_id}"),
        ("GET", "/api/logs/recent-errors"),
        ("POST", "/api/graph/labels/popular"),
        ("POST", "/api/graph/labels/search"),
        ("POST", "/api/graph/subgraph"),
        ("GET", "/"),
    } <= endpoint_pairs()


def test_split_ingest_and_settings_surface() -> None:
    """What the control plane still serves of the two-page flow.

    The split page calls `rag-split` directly now, so its upload and slice
    endpoints are gone from this process. What remains here is the ingest proxy
    (retired in a later step), the shared job list, and the settings groups the
    control plane still owns.
    """
    assert {
        # Ingest: target resolution, staged pick list, job creation, deletion.
        ("GET", "/api/ingest/targets"),
        ("GET", "/api/ingest/documents"),
        ("POST", "/api/ingest/jobs"),
        ("DELETE", "/api/ingest/documents/{doc_id}"),
        # Jobs are shared by both pages.
        ("GET", "/api/jobs"),
        ("GET", "/api/jobs/{job_id}"),
        # Settings groups still addressed here (the split groups move to
        # `rag-split`; the control plane's `ingest` group is retired later).
        ("GET", "/api/settings/groups"),
        ("GET", "/api/settings/{group}"),
        ("PUT", "/api/settings/{group}"),
        ("DELETE", "/api/settings/{group}"),
        ("GET", "/api/settings/effective/ai-chunking"),
    } <= endpoint_pairs()


def test_the_service_callback_surface() -> None:
    """The two planes report a document's outcome back to this process.

    It is under `/internal/` rather than `/api/` because no browser calls it:
    it is the control plane's private seam with `rag-split` and `rag-ingest`.
    """
    assert {
        ("POST", "/internal/documents/{doc_id}/state"),
    } <= endpoint_pairs()


def test_no_route_is_registered_twice() -> None:
    """Including the same router from two places would double-register it.

    OpenAPI collapses a duplicate into one entry, so the check is that the
    application itself does not hold two APIRoutes for one method+path.
    """
    from starlette.routing import Mount

    from rag_workbench.api.app import app as application

    seen: list[tuple[str, str]] = []

    def collect(routes):
        for route in routes:
            if isinstance(route, Mount):
                collect(getattr(route.app, "routes", []))
                continue
            for method in getattr(route, "methods", None) or ():
                if method in {"HEAD", "OPTIONS"}:
                    continue
                seen.append((method, route.path))
            collect(getattr(route, "routes", []))

    collect(application.routes)
    duplicates = {pair for pair in seen if seen.count(pair) > 1}
    assert not duplicates, f"registered more than once: {sorted(duplicates)}"
