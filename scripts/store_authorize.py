#!/usr/bin/env python3
"""Authorize this workbench against the rag-store gateway.

The primary path is the device-code grant (RFC 8628): the gateway returns a
short `user_code` and a verification URL, an operator approves it once in any
browser, and this script polls `/token` until a token pair comes back. No HTML
is parsed and no password passes through this process.

If the gateway predates the device grant, the script falls back to driving the
consent form directly: start `/authorize`, read the form's `request_id`, POST
the operator's username and password, and read the `code` off the redirect. That
path depends on the form's markup, which is why it is the fallback.

Either way the pair is written to `RAG_STORE_TOKEN_FILE` (0600) in the shape
`TokenStore` expects, after which the process refreshes on its own.

Stdlib only, so it runs before the workbench's virtualenv is reachable.

    .venv/bin/python scripts/store_authorize.py

The fallback prompts for the password; it is never taken from a flag, because a
command-line secret lands in the shell history and in `ps`.
"""
from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import json
import os
import secrets
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"


def _env_value(key: str, default: str = "") -> str:
    """Read `.env` without importing the application (and its dependencies)."""
    path = Path(__file__).resolve().parent.parent / ".env"
    if not path.is_file():
        return os.getenv(key, default)
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith(f"{key}="):
            return line.split("=", 1)[1].strip()
    return os.getenv(key, default)


def _ssl_context(cafile: str) -> ssl.SSLContext:
    return (ssl.create_default_context(cafile=cafile) if cafile
            else ssl.create_default_context())


