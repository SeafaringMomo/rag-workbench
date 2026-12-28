"""The authorization script uses the store's device grant, not a workaround.

The store owns its consent surface. A script here that scraped the consent form
would be a second implementation of a flow rag-store already provides, and would
break silently whenever that markup changed -- so the script refuses a gateway
without the device grant instead of falling back.

These live beside the storage adapters because the module writes the file
`token_store.py` reads: the writer and the reader must agree on one format.
"""
from __future__ import annotations

import json
import urllib.error

import pytest

from rag_storage.adapters.store import authorize


class _Reply:
    def __init__(self, payload):
        self._payload = payload

    def read(self):
        return json.dumps(self._payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _metadata(monkeypatch, grants):
    monkeypatch.setattr(authorize.urllib.request, "urlopen",
                        lambda *a, **k: _Reply({"grant_types_supported": grants}))


def test_the_device_grant_is_detected_from_the_metadata(monkeypatch) -> None:
    _metadata(monkeypatch, ["authorization_code", authorize.DEVICE_GRANT])

    assert authorize._supports_device_grant("https://x", None) is True


def test_a_gateway_without_the_device_grant_is_reported(monkeypatch) -> None:
    _metadata(monkeypatch, ["authorization_code", "refresh_token"])

    assert authorize._supports_device_grant("https://x", None) is False


def test_an_unreachable_metadata_endpoint_reports_no_device_grant(monkeypatch) -> None:
    def boom(*_a, **_k):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(authorize.urllib.request, "urlopen", boom)

    assert authorize._supports_device_grant("https://x", None) is False


def test_the_script_does_not_scrape_the_consent_form() -> None:
    """No fallback: a store without the grant must be upgraded, not emulated."""
    assert not hasattr(authorize, "_consent_flow")
    assert not hasattr(authorize, "_field")


def test_the_written_token_file_has_the_shape_token_store_reads(tmp_path) -> None:
    """The reader is `TokenStore`; a shape it cannot read is a broken install."""
    from rag_storage.adapters.store.token_store import TokenStore

    path = tmp_path / "tokens.json"

    authorize._write_tokens(str(path), {"access_token": "a", "refresh_token": "r",
                                        "expires_in": 3600})

    stored = json.loads(path.read_text())
    assert set(stored) == {"access_token", "refresh_token", "expires_at"}
    assert oct(path.stat().st_mode & 0o777) == "0o600"

    # And the real reader accepts it without asking for a reconnect.
    refreshed: list[str] = []
    store = TokenStore(str(path), refresh=lambda token: refreshed.append(token) or {})
    assert store.access_token() == "a"
    assert refreshed == [], "a written token must not need a refresh"


def test_a_gateway_without_the_device_grant_is_refused_before_any_flow(
        monkeypatch, tmp_path) -> None:
    """`authorize()` must stop, not fall back, so no token file is written."""
    _metadata(monkeypatch, ["authorization_code", "refresh_token"])
    target = tmp_path / "tokens.json"

    with pytest.raises(RuntimeError, match="device grant"):
        authorize.authorize(base="https://x", ca_cert="", client_id="c",
                            scope="rag:read", token_file=str(target))

    assert not target.exists()


def test_the_cli_defaults_to_settings_so_relative_paths_resolve(
        monkeypatch, tmp_path) -> None:
    """Defaults come from `settings`, not from parsing `.env` by hand.

    A standalone script that read `.env` itself resolved a relative
    `RAG_STORE_CA_CERT` against its own directory, so re-authorizing from
    another cwd failed to find the certificate. The module under `rag_storage`
    takes `settings`, whose path fields already resolve against the project
    root.
    """
    from rag_core.config import settings

    seen: dict = {}

    def fake_authorize(**kwargs):
        seen.update(kwargs)

    monkeypatch.setattr(authorize, "authorize", fake_authorize)

    code = authorize.main(["--scope", "rag:read"])

    assert code == 0
    assert seen["ca_cert"] == settings.rag_store_ca_cert
    assert seen["token_file"] == settings.rag_store_token_file
    assert seen["base"] == settings.gateway_base_url.rstrip("/")
    assert seen["client_id"] == settings.rag_store_client_id
