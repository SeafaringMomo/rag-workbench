"""The direct object adapter, exercised against a fake MinIO client.

The adapter keeps the two behaviours the existing direct path relies on: a
write establishes its bucket (the SDK, unlike a bare S3 server, does not care,
but the store path requires it and both must behave the same), and an illegal
key is refused before a client is even constructed.
"""
from __future__ import annotations

import io

import pytest

from rag_workbench.adapters.direct.objects import DirectObjectAdapter
from rag_workbench.ports.errors import NotSupported, ValidationError
from rag_workbench.ports.objects import ObjectRef


class FakeMinio:
    def __init__(self):
        self.buckets: dict[str, dict[str, bytes]] = {}
        self.created: list[str] = []
        self.calls: list[str] = []

    def bucket_exists(self, name):
        return name in self.buckets

    def make_bucket(self, name):
        self.created.append(name)
        self.buckets[name] = {}

    def put_object(self, bucket, key, data, length, content_type):
        self.calls.append("put_object")
        self.buckets[bucket][key] = data.read()

    def fput_object(self, bucket, key, path, content_type):
        self.calls.append("fput_object")
        with open(path, "rb") as handle:
            self.buckets[bucket][key] = handle.read()

    def get_object(self, bucket, key):
        payload = self.buckets[bucket][key]

        class Response:
            def read(self): return payload
            def close(self): pass
            def release_conn(self): pass

        return Response()

    def stat_object(self, bucket, key):
        from types import SimpleNamespace
        payload = self.buckets[bucket][key]
        return SimpleNamespace(size=len(payload),
                               content_type="application/octet-stream")

    def remove_object(self, bucket, key):
        self.buckets[bucket].pop(key, None)

    def list_objects(self, bucket, prefix="", recursive=True):
        from types import SimpleNamespace
        for key in sorted(self.buckets[bucket]):
            if key.startswith(prefix):
                yield SimpleNamespace(object_name=key,
                                      size=len(self.buckets[bucket][key]))


@pytest.fixture()
def store():
    return FakeMinio()


@pytest.fixture()
def adapter(store):
    return DirectObjectAdapter(bucket_default="b1", client_factory=lambda: store)


def test_put_creates_the_bucket_first(adapter, store) -> None:
    stat = adapter.put(ObjectRef(bucket="b1", key="documents/d1/a.md"),
                       b"body", "text/markdown")

    assert store.created == ["b1"]
    assert stat.size == 4
    assert stat.bucket == "b1"
    assert store.buckets["b1"]["documents/d1/a.md"] == b"body"


def test_put_into_a_second_bucket_ensures_it_too(adapter, store) -> None:
    adapter.put(ObjectRef("b1", "a"), b"x", "text/plain")
    adapter.put(ObjectRef("b2", "a"), b"y", "text/plain")

    assert store.created == ["b1", "b2"]


def test_put_does_not_cache_the_bucket_between_writes(adapter, store) -> None:
    """A bucket removed between two writes must not be assumed present."""
    adapter.put(ObjectRef("b1", "a"), b"x", "text/plain")
    del store.buckets["b1"]

    adapter.put(ObjectRef("b1", "b"), b"y", "text/plain")

    assert store.created == ["b1", "b1"]


def test_put_file_reads_from_disk(adapter, store, tmp_path) -> None:
    source = tmp_path / "a.md"
    source.write_bytes(b"from-disk")

    adapter.put_file(ObjectRef("b1", "k"), str(source), "text/markdown")

    assert store.buckets["b1"]["k"] == b"from-disk"


def test_get_round_trips_the_bytes(adapter) -> None:
    adapter.put(ObjectRef("b1", "k"), "中文".encode(), "text/plain")

    assert adapter.get(ObjectRef("b1", "k")).decode() == "中文"


def test_stat_reports_size_without_reading_the_body(adapter, store) -> None:
    adapter.put(ObjectRef("b1", "k"), b"12345", "text/plain")
    store.calls.clear()

    stat = adapter.stat(ObjectRef("b1", "k"))

    assert stat.size == 5
    assert store.calls == []


def test_list_returns_sorted_object_info(adapter) -> None:
    adapter.put(ObjectRef("b1", "p/b"), b"x", "text/plain")
    adapter.put(ObjectRef("b1", "p/a"), b"yy", "text/plain")

    items = adapter.list("b1", prefix="p/")

    assert [(i.key, i.size) for i in items] == [("p/a", 2), ("p/b", 1)]


def test_list_only_returns_the_prefix(adapter) -> None:
    adapter.put(ObjectRef("b1", "p/a"), b"x", "text/plain")
    adapter.put(ObjectRef("b1", "q/b"), b"y", "text/plain")

    assert [i.key for i in adapter.list("b1", prefix="p/")] == ["p/a"]


def test_remove_reports_whether_the_key_existed(adapter) -> None:
    adapter.put(ObjectRef("b1", "k"), b"x", "text/plain")

    assert adapter.remove(ObjectRef("b1", "k")) is True
    assert adapter.remove(ObjectRef("b1", "k")) is False


def test_remove_prefix_counts_the_removed_keys(adapter) -> None:
    adapter.put(ObjectRef("b1", "p/a"), b"x", "text/plain")
    adapter.put(ObjectRef("b1", "p/b"), b"y", "text/plain")
    adapter.put(ObjectRef("b1", "q/c"), b"z", "text/plain")

    assert adapter.remove_prefix("b1", "p/") == 2
    assert [i.key for i in adapter.list("b1")] == ["q/c"]


def test_an_illegal_key_is_rejected_before_the_client_is_touched(store) -> None:
    built: list[object] = []

    def factory():
        built.append(store)
        return store

    adapter = DirectObjectAdapter(bucket_default="b1", client_factory=factory)

    with pytest.raises(ValidationError, match="key"):
        adapter.put(ObjectRef("b1", "../escape"), b"x", "text/plain")

    assert built == []


def test_presign_raises_not_supported(adapter) -> None:
    """There is no signing gateway on the direct path."""
    with pytest.raises(NotSupported, match="presign"):
        adapter.presign(ObjectRef("b1", "k"))
