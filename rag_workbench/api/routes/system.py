"""Health, model configuration and storage-endpoint routes.

These are the read-mostly endpoints a dashboard or the settings page polls; the
storage ones double as the operator's way to repoint Milvus / MinIO at runtime.
"""
from __future__ import annotations

import asyncio
import time

import httpx

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from rag_workbench.api import runtime
from rag_workbench.api.model_guard import validate_model_selection
from rag_workbench.config import settings
from rag_workbench.core.model_registry import registry
from rag_workbench.core.usage_store import get_setting, set_settings
from rag_workbench.proxy.client import ServiceError, ingest_client, split_client
from rag_workbench.proxy.dispatch import ingest_is_remote, split_is_remote

# A liveness probe must not inherit `SERVICE_CALL_TIMEOUT` (30 minutes for an
# ingest). It is a loopback `healthz` call; three seconds is already generous.
SERVICE_PROBE_TIMEOUT = 3.0

router = APIRouter()

# One probe at a time; see `_health`.
_probe_lock = asyncio.Lock()


class ModelSelection(BaseModel):
    chat_model: str
    embedding_model: str


class StorageSettings(BaseModel):
    milvus_host: str = Field(min_length=1, max_length=255)
    milvus_port: int = Field(ge=1, le=65535)
    minio_host: str = Field(min_length=1, max_length=255)
    minio_port: int = Field(ge=1, le=65535)


@router.get("/api/config")
async def api_config():
    models = [{"name": m.name, "category": m.category, "api_style": m.api_style}
              for m in settings.models]
    from rag_workbench.parsing import mineru_client
    from rag_workbench.services import engines
    return {"chat_model": get_setting("chat_model", settings.chat_model),
            "embedding_model": get_setting("embedding_model", settings.embedding_model),
            "collection_name": settings.collection,
            "default_engine": settings.default_engine,
            "engines": engines.describe()["engines"],
            "models": models,
            "version": runtime.APP_VERSION,
            "upload_max_mb": settings.max_upload_mb,
            "mineru_configured": bool(settings.mineru_url),
            "mineru_extensions": sorted(mineru_client.mineru_supported_extensions()),
            "mineru_async": settings.mineru_async,
            "conversion_workers": settings.conversion_workers}


@router.put("/api/settings/models")
async def save_model_selection(selection: ModelSelection):
    validate_model_selection(selection.chat_model, selection.embedding_model)
    set_settings({"chat_model": selection.chat_model,
                  "embedding_model": selection.embedding_model})
    runtime.logger.info("Model selection updated chat_model=%s embedding_model=%s",
                        selection.chat_model, selection.embedding_model)
    return {"chat_model": selection.chat_model, "embedding_model": selection.embedding_model}


@router.get("/api/storage")
async def storage_settings():
    """Current MinIO/Milvus endpoints (runtime overrides + .env defaults)."""
    from rag_workbench.core import settings_store as storage
    return {**storage.current(), "version": runtime.APP_VERSION}


@router.put("/api/storage")
async def save_storage_settings(req: StorageSettings):
    """Persist new endpoints to app_settings; .env itself is never modified."""
    from rag_workbench.core import settings_store as storage
    return storage.save(req.milvus_host, req.milvus_port, req.minio_host, req.minio_port)


@router.post("/api/storage/probe")
async def probe_storage():
    """Connect to both services and create the bucket/database when missing."""
    from rag_workbench.core import settings_store as storage
    try:
        return await asyncio.wait_for(asyncio.to_thread(storage.probe), timeout=25)
    except asyncio.TimeoutError:
        raise HTTPException(504, "Storage probe timed out; check the host/port") from None


@router.post("/api/storage/reset")
async def reset_storage_settings():
    """Drop runtime overrides so the .env endpoints are used again."""
    from rag_workbench.core import settings_store as storage
    from rag_workbench.core.usage_store import delete_settings
    delete_settings([storage.MILVUS_HOST_KEY, storage.MILVUS_PORT_KEY,
                     storage.MINIO_HOST_KEY, storage.MINIO_PORT_KEY])
    return storage.current()


@router.get("/api/health")
async def health():
    """Cached report; a probe calls every model, so the poll must stay cheap."""
    return await _health(use_cache=True)


@router.post("/api/health/check")
async def check_health():
    """Force a fresh probe — the Overview page's "重新检测" button."""
    return await _health(use_cache=False)


async def _health(*, use_cache: bool) -> dict:
    # Serialised on the event loop: a probe calls every model and both stores,
    # so two concurrent ones would double the load for no gain. An asyncio lock
    # is safe to hold across the awaits below; `runtime.health_lock` is not.
    async with _probe_lock:
        now = time.monotonic()
        cached = runtime.health_cache["value"]
        if (use_cache and cached is not None
                and now - runtime.health_cache["time"] < settings.health_cache_seconds):
            return cached
        value = {"models": await asyncio.to_thread(registry.health),
                 "services": await service_health()}
        runtime.health_cache.update(time=now, value=value)
        return value


async def service_health():
    services = []
    try:
        from rag_workbench.core import settings_store as storage
        result = await asyncio.wait_for(asyncio.to_thread(storage.probe), timeout=25)
        services.extend([
            {"name": "Milvus", "status": "connected" if result["milvus"]["status"] == "connected" else "error",
             "error": result["milvus"].get("error")},
            {"name": "MinIO", "status": "connected" if result["minio"]["status"] == "connected" else "error",
             "error": result["minio"].get("error")},
        ])
    except Exception as exc:
        services.extend([{"name": "Milvus", "status": "error", "error": str(exc)[:300]},
                         {"name": "MinIO", "status": "error", "error": str(exc)[:300]}])
    try:
        from rag_workbench.parsing import mineru_client
        services.append(mineru_client.health())
    except Exception as exc:
        services.append({"name": "MinerU", "status": "error", "error": str(exc)[:300]})
    services.extend(await _service_rows())
    return services


async def _service_rows() -> list[dict]:
    """The two planes, each probed with a short timeout.

    A service that does not answer is a row with `status=error`, not an absent
    row: a missing line and a down service read the same on the page, and only
    one of them is true.
    """
    return list(await asyncio.gather(
        _service_row("切分服务", split_client, split_is_remote),
        _service_row("入库服务", ingest_client, ingest_is_remote)))


async def _service_row(name: str, make_client, is_remote) -> dict:
    """`local` where the plane runs here: no service exists, so none is missing.

    The status is not `connected` on purpose. Nothing was probed, and calling
    it connected would claim a service that does not exist; `local` tells the
    page to show the plane without a verdict.
    """
    if not is_remote():
        return {"name": name, "status": "local"}

    def probe() -> None:
        client = make_client()
        # A whole Timeout, not the float: `ServiceClient` keeps `connect=15`
        # when only the float is replaced, and a black-holed address would
        # then hold this route (and `_probe_lock`) for fifteen seconds.
        client.timeout = httpx.Timeout(SERVICE_PROBE_TIMEOUT)
        client.request("GET", "/v1/healthz")

    try:
        await asyncio.to_thread(probe)
    except ServiceError as exc:
        return {"name": name, "status": "error", "error": str(exc)[:300]}
    except Exception as exc:  # pragma: no cover - defensive
        return {"name": name, "status": "error", "error": str(exc)[:300]}
    return {"name": name, "status": "connected"}
