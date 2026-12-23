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


def test_the_legacy_upload_surface_is_retired() -> None:
    """The old upload/materialize chain is gone (spec §8.3, D3).

    It was `POST /api/documents`, the chunk-set routes and `/api/engines`; the
    planning and ingest they fed moved into the two services. Leaving them here
    would keep a proxy chain no page calls any more.
    """
    gone = {
        ("GET", "/api/documents"),
        ("POST", "/api/documents"),
        ("DELETE", "/api/documents/{doc_id}"),
        ("POST", "/api/documents/{doc_id}/reindex"),
        ("POST", "/api/documents/{doc_id}/materialize"),
        ("GET", "/api/documents/{doc_id}/chunkset"),
        ("GET", "/api/documents/{doc_id}/chunkset/download"),
        ("GET", "/api/ingest-tasks"),
        ("GET", "/api/ingest-tasks/{task_id}"),
        ("GET", "/api/engines"),
    }
    assert not (gone & endpoint_pairs())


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
    # `/api/chat`, `/api/embed`, `/api/lightrag/status` and `/api/graph/*` are
    # deleted with the ingest-plane move (Task 7); Task 8 re-adds a thin
    # `/api/chat` that forwards to `rag-ingest`'s `/v1/query`. What stays here
    # is the config, storage, service, health and usage surface.
    assert {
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
        ("GET", "/"),
    } <= endpoint_pairs()


def test_split_ingest_and_settings_surface() -> None:
    """What the control plane still serves of the two-page flow.

    The split page calls `rag-split` directly and the ingest page calls
    `rag-ingest` directly, so both `/api/split/*` and `/api/ingest/*` proxies are
    gone from this process. What remains is the shared job list and the settings
    groups the control plane still owns (the split and ingest groups moved to
    their services; Task 8 retires these too).
    """
    assert {
        # Jobs are shared by both pages.
        ("GET", "/api/jobs"),
        ("GET", "/api/jobs/{job_id}"),
        # Settings groups still addressed here.
        ("GET", "/api/settings/groups"),
        ("GET", "/api/settings/{group}"),
        ("PUT", "/api/settings/{group}"),
        ("DELETE", "/api/settings/{group}"),
        ("GET", "/api/settings/effective/ai-chunking"),
    } <= endpoint_pairs()
    assert not {(method, path) for method, path in endpoint_pairs()
                if path.startswith("/api/ingest/")}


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
