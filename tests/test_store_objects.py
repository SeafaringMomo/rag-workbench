"""The rag-store object adapter speaks the /v1 object surface."""
from __future__ import annotations

import base64
import json
from urllib.parse import quote

import httpx
import pytest

from rag_workbench.adapters.store.client import StoreClient
from rag_workbench.adapters.store.objects import StoreObjectAdapter
from rag_workbench.ports.errors import UpstreamError, ValidationError
from rag_workbench.ports.objects import ObjectRef


@pytest.fixture()
def calls():
    return []


@pytest.fixture()
def adapter(calls):
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url), request.content))
        url = str(request.url)
        if request.method == "POST" and url.endswith("/buckets"):
            return httpx.Response(200, json={"bucket": "b1", "created": False})
        if request.method == "PUT":
            return httpx.Response(200, json={"bucket": "b1", "key": "k",
                                             "size": 3, "etag": "e"})
        if request.method == "HEAD":
            # Real HEAD: metadata in headers, no body. `Content-Length` is the
            # object's size, not the envelope's.
            return httpx.Response(200, headers={
                "content-length": "3", "content-type": "text/plain",
                "etag": '"abc"', "x-object-bucket": "b1", "x-object-key": "k",
                "last-modified": "Thu, 17 Dec 2026 08:40:00 GMT"},
                content=b"")
        if request.method == "GET" and "/objects?" in url:
            return httpx.Response(200, json={"bucket": "b1", "count": 2,
                                             "objects": [{"key": "k", "size": 3},
                                                         {"key": "j", "size": 4}]})
        if request.method == "GET":
            return httpx.Response(200, json={
                "bucket": "b1", "key": "k", "size": 3,
                "content_type": "text/plain", "encoding": "base64",
                "data": base64.b64encode(b"abc").decode()})
        if request.method == "DELETE" and "/objects?" in url:
            return httpx.Response(200, json={"bucket": "b1", "removed": 2,
                                             "keys": ["k", "j"]})
        if request.method == "DELETE":
            return httpx.Response(200, json={"bucket": "b1", "removed": 1,
                                             "keys": ["k"]})
        if "presign" in url:
            return httpx.Response(200, json={"url": "http://minio/x",
                                             "method": "GET", "expires_in": 900})
        return httpx.Response(404, json={"error": "not_found"})

    client = StoreClient(base_url="https://store.test:8765",
                         token_provider=lambda: "t",
                         transport=httpx.MockTransport(handler))
    return StoreObjectAdapter(client=client, bucket_default="b1")


def test_put_ensures_the_bucket_before_writing(adapter, calls) -> None:
    adapter.put(ObjectRef("b1", "documents/d1/a.md"), b"abc", "text/markdown")

    methods = [c[0] for c in calls]
    assert methods == ["POST", "PUT"]
    assert "/objects/buckets" in calls[0][1]
    body = json.loads(calls[1][2])
    assert base64.b64decode(body["data"]) == b"abc"


def test_the_bucket_travels_as_a_query_parameter(adapter, calls) -> None:
    adapter.put(ObjectRef("other", "a"), b"x", "text/plain")

    assert "bucket=other" in calls[1][1]


def test_a_non_ascii_key_is_percent_encoded_in_the_path(adapter, calls) -> None:
    adapter.put(ObjectRef("b1", "报告 (v2).md"), b"x", "text/plain")

    url = calls[1][1]
    assert "%E6%8A%A5" in url
    # The decoded name is what the gateway receives and MinIO stores.
    assert quote("报告 (v2).md", safe="/") in url


def test_a_slashed_key_keeps_its_separators(adapter, calls) -> None:
    adapter.put(ObjectRef("b1", "a/b/c.md"), b"x", "text/plain")

    assert "/objects/a/b/c.md" in calls[1][1]


def test_get_decodes_base64(adapter) -> None:
    assert adapter.get(ObjectRef("b1", "k")) == b"abc"


