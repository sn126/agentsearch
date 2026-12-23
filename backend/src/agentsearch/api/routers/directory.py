"""Directory sync status (read-only; permission `directory.read`: admin, security_admin): which directories are
connected, their schedule, and the stats and errors of the last syncs. Configuration is by CLI for now
(`directory configure`)."""
from typing import Any

from fastapi import APIRouter, Depends, Query

from agentsearch.api import models as m
from agentsearch.authz import require_perm
from agentsearch.tenancy import err
from agentsearch.types import Principal
from agentsearch.workflows import directory_sync

router = APIRouter(prefix="/v1/tenant/directory", tags=["directory"], responses=m.errors(401, 403, 422))

READ = require_perm("directory.read")


@router.get("", summary="Directory sources and their last syncs")
async def directory_status(runs: int = Query(default=5, ge=1, le=50, description="runs per source"),
                           p: Principal = Depends(READ)) -> dict[str, Any]:
    return {"sources": await directory_sync.status(p.tenant_id, runs)}


@router.get("/{source}", summary="One directory source and its last syncs", responses=m.errors(404))
async def directory_source(source: str, runs: int = Query(default=20, ge=1, le=200),
                           p: Principal = Depends(READ)) -> dict[str, Any]:
    for s in await directory_sync.status(p.tenant_id, runs):
        if s["source"] == source:
            return s
    raise err(404, "not_found", f"no {source} directory is configured")
