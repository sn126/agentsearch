"""GET /v1/budget."""
from fastapi import APIRouter, Depends

from agentsearch.api import models as m
from agentsearch.auth import require_principal
from agentsearch.llm import budget
from agentsearch.types import Principal

router = APIRouter(tags=["budget"], responses=m.errors(401))


@router.get("/v1/budget", response_model=m.BudgetOut)
async def get_budget(p: Principal = Depends(require_principal)):
    return await budget.usage_for(p.tenant_id, p.user_id)
