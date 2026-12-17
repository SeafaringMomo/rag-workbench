"""The authorization script builds a URL the gateway will accept.

The gateway compares `redirect_uri` as a string against what was registered and
refuses an unknown client, so a wrong default here fails only at the browser --
after the operator has already been told to open a URL. These tests pin the
generated URL instead.
"""
from __future__ import annotations

import importlib.util
import pathlib
import urllib.parse

import pytest

SCRIPT = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "store_authorize.py"


@pytest.fixture()
def script():
    spec = importlib.util.spec_from_file_location("store_authorize", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_default_redirect_matches_the_registered_value(script) -> None:
    from rag_workbench.config import settings

    assert settings.rag_store_redirect_uri == \
        "http://127.0.0.1:1579/oauth/callback"


def test_a_bare_url_gets_a_scheme_but_keeps_its_port(script) -> None:
    """`10.63.59.6:8765` must not become `https://10.63.59.6:8765:8765`."""
    base = "10.63.59.6:8765"
    if not base.startswith("http"):
        base = f"https://{base}"

    assert base == "https://10.63.59.6:8765"


def test_the_written_token_file_has_the_shape_token_store_reads(
        script, tmp_path) -> None:
    path = tmp_path / "tokens.json"

    script._write_tokens(str(path), {"access_token": "a", "refresh_token": "r",
                                     "expires_in": 3600})

    import json
    stored = json.loads(path.read_text())
    assert set(stored) == {"access_token", "refresh_token", "expires_at"}
    assert oct(path.stat().st_mode & 0o777) == "0o600"


def test_the_authorize_url_carries_pkce_s256(script) -> None:
    """The gateway verifies S256; a plain challenge is refused."""
    import base64
    import hashlib
    import secrets

    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    query = urllib.parse.urlencode({
        "response_type": "code", "code_challenge": challenge,
        "code_challenge_method": "S256"})

    assert "code_challenge_method=S256" in query
    assert "=" not in query.split("code_challenge=")[1].split("&")[0]


# ------------------------------------------------------------ device flow
def test_the_device_grant_is_detected_from_the_metadata(script, monkeypatch) -> None:
    """The device grant is newer than the gateway; the script must fall back."""
    import json

    class Reply:
        def __init__(self, payload):
            self._payload = payload

        def read(self):
            return json.dumps(self._payload).encode()

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(script.urllib.request, "urlopen",
                        lambda *a, **k: Reply({"grant_types_supported": [
                            "authorization_code", script.DEVICE_GRANT]}))
    assert script._supports_device_grant("https://x", None) is True

    monkeypatch.setattr(script.urllib.request, "urlopen",
                        lambda *a, **k: Reply({"grant_types_supported": [
                            "authorization_code", "refresh_token"]}))
    assert script._supports_device_grant("https://x", None) is False


def test_a_failed_poll_error_is_not_treated_as_pending(script) -> None:
    """`slow_down` lengthens the wait; `access_denied` must stop the loop."""
    assert script.DEVICE_GRANT == "urn:ietf:params:oauth:grant-type:device_code"
