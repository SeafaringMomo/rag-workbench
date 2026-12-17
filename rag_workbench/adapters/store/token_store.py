"""The OAuth token the store client sends.

rag-store rotates the refresh token on every use: a second attempt to spend the
same one is refused. Two threads that both see a 401 therefore must not both
refresh -- the second would fail and, worse, the first would already have
invalidated the token it needs. `TokenStore` holds a lock and re-checks the file
inside it: whoever arrives second finds the token already replaced and uses it.

The file holds the refresh token, so it is written 0600 and lives outside
`app_settings` (which the settings page can read).
"""
from __future__ import annotations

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
        """Forget the cached access token; the next read refreshes."""
        with self._lock:
            self._load_locked()
            self._access = ""
            self._expires_at = 0.0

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
        # Re-read: another process may have rotated the token while we waited
        # for the lock. Spending a stale refresh token is a hard failure.
        before = self._refresh_token
        self._loaded = False
        self._load_locked()
        if self._refresh_token != before and self._access \
                and time.time() < self._expires_at - self._margin:
            return self._access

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

    def _save_locked(self) -> None:
        directory = os.path.dirname(self._path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        payload = {"access_token": self._access,
                   "refresh_token": self._refresh_token,
                   "expires_at": self._expires_at}
        # 0600 from the first write: the file holds a refresh token, which is
        # a credential. `os.open` sets the mode at creation; `chmod` covers a
        # pre-existing file.
        descriptor = os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                            0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        try:
            os.chmod(self._path, 0o600)
        except OSError:
            logger.warning("could not chmod the token file %s", self._path)


class StoreReconnectNeeded(RuntimeError):
    """The stored credentials cannot be used; a human must reconnect.

    Public because a caller has to be able to tell "the store is unreachable"
    from "the store is fine, but nobody has authorized this process yet" -- the
    second is not an outage and the message says what to run.
    """
