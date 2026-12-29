"""`SERVICE_TOKEN` must actually be checked, not just sent.

The control plane has always put the token in a header; the services ignored
it. The README read as if an empty value restricted callers to the local host,
which was never true. With a token configured, every request must now carry it.
"""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from rag_core.webui import SERVICE_TOKEN_HEADER, install_service_token


def _app(token: str) -> FastAPI:
    app = FastAPI()

    @app.get("/v1/healthz")
    def healthz() -> dict:
        return {"ok": True}

    @app.get("/v1/jobs")
    def jobs() -> dict:
        return {"jobs": []}

    install_service_token(app, token)
    return app


def test_a_request_without_the_token_is_refused() -> None:
    client = TestClient(_app("secret"))

    assert client.get("/v1/jobs").status_code == 401


def test_a_request_with_the_wrong_token_is_refused() -> None:
    client = TestClient(_app("secret"))

    assert client.get("/v1/jobs", headers={SERVICE_TOKEN_HEADER: "other"}).status_code == 401


def test_the_right_token_is_served() -> None:
    client = TestClient(_app("secret"))

    response = client.get("/v1/jobs", headers={SERVICE_TOKEN_HEADER: "secret"})

    assert response.status_code == 200
    assert response.json() == {"jobs": []}


def test_health_stays_open_so_a_probe_can_tell_refused_from_down() -> None:
    """A health check that needs the token cannot report "service is up"."""
    client = TestClient(_app("secret"))

    assert client.get("/v1/healthz").status_code == 200


def test_an_empty_token_leaves_the_service_open() -> None:
    """A loopback deployment must work with no configuration, as before."""
    client = TestClient(_app(""))

    assert client.get("/v1/jobs").status_code == 200


def test_both_services_install_the_guard() -> None:
    """A middleware nobody adds checks nothing — that was the original bug.

    The apps are assembled at import with the deployment's own token, so this
    pins the wiring rather than exercising it: each service module must call
    `install_service_token` with its own settings value.
    """
    import inspect

    import rag_ingest.app as ingest_app
    import rag_split.app as split_app

    for module in (split_app, ingest_app):
        source = inspect.getsource(module)
        assert "install_service_token(app, settings.service_token)" in source, \
            f"{module.__name__} never installs the service-token guard"
