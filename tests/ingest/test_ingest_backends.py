"""The ingest path behaves the same with either storage backend.

`STORAGE_BACKEND` is a deployment choice, not a behaviour change, so the two
modes get the same contract tests. Each mode builds **its own real adapter** —
`DirectObjectAdapter` over a fake MinIO client, `StoreObjectAdapter` over a
`httpx.MockTransport` — so the suite exercises the adapter code as well as the
ingest path, and still needs no gateway, Milvus or MinIO.

Both modes enter through the same public seam (`ingest.ingest_document`) rather
than the adapter in isolation: the backend is invisible above `runtime/`, so
what must not differ is what the document row and the job item end up saying.
"""
from __future__ import annotations

import base64
import json
from types import SimpleNamespace

import httpx
import pytest

from rag_storage.adapters.direct.objects import DirectObjectAdapter
from rag_storage.adapters.store.client import StoreClient
from rag_storage.adapters.store.objects import StoreObjectAdapter
from rag_ingest import ingest
from rag_storage.ports.objects import ObjectRef


# ---------------------------------------------------------------- backends
class FakeMinio:
    """The slice of the MinIO SDK the direct adapter calls."""

    def __init__(self):
        self.buckets: set[str] = set()
        self.puts: list[tuple[str, str, int]] = []

    def bucket_exists(self, bucket):
        return bucket in self.buckets

    def make_bucket(self, bucket):
        self.buckets.add(bucket)

    def put_object(self, bucket, key, data, length, content_type=None):
        self.puts.append((bucket, key, length))


class FakeGateway:
    """The `/v1` object routes the store adapter calls."""

    def __init__(self):
        self.buckets: set[str] = set()
        self.puts: list[tuple[str, str, int]] = []
        self.auth_headers: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.auth_headers.append(request.headers.get("Authorization", ""))
        url = request.url
        if request.method == "POST" and url.path.endswith("/objects/buckets"):
            self.buckets.add(json.loads(request.content)["bucket"])
            return httpx.Response(201, json={"created": True})
        if request.method == "GET" and url.path.endswith("/objects/buckets"):
            return httpx.Response(200, json={"buckets": sorted(self.buckets)})
        if request.method in {"PUT", "POST"} and "/objects/" in url.path:
            # `/v1/objects/{bucket}` with the key in the query; the body is
            # base64 JSON, so count the decoded payload to compare with the
            # SDK path, which gets the raw bytes.
            body = json.loads(request.content or b"{}")
            payload = base64.b64decode(body.get("data") or "")
            self.puts.append((str(url.path), str(url.query), len(payload)))
            return httpx.Response(200, json={"written": 1})
        return httpx.Response(200, json={})


@pytest.fixture(params=["direct", "store"])
def backend(request):
    """One real adapter per mode, with only its SDK/transport faked."""
    if request.param == "direct":
        minio = FakeMinio()
        adapter = DirectObjectAdapter(bucket_default="b",
                                      client_factory=lambda: minio)
        return request.param, adapter, minio
    gateway = FakeGateway()
    client = StoreClient(base_url="https://store.test:8765",
                         token_provider=lambda: "token",
                         transport=httpx.MockTransport(gateway.handler))
    return request.param, StoreObjectAdapter(client=client, bucket_default="b"), gateway


def _stub_staging(monkeypatch, tmp_path):
    """A staged document with an original, and no extra artifacts."""
    class FakeStaging:
        staging_dir = str(tmp_path / "staging")
        StagingError = ingest.staging.StagingError

        @staticmethod
        def load_chunks(doc_id):
            return [SimpleNamespace(index=0, content="正文")]

        @staticmethod
        def load_text(doc_id):
            return "正文"

        @staticmethod
        def load_manifest(doc_id):
            return {"filename": "报告.pdf", "chunker": "fixed"}

        @staticmethod
        def source_path(doc_id):
            return tmp_path / "source.pdf"

        @staticmethod
        def read_artifact(doc_id, name):
            raise FakeStaging.StagingError(name)

    (tmp_path / "source.pdf").write_bytes(b"%PDF")
    for name in ("load_chunks", "load_text", "load_manifest",
                 "source_path", "read_artifact"):
        monkeypatch.setattr(ingest.staging, name, getattr(FakeStaging, name))


class _Capture:
    """Stands in for the ledger connection; records the last UPDATE."""

    def __init__(self, sink):
        self.sink = sink

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params):
        self.sink["sql"] = sql
        self.sink["params"] = params


