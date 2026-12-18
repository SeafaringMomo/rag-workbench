"""The authorization script uses the store's device grant, not a workaround.

The store owns its consent surface. A script here that scraped the consent form
would be a second implementation of a flow rag-store already provides, and would
break silently whenever that markup changed -- so the script refuses a gateway
without the device grant instead of falling back.
"""
from __future__ import annotations

import importlib.util
import json
import pathlib

import pytest

SCRIPT = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "store_authorize.py"


@pytest.fixture()
def script():
    spec = importlib.util.spec_from_file_location("store_authorize", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Reply:
    def __init__(self, payload):
        self._payload = payload

    def read(self):
        return json.dumps(self._payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _metadata(monkeypatch, script, grants):
    monkeypatch.setattr(script.urllib.request, "urlopen",
                        lambda *a, **k: _Reply({"grant_types_supported": grants}))


def test_the_device_grant_is_detected_from_the_metadata(script, monkeypatch) -> None:
    _metadata(monkeypatch, script, ["authorization_code", script.DEVICE_GRANT])
    assert script._supports_device_grant("https://x", None) is True


def test_a_gateway_without_the_device_grant_is_reported(script, monkeypatch) -> None:
    _metadata(monkeypatch, script, ["authorization_code", "refresh_token"])
    assert script._supports_device_grant("https://x", None) is False


def test_an_unreachable_metadata_endpoint_reports_no_device_grant(
        script, monkeypatch) -> None:
    def boom(*_a, **_k):
        raise script.urllib.error.URLError("connection refused")

    monkeypatch.setattr(script.urllib.request, "urlopen", boom)

    assert script._supports_device_grant("https://x", None) is False


def test_the_script_no_longer_scrapes_the_consent_form(script) -> None:
    """No fallback: a store without the grant must be upgraded, not emulated."""
    assert not hasattr(script, "_consent_flow")
    assert not hasattr(script, "_field")


def test_the_written_token_file_has_the_shape_token_store_reads(
        script, tmp_path) -> None:
    path = tmp_path / "tokens.json"

    script._write_tokens(str(path), {"access_token": "a", "refresh_token": "r",
                                     "expires_in": 3600})

    stored = json.loads(path.read_text())
    assert set(stored) == {"access_token", "refresh_token", "expires_at"}
    assert oct(path.stat().st_mode & 0o777) == "0o600"
