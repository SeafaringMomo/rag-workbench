#!/usr/bin/env python3
"""Authorize this workbench against the rag-store gateway (OAuth 2.1 + PKCE).

Run once per machine. It prints an approve URL, takes the `code` the redirect
gives back, exchanges it at `/token`, and writes the pair to
`RAG_STORE_TOKEN_FILE` (0600) in the shape `TokenStore` expects -- after that
the process refreshes on its own.

Stdlib only, so it works before the workbench's virtualenv is reachable.

    .venv/bin/python scripts/store_authorize.py

Values come from `.env` (`RAG_STORE_PUBLIC_URL`, `RAG_STORE_CLIENT_ID`,
`RAG_STORE_CA_CERT`, `RAG_STORE_TOKEN_FILE`); each can be overridden by a flag.
The redirect URI must be registered for the client on the gateway side.
"""
from __future__ import annotations

import argparse
import base64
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


def _post_form(url: str, form: dict, cafile: str) -> dict:
    context = (ssl.create_default_context(cafile=cafile) if cafile
               else ssl.create_default_context())
    request = urllib.request.Request(
        url, data=urllib.parse.urlencode(form).encode(),
        headers={"content-type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(request, context=context, timeout=30) as response:
        return json.load(response)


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

    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    authorize = f"{base}/authorize?" + urllib.parse.urlencode({
        "response_type": "code", "client_id": args.client_id,
        "redirect_uri": args.redirect_uri, "code_challenge": challenge,
        "code_challenge_method": "S256", "state": secrets.token_urlsafe(8),
        "scope": " ".join(args.scope or ["rag:read", "rag:write"])})

    print("Open this URL, approve, then paste the 'code' from the redirect:")
    print(authorize)
    code = input("code: ").strip()
    if not code:
        print("no code given", file=sys.stderr)
        return 1

    payload = _post_form(f"{base}/token", {
        "grant_type": "authorization_code", "code": code,
        "redirect_uri": args.redirect_uri, "client_id": args.client_id,
        "code_verifier": verifier}, args.ca)
    _write_tokens(args.token_file, payload)
    print(f"tokens written to {args.token_file}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
