"""Start and stop the split/ingest processes from the control plane's UI.

These routes carry out an operator action, not a configuration change: the
registry in `api/services.py` decides what is safe, and this module only maps
its outcomes onto status codes.
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse

from rag_workbench.api.services import (ServiceBusy, ServiceConflict,
                                        service_control)

router = APIRouter()


@router.get("/api/services")
async def list_services():
    return {"services": service_control().status()}


@router.post("/api/services/{name}/start")
async def start_service(name: str):
    try:
        return service_control().start(name)
    except KeyError as exc:
        raise HTTPException(404, f"unknown service {name!r}") from exc
    except ServiceConflict as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/api/services/{name}/stop")
async def stop_service(name: str, force: bool = False):
    try:
        return service_control().stop(name, force=force)
    except KeyError as exc:
        raise HTTPException(404, f"unknown service {name!r}") from exc
    except ServiceBusy as exc:
        # The count is part of the contract: the page names how many jobs a
        # forced stop would cancel, so the user confirms knowing that. It sits
        # at the top level rather than inside `detail`, which is where
        # `HTTPException` would put a dict.
        return JSONResponse(status_code=409,
                            content={"detail": str(exc), "count": exc.count})
    except ServiceConflict as exc:
        raise HTTPException(409, str(exc)) from exc