def test_a_read_above_the_inline_ceiling_uses_presign(monkeypatch) -> None:
    presigned: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "presign" in url:
            return httpx.Response(200, json={"url": "http://minio/big"})
        return httpx.Response(413, json={
            "error": "payload_too_large",
            "detail": {"size": 2097152,
                       "presign_endpoint": "/v1/objects/big/presign"}})

    client = StoreClient(base_url="https://store.test:8765",
                         token_provider=lambda: "t",
                         transport=httpx.MockTransport(handler))
    adapter = StoreObjectAdapter(client=client, bucket_default="b1")

    def fake_get(self, url, **kwargs):
        presigned.append(url)
        return httpx.Response(200, content=b"large-body",
                              request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.Client, "get", fake_get)

    assert adapter.get(ObjectRef("b1", "big")) == b"large-body"
    assert presigned == ["http://minio/big"]


def test_a_404_still_raises_for_a_missing_object() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": "not_found",
                                         "message": "no such key"})

    client = StoreClient(base_url="https://store.test:8765",
                         token_provider=lambda: "t",
                         transport=httpx.MockTransport(handler))
    adapter = StoreObjectAdapter(client=client, bucket_default="b1")

    with pytest.raises(UpstreamError) as exc:
        adapter.get(ObjectRef("b1", "missing"))

    assert exc.value.status == 404


def test_stat_reads_the_object_size_from_headers(adapter, calls) -> None:
    """HEAD answers with the object's own size, which is what callers compare."""
    stat = adapter.stat(ObjectRef("b1", "k"))

    assert (stat.key, stat.size, stat.content_type) == ("k", 3, "text/plain")
    assert calls[-1][0] == "HEAD"


def test_stat_reports_the_bucket_the_gateway_answered_for(adapter) -> None:
    """The response names the bucket it resolved, which may differ from ours."""
    assert adapter.stat(ObjectRef("b1", "k")).bucket == "b1"


def test_list_returns_object_info(adapter) -> None:
    items = adapter.list("b1", prefix="")

    assert [(i.key, i.size) for i in items] == [("k", 3), ("j", 4)]


def test_remove_reports_whether_the_key_existed(adapter) -> None:
    assert adapter.remove(ObjectRef("b1", "k")) is True


def test_remove_prefix_counts_the_removed_keys(adapter) -> None:
    assert adapter.remove_prefix("b1", "k/") == 2


def test_presign_returns_the_url(adapter) -> None:
    assert adapter.presign(ObjectRef("b1", "k")) == "http://minio/x"


def test_a_member_account_hides_the_presigned_url() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"method": "GET", "expires_in": 900})

    client = StoreClient(base_url="https://store.test:8765",
                         token_provider=lambda: "t",
                         transport=httpx.MockTransport(handler))
    adapter = StoreObjectAdapter(client=client, bucket_default="b1")

    with pytest.raises(UpstreamError, match="presign.url"):
        adapter.presign(ObjectRef("b1", "k"))


def test_an_illegal_key_never_reaches_the_network(adapter, calls) -> None:
    with pytest.raises(ValidationError, match="key"):
        adapter.put(ObjectRef("b1", "../x"), b"abc", "text/plain")

    assert calls == []


def test_put_file_reads_the_local_bytes(tmp_path) -> None:
    source = tmp_path / "a.md"
    source.write_bytes(b"disk")
    captured: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT" and not str(request.url).endswith("/buckets"):
            captured.append(request.content)
            return httpx.Response(200, json={"size": 4})
        return httpx.Response(200, json={"bucket": "b1"})

    client = StoreClient(base_url="https://store.test:8765",
                         token_provider=lambda: "t",
                         transport=httpx.MockTransport(handler))
    adapter = StoreObjectAdapter(client=client, bucket_default="b1")

    adapter.put_file(ObjectRef("b1", "a.md"), str(source), "text/markdown")

    assert base64.b64decode(json.loads(captured[-1])["data"]) == b"disk"
