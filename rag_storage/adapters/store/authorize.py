"""Authorize this workbench against the rag-store gateway (RFC 8628).

The gateway's `oauth` mode has no static token, so a client has to prove itself
once. The device grant is the one flow that needs no browser on this machine and
no callback server: the gateway returns a short `user_code`, an operator approves
it in any browser, and this process polls `/token` until the pair comes back.

Where this lives and why:

- It writes **the token file `TokenStore` reads** (`RAG_STORE_TOKEN_FILE`,
  0600, the `{access_token, refresh_token, expires_at}` shape). That file's
  format is defined in `token_store.py` next door, so the writer and the reader
  are one module apart instead of two repositories.
- It takes its gateway URL, CA and client id from `rag_core.config.settings`,
  the same source every other process uses. A relative `RAG_STORE_CA_CERT` in
  `.env` therefore resolves against the project root here too, which is what a
  standalone script that parsed `.env` itself could not do.
- It refuses a gateway without the device grant rather than scraping the consent
  form. The consent form is the store's own surface; driving it from here would
  be a second implementation of a flow rag-store owns, and it would break
  silently whenever that markup changed.

Run it as `rag-store-authorize` (after install) or
`python -m rag_storage.adapters.store.authorize`. Both refresh the token on
their own afterwards; re-run this only when the refresh token stops working
(the gateway was reset, the client was re-registered, or the token file was
deleted).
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
from typing import Callable

DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"


def _ssl_context(cafile: str) -> ssl.SSLContext:
    """The gateway's trust anchor, or the system roots when none is configured.

    An empty path means "the usual roots", never "verify nothing": disabling
    verification is a deliberate choice a caller makes by passing a CA it trusts.
    """
    return (ssl.create_default_context(cafile=cafile) if cafile
            else ssl.create_default_context())


def _post_form(url: str, form: dict, context: ssl.SSLContext,
               *, allow_error: bool = False) -> tuple[int, dict]:
    """POST a form; return `(status, JSON)`.

    `allow_error` returns the error envelope instead of raising, which the poll
    needs: `authorization_pending` is a normal answer, not a failure.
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
    """Write the file `TokenStore` reads, atomically and 0600.

    The shape is `token_store.py`'s: `expires_at` is an absolute epoch computed
    once, so the reader never has to know when the token was issued.
    """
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


def _supports_device_grant(base: str, context: ssl.SSLContext | None) -> bool:
    """Whether the gateway advertises the device grant.

    Any transport failure is "no": the caller refuses the run rather than
    attempting a flow the gateway will not complete.
    """
    try:
        with urllib.request.urlopen(
                urllib.request.Request(
                    base + "/.well-known/oauth-authorization-server"),
                context=context, timeout=15) as response:
            metadata = json.load(response)
    except (urllib.error.URLError, ValueError, OSError):
        return False
    return DEVICE_GRANT in (metadata.get("grant_types_supported") or [])


def _device_flow(base: str, client_id: str, scope: str,
                 context: ssl.SSLContext,
                 *, sleep: Callable = time.sleep) -> dict:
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
        sleep(interval)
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


def authorize(*, base: str, ca_cert: str, client_id: str, scope: str,
              token_file: str) -> None:
    """Run the flow and write the token file. Raises on every failure."""
    context = _ssl_context(ca_cert)
    if not _supports_device_grant(base, context):
        raise RuntimeError(
            f"this gateway does not advertise the device grant "
            f"({DEVICE_GRANT}); upgrade rag-store so a client can be authorized "
            "without a browser")
    payload = _device_flow(base, client_id, scope, context)
    _write_tokens(token_file, payload)
    print(f"tokens written to {token_file} "
          f"(access {payload.get('expires_in', '?')}s, refresh stored)")


def main(argv: list[str] | None = None) -> int:
    """CLI entry point; every default comes from `settings` (`.env`)."""
    from rag_core.config import settings

    parser = argparse.ArgumentParser(
        description="Authorize this workbench against the rag-store gateway "
                    "(RFC 8628 device grant). Defaults come from `.env`.")
    parser.add_argument("--url", default=settings.gateway_base_url,
                        help="gateway base URL (default: RAG_STORE_PUBLIC_URL "
                             "or RAG_STORE_GATEWAY_HOST:PORT)")
    parser.add_argument("--ca", default=settings.rag_store_ca_cert,
                        help="the gateway's CA certificate "
                             "(default: RAG_STORE_CA_CERT)")
    parser.add_argument("--client-id", default=settings.rag_store_client_id,
                        help="registered client id (default: RAG_STORE_CLIENT_ID)")
    parser.add_argument("--scope", action="append", default=None,
                        help="repeatable; default rag:read rag:write")
    parser.add_argument("--token-file", default=settings.rag_store_token_file,
                        help="where to write the token pair "
                             "(default: RAG_STORE_TOKEN_FILE)")
    args = parser.parse_args(argv)

    base = (args.url or "").rstrip("/")
    if not base:
        print("no gateway URL: set RAG_STORE_PUBLIC_URL or pass --url",
              file=sys.stderr)
        return 1
    try:
        authorize(base=base, ca_cert=args.ca, client_id=args.client_id,
                  scope=" ".join(args.scope or ["rag:read", "rag:write"]),
                  token_file=args.token_file)
    except (RuntimeError, urllib.error.URLError, OSError) as exc:
        print(f"authorization failed: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