def _post_form(url: str, form: dict, context: ssl.SSLContext,
               *, allow_error: bool = False) -> tuple[int, dict]:
    """POST a form; return `(status, JSON)`.

    `allow_error` returns the error envelope instead of raising, which the
    device-flow poll needs (`authorization_pending` is a normal answer).
    """
    request = urllib.request.Request(
        url, data=urllib.parse.urlencode(form).encode(),
        headers={"content-type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(request, context=context, timeout=30) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as exc:
        if not allow_error:
            raise
        try:
            return exc.code, json.load(exc)
        except ValueError:
            return exc.code, {"error": "http_error", "error_description": str(exc)}


def _get(url: str, context: ssl.SSLContext) -> str:
    """Fetch a page, following redirects; the consent page is one hop away."""
    request = urllib.request.Request(url, headers={"accept": "text/html"})
    with urllib.request.urlopen(request, context=context, timeout=30) as response:
        return response.read().decode("utf-8", "replace")


def _field(html: str, name: str) -> str:
    marker = f'name="{name}" value="'
    if marker not in html:
        raise RuntimeError(f"the consent page has no {name} field; "
                           "the gateway's form markup changed")
    return html.split(marker, 1)[1].split('"', 1)[0]


def _code_from_location(location: str) -> str:
    query = urllib.parse.parse_qs(urllib.parse.urlparse(location).query)
    if query.get("error"):
        raise RuntimeError(f"the gateway refused the request: "
                           f"{query['error'][0]} {query.get('error_description', [''])[0]}")
    code = (query.get("code") or [""])[0]
    if not code:
        raise RuntimeError(f"the redirect carried no code: {location}")
    return code


def _write_tokens(path: str, payload: dict) -> None:
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    stored = {"access_token": payload["access_token"],
              "refresh_token": payload.get("refresh_token", ""),
              "expires_at": time.time() + float(payload.get("expires_in") or 3600)}
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(stored, handle)
    os.chmod(path, 0o600)


def _supports_device_grant(base: str, context: ssl.SSLContext) -> bool:
    try:
        metadata = json.load(urllib.request.urlopen(
            urllib.request.Request(base + "/.well-known/oauth-authorization-server"),
            context=context, timeout=15))
    except (urllib.error.URLError, ValueError):
        return False
    return DEVICE_GRANT in (metadata.get("grant_types_supported") or [])


def _device_flow(base: str, client_id: str, scope: str,
                 context: ssl.SSLContext) -> dict:
    """RFC 8628: show a code, wait for approval, poll for the token."""
    status, start = _post_form(f"{base}/device_authorization",
                               {"client_id": client_id, "scope": scope}, context)
    if status >= 400:
        raise RuntimeError(f"device authorization refused: {start.get('error')} "
                           f"{start.get('error_description', '')}")
    print("Approve this client in a browser:")
    print(f"  open: {start['verification_uri_complete']}")
    print(f"  code: {start['user_code']}")
    print(f"Waiting for approval (expires in {start['expires_in']}s)...")

    deadline = time.time() + float(start["expires_in"])
    interval = float(start.get("interval") or 5)
    while time.time() < deadline:
        time.sleep(interval)
        status, payload = _post_form(f"{base}/token", {
            "grant_type": DEVICE_GRANT, "device_code": start["device_code"],
            "client_id": client_id}, context, allow_error=True)
        if status < 400:
            return payload
        error = payload.get("error")
        if error == "authorization_pending":
            continue
        if error == "slow_down":
            interval += 5
            continue
        raise RuntimeError(f"device flow ended: {error} "
                           f"{payload.get('error_description', '')}")
    raise RuntimeError("the device code expired before it was approved")


def _consent_flow(base: str, client_id: str, redirect_uri: str, scope: str,
                  username: str, context: ssl.SSLContext) -> dict:
    """Fallback for a gateway without the device grant: drive the consent form."""
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    authorize = f"{base}/authorize?" + urllib.parse.urlencode({
        "response_type": "code", "client_id": client_id,
        "redirect_uri": redirect_uri, "code_challenge": challenge,
        "code_challenge_method": "S256", "state": secrets.token_urlsafe(8),
        "scope": scope})
    html = _get(authorize, context)

    # `urllib` follows the 303 to `redirect_uri` and fails to connect, since no
    # callback server is listening; the Location header on that error is the
    # answer we want, so the POST is issued with redirects disabled.
    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *_args, **_kwargs):
            return None

    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=context), _NoRedirect)
    password = os.getenv("RAG_STORE_PASSWORD") or getpass.getpass("password: ")
    form = urllib.parse.urlencode({
        "request_id": _field(html, "request_id"), "username": username,
        "password": password, "decision": "approve"}).encode()
    try:
        opener.open(urllib.request.Request(
            f"{base}/authorize/consent", data=form,
            headers={"content-type": "application/x-www-form-urlencoded"}),
            timeout=30)
        raise RuntimeError("the consent POST returned no redirect")
    except urllib.error.HTTPError as exc:
        location = exc.headers.get("location") or ""
        if not location:
            raise

    status, payload = _post_form(f"{base}/token", {
        "grant_type": "authorization_code", "code": _code_from_location(location),
        "redirect_uri": redirect_uri, "client_id": client_id,
        "code_verifier": verifier}, context)
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=_env_value("RAG_STORE_PUBLIC_URL"),
                        help="gateway base URL (default: RAG_STORE_PUBLIC_URL)")
    parser.add_argument("--ca", default=_env_value("RAG_STORE_CA_CERT"),
                        help="the gateway's CA certificate")
    parser.add_argument("--client-id", default=_env_value("RAG_STORE_CLIENT_ID",
                                                          "workbench"))
    parser.add_argument("--redirect-uri",
                        default=_env_value("RAG_STORE_REDIRECT_URI",
                                           "http://127.0.0.1:1579/oauth/callback"),
                        help="fallback flow only; must be registered on the gateway")
    parser.add_argument("--username", default="admin",
                        help="fallback flow only: the account that approves")
    parser.add_argument("--scope", action="append", default=None)
    parser.add_argument("--consent", action="store_true",
                        help="force the consent-form flow even if the device "
                             "grant is available")
    parser.add_argument("--token-file",
                        default=_env_value("RAG_STORE_TOKEN_FILE",
                                           "data/store-tokens.json"))
    args = parser.parse_args()

    base = args.url.rstrip("/")
    if not base:
        host = _env_value("RAG_STORE_GATEWAY_HOST", "127.0.0.1")
        port = _env_value("RAG_STORE_GATEWAY_PORT", "8765")
        base = f"https://{host}:{port}"
    elif not base.startswith("http"):
        base = f"https://{base}"

    context = _ssl_context(args.ca)
    scope = " ".join(args.scope or ["rag:read", "rag:write"])

    if not args.consent and _supports_device_grant(base, context):
        payload = _device_flow(base, args.client_id, scope, context)
    else:
        payload = _consent_flow(base, args.client_id, args.redirect_uri, scope,
                                args.username, context)

    _write_tokens(args.token_file, payload)
    print(f"tokens written to {args.token_file} "
          f"(access {payload.get('expires_in', '?')}s, refresh stored)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
