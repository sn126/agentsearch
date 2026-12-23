"""Admin console reads: model routing and doctor results, coverage, the pilot setup checklist.

GET  /v1/tenant/models          routing per stage × tier, local_models_only, doctor results      models.read
POST /v1/tenant/models/doctor   run the model doctor for one model (a few short model calls)     models.manage
GET  /v1/tenant/coverage        documents per source and type, fact extraction, index status     coverage.read
GET  /v1/tenant/setup           the pilot setup checklist (docs/pilot-setup.md)                  tenant.manage

Model routing is deployment configuration (llm/routing.py: preset, models file, AS_LOCAL_MODELS_ONLY); the console
shows it and runs the doctor, whose results (AS_MODEL_DOCTOR_FILE) can only lower a model's tier. Changing the routing
itself stays a deployment change (models file), reviewed like code.
"""
import asyncio
import logging
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from agentsearch import audit, db
from agentsearch.access import coverage as C
from agentsearch.access import setup as SETUP
from agentsearch.api import models as m
from agentsearch.authz import require_perm
from agentsearch.config import settings
from agentsearch.tenancy import err
from agentsearch.types import Principal

router = APIRouter(prefix="/v1/tenant", tags=["admin"], responses=m.errors(401, 403, 422))
log = logging.getLogger(__name__)
MODELS_READ = require_perm("models.read")
MODELS_MANAGE = require_perm("models.manage")
COVERAGE = require_perm("coverage.read")
SETUP_PERM = require_perm("tenant.manage")
DOCTOR_TIMEOUT_S = 300.0
_doctor_lock = asyncio.Lock()
_doctor_running: dict[str, str | None] = {"model": None}


class DoctorIn(BaseModel):
    model: str = Field(min_length=1, max_length=200)
    save: bool = Field(True, description="record the result in the doctor file (it can only lower the tier)")


def _measured_view(d: dict | None) -> dict | None:
    if not d:
        return None
    return {k: d.get(k) for k in ("tier", "declared_tier", "at", "structured_mode", "parallel_tools",
                                  "context_tokens", "probes", "reasons")}


def models_view() -> dict[str, Any]:
    from agentsearch.llm import routing as rt

    st = settings()
    base = {"stages": list(rt.STAGES), "tiers": list(rt.RUN_TIERS),
            "doctor": {"enabled": st.admin_model_doctor, "results_file": st.model_doctor_file.exists(),
                       "running": _doctor_running["model"]}}
    try:
        r = rt.routing()
    except rt.RoutingError as e:
        return {**base, "error": str(e), "preset": st.model_preset, "local_models_only": bool(st.local_models_only),
                "pinned": None, "problems": [str(e)], "routes": [], "models": [], "endpoints": []}
    problems = r.problems()
    routes = []
    used: dict[str, list[str]] = {}
    for row in r.table():
        where = f"stage {row['stage']} at tier {row['tier']} -> {row['model']}"
        ok = not any(p.startswith(where + ":") for p in problems)
        routes.append({**row, "min_tier": rt.STAGE_MIN_TIER[row["stage"]], "ok": ok})
        used.setdefault(row["model"], []).append(f"{row['stage']}/{row['tier']}")
    models = []
    for name in sorted(set(used) | set(r.models)):
        decl, eff = r.declared(name), r.spec(name)
        ep = r.endpoints.get(decl.endpoint) if decl else None
        meas = r.measured.get(name)
        from agentsearch.llm.capabilities import tier_at_least
        models.append({
            "name": name, "endpoint": decl.endpoint if decl else None, "provider": ep.provider if ep else None,
            "local": bool(eff and r.is_local(eff)), "model_class": decl.model_class if decl else None,
            "declared_tier": decl.tier if decl else None, "effective_tier": eff.tier if eff else None,
            "context_tokens": decl.context_tokens if decl else None, "priced": bool(decl and decl.priced),
            "used_by": used.get(name, []), "doctor": _measured_view(meas),
            "below_declared": bool(meas and decl and not tier_at_least(meas.get("tier", decl.tier), decl.tier))})
    endpoints = [{"name": e.name, "provider": e.provider, "platform": e.platform if e.provider == "anthropic" else None,
                  "local": e.local, "host": urlsplit(e.base_url).netloc if e.base_url else None,
                  "residency": e.residency} for e in r.endpoints.values()]
    return {**base, "preset": r.preset, "local_models_only": r.local_models_only, "pinned": r.pinned,
            "problems": problems, "routes": routes, "models": models, "endpoints": endpoints}


