"""The OAuth token the store client sends.

rag-store rotates the refresh token on every use: a second attempt to spend the
same one is refused. Two threads that both see a 401 therefore must not both
refresh -- the second would fail and, worse, the first would already have
invalidated the token it needs. `TokenStore` holds a lock and re-checks the file
inside it: whoever arrives second finds the token already replaced and uses it.

That lock only serialises one instance. The process builds a fresh `TokenStore`
every time the runtime is rebuilt, and the split and ingest services build their
own, so several instances -- in this process and in others -- share one file.
Each re-read the file before refreshing, but all of them re-read *before* the
first one wrote its rotation back, so all of them spent the same token: the
gateway rotated it three times, refused the last two with `invalid_grant`, and
the file ended up holding a refresh token the store no longer knew.

Refreshing therefore happens under an exclusive `flock` on `<token file>.lock`,
with the file re-read inside the lock and the new tokens written atomically
(temp file + `os.replace`, 0600). "Read, then write" is one critical section
across every process that shares the file.

The file holds the refresh token, so it is written 0600 and lives outside
`app_settings` (which the settings page can read).
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import threading
import time
from typing import Callable

logger = logging.getLogger(__name__)

# Refresh this long before expiry rather than waiting for the 401: a request
# that arrives just under the wire would otherwise fail once and retry.
REFRESH_MARGIN_SECONDS = 60


class TokenStore:
    """An access token that refreshes itself before it expires."""

    def __init__(self, path: str, refresh: Callable[[str], dict],
                 margin_seconds: int = REFRESH_MARGIN_SECONDS):
        self._path = path
        self._refresh = refresh
        self._margin = margin_seconds
        self._lock = threading.Lock()
        self._access = ""
        self._refresh_token = ""
        self._expires_at = 0.0
        self._loaded = False

    # -------------------------------------------------------------- public
    def access_token(self) -> str:
        """A token good for at least `margin_seconds` more."""
        with self._lock:
            self._load_locked()
            if self._access and time.time() < self._expires_at - self._margin:
                return self._access
            return self._refresh_locked()

    def invalidate(self) -> None:
        """Forget the cached access token; the next read refreshes.

        The forget is written through to the file under the same cross-process
        lock. A memory-only reset would be undone by `_refresh_locked`'s
        re-read, which is exactly what "the gateway refused this token" must
        not do -- and the 401 may have been seen by a different instance.
        """
        with self._lock, self._file_lock():
            self._load_locked()
            self._access = ""
            self._expires_at = 0.0
            self._save_locked()

    def seed(self, payload: dict) -> None:
        """Store a token obtained out of band (the authorization flow)."""
        with self._lock:
            self._apply_locked(payload)
            self._save_locked()

    # ------------------------------------------------------------- internal
    def _load_locked(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            with open(self._path, "r", encoding="utf-8") as handle:
                stored = json.load(handle)
        except (OSError, ValueError):
            return
        self._access = str(stored.get("access_token") or "")
        self._refresh_token = str(stored.get("refresh_token") or "")
        self._expires_at = float(stored.get("expires_at") or 0.0)

    def _refresh_locked(self) -> str:
        if not self._refresh_token:
            raise StoreReconnectNeeded(
                "no refresh token available; run the store authorization flow "
                "so the workbench can obtain one")
        # Read-modify-write under one cross-process lock. Re-reading inside it
        # is what makes the second caller reuse the rotation instead of
        # spending the token it just saw retired.
        with self._file_lock():
            self._loaded = False
            self._load_locked()
            if self._access and time.time() < self._expires_at - self._margin:
                return self._access
            if not self._refresh_token:
                raise StoreReconnectNeeded(
                    "the token file has no refresh token; re-run the store "
                    "authorization flow")

            payload = self._refresh(self._refresh_token)
            self._apply_locked(payload)
            self._save_locked()
        logger.info("store access token refreshed, valid for %ss",
                    max(0, int(self._expires_at - time.time())))
        return self._access

    def _apply_locked(self, payload: dict) -> None:
        access = str(payload.get("access_token") or "")
        if not access:
            raise StoreReconnectNeeded("the token endpoint returned no access token")
        self._access = access
        self._refresh_token = str(payload.get("refresh_token")
                                  or self._refresh_token or "")
        expires_in = payload.get("expires_in")
        self._expires_at = time.time() + float(expires_in or 3600)

    @contextlib.contextmanager
    def _file_lock(self):
        """Exclusive across processes: the rotation is a read-modify-write.

        `threading.Lock` cannot see another `TokenStore`, and there are several
        in one process plus one per service. Without this, each instance spends
        the same refresh token and the gateway refuses all but the first.
        """
        lock_path = f"{self._path}.lock"
        directory = os.path.dirname(lock_path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            finally:
                os.close(descriptor)

    def _save_locked(self) -> None:
        directory = os.path.dirname(self._path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        payload = {"access_token": self._access,
                   "refresh_token": self._refresh_token,
                   "expires_at": self._expires_at}
        # 0600 from the first write: the file holds a refresh token, which is
        # a credential. A concurrent reader must never see a half-written
        # file, so write a sibling and rename it into place.
        temporary = f"{self._path}.tmp.{os.getpid()}"
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                            0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        os.replace(temporary, self._path)  # atomic: readers see old or new


class StoreReconnectNeeded(RuntimeError):
    """The stored credentials cannot be used; a human must reconnect.

    Public because a caller has to be able to tell "the store is unreachable"
    from "the store is fine, but nobody has authorized this process yet" -- the
    second is not an outage and the message says what to run.
    """
