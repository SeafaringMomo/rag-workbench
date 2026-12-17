#!/usr/bin/env python3
"""Authorize this workbench against the rag-store gateway (OAuth 2.1 + PKCE).

The gateway has no device-code grant, so a client has to drive the consent page
itself. This script does it without a browser: it starts `/authorize`, reads the
`request_id` out of the consent form, POSTs the operator's username and
password to `/authorize/consent`, and reads the `code` out of the redirect the
gateway answers with. The pair is written to `RAG_STORE_TOKEN_FILE` (0600) in
the shape `TokenStore` expects, after which the process refreshes on its own.

Stdlib only, so it runs before the workbench's virtualenv is reachable.

    .venv/bin/python scripts/store_authorize.py --username admin

The password is prompted for, not taken from a flag: a command-line secret is
in the shell history and in `ps`.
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
import urllib.parse
import urllib.request
from pathlib import Path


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


def _post_form(url: str, form: dict, context: ssl.SSLContext) -> dict:
    request = urllib.request.Request(
        url, data=urllib.parse.urlencode(form).encode(),
        headers={"content-type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(request, context=context, timeout=30) as response:
        return json.load(response)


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
                        help="must be registered for the client on the gateway")
    parser.add_argument("--username", required=True,
                        help="a gateway account (admin for the first run)")
    parser.add_argument("--scope", action="append", default=None)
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
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(8)
    authorize = f"{base}/authorize?" + urllib.parse.urlencode({
        "response_type": "code", "client_id": args.client_id,
        "redirect_uri": args.redirect_uri, "code_challenge": challenge,
        "code_challenge_method": "S256", "state": state,
        "scope": " ".join(args.scope or ["rag:read", "rag:write"])})

    # `/authorize` answers 302; urllib follows it to the consent page, which is
    # the HTML this flow needs -- there is no callback server to receive a code,
    # so the code is read off the redirect the consent POST produces instead.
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
        "request_id": _field(html, "request_id"), "username": args.username,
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

    payload = _post_form(f"{base}/token", {
        "grant_type": "authorization_code", "code": _code_from_location(location),
        "redirect_uri": args.redirect_uri, "client_id": args.client_id,
        "code_verifier": verifier}, context)
    _write_tokens(args.token_file, payload)
    print(f"tokens written to {args.token_file} "
          f"(access {payload.get('expires_in', '?')}s, refresh stored)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
