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
    # The chat, embed, LightRAG-status and graph routes are forwards to
    # `rag-ingest` now (pinned in `test_chat_graph_and_status_...` below). What
    # stays pinned here is the config, storage, service, health and usage
    # surface.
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
    `rag-ingest` directly, so both `/api/split/*` and `/api/ingest/*` proxies and
    the `/api/settings/{group}` table are gone from this process. What remains is
    the shared job list, the model selection and the storage endpoints.
    """
    assert {
        # Jobs are shared by both pages.
        ("GET", "/api/jobs"),
        ("GET", "/api/jobs/{job_id}"),
        # The model picker and the storage endpoints (in `system.py`).
        ("PUT", "/api/settings/models"),
        ("GET", "/api/storage"),
    } <= endpoint_pairs()
    assert not {(method, path) for method, path in endpoint_pairs()
                if path.startswith("/api/ingest/")}
    assert not {(method, path) for method, path in endpoint_pairs()
                if path.startswith("/api/settings/")
                and path != "/api/settings/models"}


def test_the_retired_surfaces_are_gone() -> None:
    """The surfaces the plan retires are out of this process's OpenAPI.

    Each was a control-plane route no page calls any more: the legacy upload
    chain (spec §8.3, D3), the services' callback (`/internal`, D4 — a service
    reports a document's outcome through its own job now, and a lost callback is
    no longer reconciled here), and the settings group table and the `/api`
    proxies the split and ingest pages stopped using when they were pointed at
    the services' own `/v1` surfaces.
    """
    gone = {
        ("GET", "/api/documents"), ("POST", "/api/documents"),
        ("POST", "/api/documents/{doc_id}/materialize"),
        ("POST", "/internal/documents/{doc_id}/state"),
        ("GET", "/api/settings/groups"), ("GET", "/api/split/jobs"),
        ("GET", "/api/ingest/targets"), ("POST", "/api/conversions"),
        # Task 8's review: the leftovers of the two-page proxies and the model
        # store's old surface, checked against the live OpenAPI before listing.
        ("GET", "/api/engines"),
        ("GET", "/api/ingest-tasks"), ("GET", "/api/ingest-tasks/{task_id}"),
        ("GET", "/api/conversions"),
        ("POST", "/api/split/jobs"),
        ("POST", "/api/settings/{group}"), ("DELETE", "/api/settings/{group}"),
    }
    assert not (gone & endpoint_pairs())


def test_chat_graph_and_status_are_http_forwards_to_the_ingest_plane() -> None:
    """The chat and graph pages read the engine, which lives in `rag-ingest`.

    These routes were re-added as thin forwards (Task 8): the control plane must
    offer them, but they are HTTP calls, not a second engine. Their forward
    behaviour is pinned in `test_chat_graph_forwards.py`.
    """
    assert {
        ("POST", "/api/chat"),
        ("POST", "/api/embed"),
        ("POST", "/api/lightrag/status"),
        ("POST", "/api/graph/labels/popular"),
        ("POST", "/api/graph/labels/search"),
        ("POST", "/api/graph/subgraph"),
        ("GET", "/api/graph/workspaces"),
    } <= endpoint_pairs()


def test_the_service_callback_surface_is_gone() -> None:
    """`/internal` is retired (D4): the services own their job rows now.

    A lost callback used to leave a document in flight forever, which
    reconciliation repaired. With the callback gone there is nothing to repair
    from — a document's outcome is read from the service's own job.
    """
    assert not {(method, path) for method, path in endpoint_pairs()
                if path.startswith("/internal/")}
    from rag_workbench.api import runtime
    assert not any(name == "reconcile" for name in dir(runtime))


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
