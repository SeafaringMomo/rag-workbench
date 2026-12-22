"""One refresh token, one refresh — even across several TokenStore instances.

rag-store rotates the refresh token on every use and invalidates the old one
immediately (API.md: "旧 refresh token 立即失效（轮换）"). A second attempt to
spend the same one is refused with `invalid_grant`.

`TokenStore` held a `threading.Lock`, which only serialises threads that share
the instance. The process builds a *new* instance whenever the runtime is
rebuilt (a settings change, a test that flips STORAGE_BACKEND), and the split
and ingest services build their own. Each one re-read the same refresh token
from the file and rotated it in turn: the logs show every refresh burst as
exactly three, 18ms apart. The first succeeded, the others spent a token the
gateway had already retired — and when that happened the file was left holding
a refresh token the store no longer knew.
"""
from __future__ import annotations

import json
import threading

import pytest

from rag_workbench.adapters.store.token_store import TokenStore


class Gateway:
    """Stands in for `/token`: one refresh token, rotated on every use."""

    def __init__(self):
        self.refresh_token = "r0"
        self.spent: list[str] = []
        self.calls = 0

    def refresh(self, token: str) -> dict:
        import time
        self.calls += 1
        time.sleep(0.02)  # a real HTTP round trip; makes the write-back window real
        if token != self.refresh_token:
            raise AssertionError(f"stale refresh token spent: {token!r}")
        self.spent.append(token)
        self.refresh_token = f"r{len(self.spent)}"
        return {"access_token": f"a{len(self.spent)}",
                "refresh_token": self.refresh_token,
                "expires_in": 3600}


def _seed(path, gateway):
    path.write_text(json.dumps({"access_token": "a0",
                                "refresh_token": gateway.refresh_token,
                                "expires_at": 0}))  # already expired


def test_two_stores_on_one_file_refresh_once(tmp_path) -> None:
    """The second store must reuse what the first one just obtained."""
    gateway = Gateway()
    path = tmp_path / "tokens.json"
    _seed(path, gateway)
    first = TokenStore(str(path), gateway.refresh)
    second = TokenStore(str(path), gateway.refresh)

    assert first.access_token() == "a1"
    assert second.access_token() == "a1"

    assert gateway.calls == 1, "the second store spent an already-rotated token"


def test_stores_refreshing_concurrently_do_not_race(tmp_path) -> None:
    """Rebuilding the runtime mid-flight must not burn the refresh token."""
    gateway = Gateway()
    path = tmp_path / "tokens.json"
    _seed(path, gateway)
    stores = [TokenStore(str(path), gateway.refresh) for _ in range(3)]
    results: list[str] = []
    start = threading.Barrier(len(stores))

    def take(store):
        start.wait()
        results.append(store.access_token())

    threads = [threading.Thread(target=take, args=(s,)) for s in stores]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert gateway.calls == 1, f"refreshed {gateway.calls} times for one token"
    assert len(set(results)) == 1, results


def test_concurrent_stores_on_one_file_spend_the_token_once(tmp_path) -> None:
    """The race has to be threaded, because the window is inside the refresh.

    Each instance re-reads the file before refreshing, but they all re-read
    *before* the first one has written its rotation back. With a realistic
    network delay, all three see `r0`, all three spend it, and the store
    refuses the last two with `invalid_grant` ("refresh token does not exist").
    That is the burst in the logs: three refreshes, 18ms apart, and a token
    file left holding a refresh token the gateway no longer knows.
    """
    gateway = Gateway()
    path = tmp_path / "tokens.json"
    _seed(path, gateway)
    stores = [TokenStore(str(path), gateway.refresh) for _ in range(3)]
    start = threading.Barrier(len(stores))
    failures: list[Exception] = []

    def take(store):
        start.wait()
        try:
            store.access_token()
        except Exception as exc:   # noqa: BLE001 - the failure is the assertion
            failures.append(exc)

    threads = [threading.Thread(target=take, args=(s,)) for s in stores]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert failures == [], [str(f) for f in failures]
    assert gateway.calls == 1, f"refreshed {gateway.calls} times for one token"