@router.get("/models", summary="Model routing per stage and tier, doctor results")
async def get_models(p: Principal = Depends(MODELS_READ)) -> dict[str, Any]:
    return models_view()


@router.post("/models/doctor", summary="Run the model doctor for one model", responses=m.errors(400, 409, 502))
async def run_doctor(body: DoctorIn, p: Principal = Depends(MODELS_MANAGE)) -> dict[str, Any]:
    from agentsearch.llm import doctor
    from agentsearch.llm import routing as rt

    st = settings()
    if not st.admin_model_doctor:
        raise err(409, "doctor_disabled", "running the model doctor from the console is turned off for this "
                  "deployment (AS_ADMIN_MODEL_DOCTOR); the operator runs `agentsearch model doctor`")
    if _doctor_lock.locked():
        raise err(409, "doctor_running", f"the doctor is already measuring {_doctor_running['model']}")
    async with _doctor_lock:
        _doctor_running["model"] = body.model
        try:
            r = rt.routing()
            if r.declared(body.model) is None:
                raise err(400, "unknown_model", f"unknown model {body.model!r}: add it to the models file")
            provider = None
            if st.llm_provider == "fake":  # tests and dev: deterministic, no network, no spend
                from agentsearch.llm.providers import FakeProvider
                provider = FakeProvider()
            res = await asyncio.wait_for(doctor.doctor(body.model, provider=provider), DOCTOR_TIMEOUT_S)
        except rt.RoutingError as e:
            raise err(400, "unknown_model", str(e)) from None
        except TimeoutError:
            raise err(502, "doctor_failed", f"the doctor did not finish within {int(DOCTOR_TIMEOUT_S)} s") from None
        except Exception as e:
            if getattr(e, "status_code", None):
                raise
            log.warning("model doctor failed for %s: %s", body.model, e)
            raise err(502, "doctor_failed", f"the doctor could not reach the model: {str(e)[:200]}") from None
        finally:
            _doctor_running["model"] = None
        saved = False
        # the fake provider (tests, dev) measures nothing real: never let it lower the deployment's routing
        if body.save and st.llm_provider != "fake":
            try:
                doctor.save(res, st.model_doctor_file)
                rt.reset()  # this process routes with the new measurement now; workers on their next start
                saved = True
            except OSError as e:
                log.warning("cannot save doctor results to %s: %s", st.model_doctor_file, e)
    async with db.tenant_conn(p.tenant_id) as conn:
        await audit.record(conn, p.tenant_id, "model_doctor_run", actor=p, target_type="model", target_id=body.model,
                           details={"tier": res["tier"], "declared_tier": res["declared_tier"], "saved": saved})
    return {"result": {k: v for k, v in res.items() if k != "upstream"}, "saved": saved}


@router.get("/coverage", summary="Documents per source and type, fact extraction and index status")
async def get_coverage(p: Principal = Depends(COVERAGE)) -> dict[str, Any]:
    async with db.tenant_conn(p.tenant_id) as conn:
        return await C.coverage(conn, p.tenant_id)


@router.get("/setup", summary="The pilot setup checklist")
async def get_setup(p: Principal = Depends(SETUP_PERM)) -> dict[str, Any]:
    async with db.tenant_conn(p.tenant_id) as conn:
        return await SETUP.steps(conn, p.tenant_id)
