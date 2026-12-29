"""A stand-in for `rag-split` / `rag-ingest` in tests.

The control plane no longer runs either plane in-process: every split and every
ingest is an HTTP call to its service. A route test therefore needs something at
the other end of the `ServiceClient`. This fake answers the handful of `/v1`
paths the control plane calls, in the shape the real service returns, so the
proxy path — row creation, error mapping, rollback — is what gets exercised.

Install with `use_fake_services(monkeypatch)`. It patches the two client
factories in every module that holds a reference to them, and points the JSON
`/v1/jobs` call at the same process's ledger so the pages can list what the
routes just wrote.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace


class FakeService:
    """One service's `/v1` surface, in memory."""

    def __init__(self, name: str, ledger=None):
        self.name = name
        self.ledger = ledger
        self.calls: list[tuple[str, str, dict]] = []
        # Answers a test can preload for one path, keyed by (method, path).
        self.overrides: dict[tuple[str, str], object] = {}

    # ------------------------------------------------------------ transport
    def request(self, method: str, path: str, **kwargs) -> dict:
        self.calls.append((method, path, kwargs))
        key = (method, path)
        if key in self.overrides:
            answer = self.overrides[key]
            if isinstance(answer, Exception):
                raise answer
            return answer
        if path == "/v1/healthz":
            return {"status": "ok"}
        if path == "/v1/query" and method == "POST":
            # The shape `/v1/query` answers in both branches; the control
            # plane's `/api/chat` forwards it unchanged.
            return {"answer": "forwarded answer", "model": "cm",
                    "embedding_model": "em", "usage": None,
                    "sources": [{"doc_name": "a.txt"}],
                    "entities": [{"name": "A"}]}
        if path == "/v1/graph/status" and method == "GET":
            return {"started": True, "chat_model": "cm", "embedding_model": "em",
                    "embedding_dim": 8}
        if path == "/v1/graph/labels/popular" and method == "POST":
            return {"labels": []}
        if path == "/v1/graph/labels/search" and method == "POST":
            return {"labels": []}
        if path == "/v1/graph/subgraph" and method == "POST":
            payload = kwargs.get("json") or {}
            return {"label": payload.get("label", "*"), "truncated": False,
                    "nodes": [], "edges": []}
        if path == "/v1/jobs" and method == "GET":
            return {"jobs": self._jobs(kwargs.get("params") or {})}
        if path.startswith("/v1/jobs/") and method == "GET":
            found = self._job(path.rsplit("/", 1)[-1])
            if found is None:
                from rag_core.proxy.client import ServiceError
                raise ServiceError("not found", status=404, service=self.name)
            return found
        if path == "/v1/jobs" and method == "POST":
            prefix = "sp_" if self.name == "rag-split" else "in_"
            return {"job_id": prefix + uuid.uuid4().hex, "status": "queued"}
        if path == "/v1/staging":
            return {"bytes": 0, "documents": 0}
        if method == "GET" and path.endswith(".zip"):
            return {"contents": b"zip"}
        return {}

    # --------------------------------------------------------------- ledger
    def _jobs(self, params: dict) -> list[dict]:
        from rag_core.usage_store import list_jobs
        limit = int(params.get("limit") or 30)
        return list_jobs(kind=params.get("kind"), limit=limit)

    def _job(self, job_id: str) -> dict | None:
        from rag_core.usage_store import get_job
        return get_job(job_id)

    # ---------------------------------------------------------------- helper
    def paths(self, method: str | None = None) -> list[str]:
        return [p for m, p, _ in self.calls if method is None or m == method]


def use_fake_services(monkeypatch) -> SimpleNamespace:
    """Patch both client factories everywhere they are imported.

    A module that did `from ... import split_client` holds its own reference, so
    patching the source module alone would miss it.
    """
    split = FakeService("rag-split")
    ingest = FakeService("rag-ingest")

    modules = (
        "rag_core.proxy.client",
        "rag_workbench.proxy.jobs",
        "rag_workbench.api.routes.system",
        "rag_workbench.api.routes.chat",
        "rag_workbench.api.routes.graph",
        "rag_workbench.api.routes.usage",
        "rag_workbench.api.routes.jobs",
    )
    import importlib

    for name in modules:
        module = importlib.import_module(name)
        if hasattr(module, "split_client"):
            monkeypatch.setattr(module, "split_client", lambda: split)
        if hasattr(module, "ingest_client"):
            monkeypatch.setattr(module, "ingest_client", lambda: ingest)

    return SimpleNamespace(split=split, ingest=ingest)


def json_body(call: tuple) -> dict:
    """The JSON a recorded call carried, decoded."""
    payload = call[2].get("json")
    return payload if isinstance(payload, dict) else {}
