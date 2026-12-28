"""Which backend each port is bound to, decided in one place.

Before this module the choice was made fourteen times, by three same-named
helpers in different packages. A caller that reached a different one of those
than its neighbour could write through two backends in the same request. Here
the choice is made once and the callers only see a port.

`STORAGE_BACKEND` names the default (`store` or `direct`); `PORT_BACKENDS`
overrides it per port, which is what lets the graph move to the store before its
LightRAG adapter is ready:

    STORAGE_BACKEND=store
    PORT_BACKENDS=objects:store,vectors:store,graphs:direct,kv:local

The KV port has one backend (`local`): rag-store exposes no KV surface.
"""
from __future__ import annotations

import logging
import os
import threading

logger = logging.getLogger(__name__)

BACKEND_STORE = "store"
BACKEND_DIRECT = "direct"
BACKEND_LOCAL = "local"
_PORTS = ("objects", "vectors", "graphs", "kv")


def _backend(name: str, default: str) -> str:
    raw = (os.getenv("STORAGE_BACKEND") or default).strip().lower()
    return raw if raw in {BACKEND_STORE, BACKEND_DIRECT} else default


def _overrides() -> dict[str, str]:
    raw = os.getenv("PORT_BACKENDS") or ""
    result: dict[str, str] = {}
    for item in raw.split(","):
        item = item.strip()
        if not item or ":" not in item:
            continue
        port, backend = item.split(":", 1)
        port, backend = port.strip().lower(), backend.strip().lower()
        if port in _PORTS and backend in {BACKEND_STORE, BACKEND_DIRECT,
                                          BACKEND_LOCAL}:
            result[port] = backend
    return result


def backend_for(port: str) -> str:
    """The backend a port resolves to, honouring the per-port override."""
    if port == "kv":
        return BACKEND_LOCAL
    default = _backend(port, BACKEND_STORE)
    return _overrides().get(port, default)


def _policy() -> tuple:
    """A tuple that changes when the backend selection changes."""
    return tuple(backend_for(port) for port in _PORTS)


class _BoundRuntime:
    """The four ports, built together because they share one token store."""

    def __init__(self, objects, vectors, graphs, kv):
        self._objects = objects
        self._vectors = vectors
        self._graphs = graphs
        self._kv = kv

    def objects(self):
        return self._objects

    def vectors(self):
        return self._vectors

    def graphs(self):
        return self._graphs

    def kv(self):
        return self._kv


_runtime: _BoundRuntime | None = None
_runtime_policy: tuple | None = None
_lock = threading.Lock()


def _store_client():
    """A `/v1` client, with a refreshing token store when the gateway is oauth."""
    from rag_storage.adapters.store.client import client_from_settings
    from rag_storage.adapters.store.token_store import TokenStore
    from rag_core.config import settings

    if (settings.gateway_auth_mode or "").strip().lower() != "oauth":
        return client_from_settings()
    store = TokenStore(settings.rag_store_token_file,
                       refresh=_refresh_token(settings))
    return client_from_settings(token_store=store)


def _refresh_token(settings):
    """Exchange a refresh token at the gateway's `/token` endpoint."""
    import httpx

    from rag_storage.adapters.store.client import ssl_verify

    def refresh(token: str) -> dict:
        response = httpx.post(
            f"{settings.gateway_base_url}/token",
            data={"grant_type": "refresh_token", "refresh_token": token,
                  "client_id": settings.rag_store_client_id},
            verify=ssl_verify(settings.rag_store_ca_cert or True),
            timeout=30)
        response.raise_for_status()
        return response.json()

    return refresh


def _build() -> _BoundRuntime:
    from rag_core.config import settings
    from rag_storage.adapters.direct import graphs as direct_graphs
    from rag_storage.adapters.direct import kv as direct_kv
    from rag_storage.adapters.direct import objects as direct_objects
    from rag_storage.adapters.direct import vectors as direct_vectors
    from rag_storage.adapters.store import graphs as store_graphs
    from rag_storage.adapters.store import objects as store_objects
    from rag_storage.adapters.store import vectors as store_vectors

    object_backend = backend_for("objects")
    vector_backend = backend_for("vectors")
    graph_backend = backend_for("graphs")

    client = None
    if BACKEND_STORE in {object_backend, vector_backend, graph_backend}:
        client = _store_client()

    objects = (store_objects.objects(client) if object_backend == BACKEND_STORE
               else direct_objects.objects())
    vectors = (store_vectors.vectors(client) if vector_backend == BACKEND_STORE
               else direct_vectors.vectors())
    # The graph adapters carry the deployment's workspace: the gateway's own
    # default namespace is usually `base`, while the workbench writes
    # `lightrag`, and an omitted `?workspace=` reads an empty graph that still
    # answers 200 (see `docs/RAG-STORE-FEEDBACK.md` S6). Passing it here means
    # no call site has to remember it.
    from rag_core import engines as engine_names

    workspace = engine_names.lightrag_workspace()
    graphs = (store_graphs.graphs(client, workspace=workspace)
              if graph_backend == BACKEND_STORE
              else direct_graphs.graphs(workspace=workspace))
    kv = direct_kv.JsonKVAdapter(settings.rag_store_token_file.rsplit("/", 1)[0]
                                 + "/kv")
    return _BoundRuntime(objects=objects, vectors=vectors, graphs=graphs, kv=kv)


def runtime() -> _BoundRuntime:
    """The process-wide runtime, rebuilt only when the selection changes."""
    global _runtime, _runtime_policy
    policy = _policy()
    with _lock:
        if _runtime is None or _runtime_policy != policy:
            _runtime = _build()
            _runtime_policy = policy
            logger.info("storage runtime built ports=%s",
                        dict(zip(_PORTS, policy)))
        return _runtime


def reset() -> None:
    """Forget the cached runtime (tests, and after a settings change)."""
    global _runtime, _runtime_policy
    with _lock:
        _runtime = None
        _runtime_policy = None