def _run_ingest(monkeypatch, tmp_path, adapter):
    """Ingest one document, with `put_bytes` routed through `adapter`."""
    monkeypatch.setattr(
        ingest, "put_bytes",
        lambda data, key, content_type, bucket=None:
        adapter.put(ObjectRef(bucket=bucket, key=key), data, content_type))
    _stub_staging(monkeypatch, tmp_path)

    writes: dict = {}
    items: list[dict] = []
    monkeypatch.setattr(ingest, "connection", lambda: _Capture(writes))
    monkeypatch.setattr(ingest, "update_job_item",
                        lambda job_id, doc_id, **kw: items.append(kw))
    monkeypatch.setattr(ingest, "record_job_step", lambda *a, **k: None)

    # The strategy is the engine's business; a probe keeps this suite about the
    # storage backend seam.
    from rag_ingest import strategies
    from rag_ingest.strategies.base import IndexResult

    class Probe:
        name = "backend-probe"
        engine = "native"

        def index(self, request, progress=None):
            return IndexResult(doc_id=request.doc_id, indexed=True, chunks=1,
                               profile="full", collection="c1")

    strategies.register(Probe())
    try:
        plan = ingest.plan(minio=True, milvus=True, neo4j=False)
        result = ingest.ingest_document(
            job_id="j1", doc_id="d1", targets=plan.targets, plan=plan,
            strategy="backend-probe")
    finally:
        strategies.unregister("backend-probe")
    return result, writes, items


# -------------------------------------------------------------------- tests
def test_both_backends_archive_the_original_and_report_ready(
        monkeypatch, tmp_path, backend) -> None:
    mode, adapter, recorded = backend

    result, writes, items = _run_ingest(monkeypatch, tmp_path, adapter)

    assert result["indexed"] is True, mode
    assert result["status"] == "ready", mode
    assert [entry[-1] for entry in recorded.puts] == [4], mode  # b"%PDF"
    # `_mark_ready` is an upsert now (the service owns its own row); the row it
    # writes names the status, not just an UPDATE's SET clause.
    assert "INSERT INTO documents" in writes["sql"], mode
    assert "ready" in writes["params"], mode
    assert items[-1]["status"] == "completed", mode


def test_both_backends_create_the_bucket_before_writing(
        monkeypatch, tmp_path, backend) -> None:
    """Neither adapter may assume the bucket exists.

    The gateway stopped creating buckets as a write side effect, so both paths
    ensure it first; without that a bucket removed between two writes 404s.
    """
    mode, adapter, recorded = backend

    _run_ingest(monkeypatch, tmp_path, adapter)

    assert recorded.buckets, f"{mode}: no bucket was established"


def test_both_backends_record_the_engine_that_wrote_the_document(
        monkeypatch, tmp_path, backend) -> None:
    """The row must name its engine under either backend.

    `engine` decides which stores reindex and delete reach for; a row that
    lies about it sends those operations to the wrong place.
    """
    mode, adapter, _recorded = backend

    _result, writes, _items = _run_ingest(monkeypatch, tmp_path, adapter)

    assert "engine" in writes["sql"], mode
    assert "native" in writes["params"], mode


def test_both_backends_keep_the_users_filename_in_the_key(
        monkeypatch, tmp_path, backend) -> None:
    """The leaf is the uploaded name either way — no percent-encoding at parse
    time, because a key is not a URL."""
    mode, adapter, recorded = backend

    _run_ingest(monkeypatch, tmp_path, adapter)

    # Direct puts the key in its tuple's second slot; the store path keeps it
    # in the query, percent-encoded on the wire and decoded by the gateway.
    recorded_key = json.dumps(recorded.puts, ensure_ascii=False)
    assert "报告.pdf" in recorded_key or "%E6%8A%A5%E5%91%8A.pdf" in recorded_key, mode


def test_the_store_backend_sends_the_bearer_token(
        monkeypatch, tmp_path) -> None:
    """The store path authenticates; the direct path has nothing to send.

    This is the one deliberate asymmetry, so it is asserted rather than assumed.
    """
    gateway = FakeGateway()
    client = StoreClient(base_url="https://store.test:8765",
                         token_provider=lambda: "token",
                         transport=httpx.MockTransport(gateway.handler))
    adapter = StoreObjectAdapter(client=client, bucket_default="b")

    _run_ingest(monkeypatch, tmp_path, adapter)

    assert gateway.auth_headers, "no request reached the gateway"
    assert all(header == "Bearer token" for header in gateway.auth_headers)
