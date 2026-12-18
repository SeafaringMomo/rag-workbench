#!/usr/bin/env python3
"""Authorize this workbench against the rag-store gateway (RFC 8628).

The gateway returns a short `user_code` and a verification URL; an operator
approves it once in any browser, and this script polls `/token` until the token
pair comes back. No password passes through this process and no HTML is parsed.

The pair is written to `RAG_STORE_TOKEN_FILE` (0600) in the shape `TokenStore`
expects, after which the service refreshes on its own.

Stdlib only, so it runs before the workbench's virtualenv is reachable.

    .venv/bin/python scripts/store_authorize.py

A gateway without the device grant is refused rather than worked around: the
consent form is the store's own surface, and scripting it from here would be a
second implementation of a flow the store owns. Upgrade the gateway instead.
"""
from __future__ import annotations

import argparse
import json
import os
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
    poll needs: `authorization_pending` is a normal answer, not a failure.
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
        with urllib.request.urlopen(
                urllib.request.Request(
                    base + "/.well-known/oauth-authorization-server"),
                context=context, timeout=15) as response:
            metadata = json.load(response)
    except (urllib.error.URLError, ValueError):
        return False
    return DEVICE_GRANT in (metadata.get("grant_types_supported") or [])


def _device_flow(base: str, client_id: str, scope: str,
                 context: ssl.SSLContext) -> dict:
    """Show a code, wait for approval, poll for the token."""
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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=_env_value("RAG_STORE_PUBLIC_URL"),
                        help="gateway base URL (default: RAG_STORE_PUBLIC_URL)")
    parser.add_argument("--ca", default=_env_value("RAG_STORE_CA_CERT"),
                        help="the gateway's CA certificate")
    parser.add_argument("--client-id", default=_env_value("RAG_STORE_CLIENT_ID",
                                                          "workbench"))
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
    if not _supports_device_grant(base, context):
        print("this gateway does not advertise the device grant "
              f"({DEVICE_GRANT}); upgrade rag-store so it can authorize a "
              "client without a browser", file=sys.stderr)
        return 2

    payload = _device_flow(base, args.client_id,
                           " ".join(args.scope or ["rag:read", "rag:write"]),
                           context)
    _write_tokens(args.token_file, payload)
    print(f"tokens written to {args.token_file} "
          f"(access {payload.get('expires_in', '?')}s, refresh stored)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
