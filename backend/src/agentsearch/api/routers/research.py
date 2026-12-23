"""Research API: POST /v1/research -> 202 {run_id}; the run is a ResearchWorkflow."""
import json
from typing import Any, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends
from pydantic import BaseModel, field_validator

from agentsearch import audit, db, runlog
from agentsearch.api import models as m
from agentsearch.auth import require_scope
from agentsearch.llm import budget
from agentsearch.tenancy import budget_402
from agentsearch.types import Principal

router = APIRouter(tags=["research"], responses=m.errors(401, 403, 422))
TierName = Literal["lite", "base", "core", "pro"]


class ResearchCreate(BaseModel):
    input: str | dict[str, Any]
    output_schema: dict[str, Any]
    tier: TierName = "base"
    escalate_to: TierName | None = None
    webhook_url: str | None = None
    connector_ids: list[str] | None = None

    @field_validator("output_schema")
    @classmethod
    def _object_schema(cls, v: dict[str, Any]) -> dict[str, Any]:
        if v.get("type") != "object":
            raise ValueError("output_schema must be a JSON Schema with type 'object'")
        import jsonschema
        jsonschema.Draft202012Validator.check_schema(v)
        return v


@router.post("/v1/research", status_code=202, response_model=m.RunCreated, responses=m.errors(402, 503))
async def create_research(body: ResearchCreate, p: Principal = Depends(require_scope("research"))):
    from agentsearch.workflows import runs
    from agentsearch.workflows.research import workflow_id_for

    try:  # fail up front instead of starting a run that cannot be paid for
        await budget.check_affordable(p.tenant_id, p.user_id, body.tier)
    except budget.BudgetExhausted as e:
        raise budget_402(e) from None
    run_id = str(uuid4())
    wf_id = workflow_id_for(run_id)
    async with db.tenant_conn(p.tenant_id) as conn:
        await conn.execute(
            """INSERT INTO run (id, tenant_id, user_id, kind, tier, status, input, workflow_id, key_id, request_id)
               VALUES (%s, %s, %s, 'research', %s, 'queued', %s, %s, %s, %s)""",
            (run_id, p.tenant_id, p.user_id, body.tier, json.dumps(body.model_dump(mode="json")), wf_id,
             p.key_id, audit.request_id_var.get()))
        inp = {"run_id": run_id, "tenant_id": str(p.tenant_id), "user_id": str(p.user_id),
               **body.model_dump(mode="json")}
        await runs.enqueue_research(conn, p.tenant_id, inp)  # same transaction as the run row
        await runlog.append(run_id, "state", {"state": "queued"})  # before commit: before the worker's events
    return {"run_id": run_id}
