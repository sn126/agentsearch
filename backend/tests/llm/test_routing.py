"""Routing: presets, per-stage choice, models file, doctor measurements, local_models_only; Anthropic adapter
request rules from descriptors and the Bedrock / Vertex clients (request shape only, no live calls)."""
import json

import anthropic
import httpx2
import pytest

from agentsearch.config import settings
from agentsearch.llm import routing as R
from agentsearch.llm.base import CallContext, ProviderError
from agentsearch.llm.capabilities import KNOWN_MODELS
from agentsearch.llm.providers import AnthropicProvider, Router, prepare_body

OPEN = {
    "endpoints": {"vllm": {"provider": "openai_compat", "base_url": "http://vllm.internal:8000/v1", "local": True},
                  "azure": {"provider": "openai_compat", "base_url": "https://acme.openai.azure.com",
                            "auth": "api-key", "api_key_env": "AZURE_OPENAI_KEY"}},
    "models": {"qwen-32b": {"endpoint": "vllm", "upstream": "Qwen/Qwen3-32B", "params_b": 32,
                            "context_tokens": 131072, "tier": "T2"},
               "small-8b": {"endpoint": "vllm", "params_b": 8, "tier": "T3"},
               "gpt-prod": {"endpoint": "azure", "model_class": "frontier", "context_tokens": 400000,
                            "structured_output": "strict_schema", "tier": "T1",
                            "price": {"input": 1.25, "output": 10}}},
}


@pytest.fixture(autouse=True)
def _clean():
    R.use(None)
    yield
    R.use(None)


def test_t1_preset_lite_sonnet_base_core_pro_opus():
    r = R.build({}, measured={})
    assert r.preset == "t1"
    for stage in ("plan", "read", "answer", "extract"):
        assert r.choose(stage, "lite").model == "claude-sonnet-5-5"
        assert r.choose(stage, "base").model == "claude-opus-5-5"  # Sonnet failed the base eval gate
        assert r.choose(stage, "core").model == "claude-opus-5-5"
        assert r.choose(stage, "pro").model == "claude-opus-5-5"
    assert r.choose("judge", "lite").model == "claude-haiku-5-5"
    assert r.choose("extract", "core").max_tokens == 32000 and r.choose("plan", "core").max_tokens == 16000
    assert r.problems() == []
    assert all(c.model == "claude-opus-5-5" for s in R.STAGES for c in R.build({}, preset="t1-opus",
                                                                              measured={}).stages[s].values())


def test_as_model_pins_every_stage(monkeypatch):
    monkeypatch.setenv("AS_MODEL", "claude-opus-5-5")
    settings.cache_clear()
    try:
        r = R.build({}, measured={})
        assert r.pinned == "claude-opus-5-5"
        assert {r.choose(s, t).model for s in R.STAGES for t in R.RUN_TIERS} == {"claude-opus-5-5"}
    finally:
        monkeypatch.delenv("AS_MODEL")
        settings.cache_clear()


def test_t2_preset_needs_the_open_model(monkeypatch):
    r = R.build({}, preset="t2", measured={})
    assert any("AS_OPENAI_COMPAT_MODEL unset" in p for p in r.problems())
    with pytest.raises(R.RoutingError):
        r.validate()
    monkeypatch.setenv("AS_OPENAI_COMPAT_BASE_URL", "http://localhost:11434/v1")
    monkeypatch.setenv("AS_OPENAI_COMPAT_MODEL", "qwen3.8:27b")
    monkeypatch.setenv("AS_OPENAI_COMPAT_LOCAL", "true")
    settings.cache_clear()
    try:
        r = R.build({}, preset="t2", local_models_only=True, measured={})
        assert r.problems() == []
        s = r.spec("qwen3.8:27b")
        assert s.endpoint == "openai_compat" and s.price is None and s.model_class == "open" and s.tier == "T2"
        assert r.endpoints["openai_compat"].auth == "none" and r.is_local(s)
        assert r.choose("extract", "core").max_tokens == 8192  # clipped to the model's output cap
    finally:
        settings.cache_clear()


def test_models_file_stage_overrides_and_validation():
    data = {**OPEN, "stages": {"plan": "qwen-32b", "read": {"default": "qwen-32b",
                                                             "pro": {"model": "gpt-prod", "effort": "high"}},
                               "extract": {"lite": {"model": "small-8b", "max_tokens": 2000}}}}
    r = R.build(data, measured={})
    assert r.choose("plan", "lite").model == "qwen-32b"
    assert r.choose("read", "pro").model == "gpt-prod" and r.choose("read", "pro").effort == "high"
    assert r.choose("extract", "lite") == R.StageChoice("extract", "lite", "small-8b", 2000)
    assert r.choose("answer", "lite").model == "claude-sonnet-5-5"  # untouched stages keep the preset
    assert r.problems() == []
    assert r.spec("gpt-prod").price.output == 10 and r.spec("qwen-32b").upstream_id == "Qwen/Qwen3-32B"
    # T3 never plans; unknown models and keys are refused
    bad = R.build({**OPEN, "stages": {"plan": "small-8b", "answer": "nope"}}, measured={})
    probs = " ".join(bad.problems())
    assert "stage plan at tier lite -> small-8b: model tier T3 is below T2" in probs
    assert "stage answer at tier lite -> nope: unknown model" in probs
    with pytest.raises(R.RoutingError):
        R.build({"modles": {}})
    with pytest.raises(R.RoutingError):
        R.build({"models": {"x": {"endpoint": "vllm", "tool_caling": "native"}}})
    with pytest.raises(R.RoutingError):
        R.build({"endpoints": {"a": {"provider": "anthropic", "local": True}}}).validate()


def test_doctor_measurement_only_lowers_the_tier():
    data = {**OPEN, "stages": {"plan": "qwen-32b", "read": "qwen-32b"}}
    r = R.build(data, measured={"qwen-32b": {"tier": "T3", "structured_mode": "json_mode", "parallel_tools": False}})
    s = r.spec("qwen-32b")
    assert s.tier == "T3" and s.structured_output == "json_mode" and s.parallel_tools is False
    assert r.declared("qwen-32b").tier == "T2"
    assert any("below T2" in p for p in r.problems())
    r = R.build(data, measured={"small-8b": {"tier": "T1"}})
    assert r.spec("small-8b").tier == "T3"


def test_local_models_only_fails_closed():
    # default (Claude everywhere) with local_models_only: refused at validation...
    r = R.build({}, local_models_only=True, measured={})
    assert len(r.problems()) == len(R.STAGES) * len(R.RUN_TIERS)
    with pytest.raises(R.RoutingError):
        r.validate()
    assert not r.web_search_allowed()
    # ... and at call time
    with pytest.raises(R.RoutingError) as ei:
        R.admit({"model": "claude-opus-5-5"}, r)
    assert ei.value.status == 403
    # every stage on a local endpoint: accepted, except a web tool or a non-local model
    data = {**OPEN, "local_models_only": True, "stages": {s: "qwen-32b" for s in R.STAGES}}
    r = R.build(data, measured={})
    assert r.local_models_only and r.problems() == []
    spec, ep = R.admit({"model": "qwen-32b", "tools": [{"name": "search"}]}, r)
    assert ep.name == "vllm"
    with pytest.raises(R.RoutingError, match="web search"):
        R.admit({"model": "qwen-32b", "tools": [{"type": "web_search_20260318", "name": "web_search"}]}, r)
    with pytest.raises(R.RoutingError, match="non-local"):
        R.admit({"model": "gpt-prod"}, r)
    r2 = R.build({**data, "stages": {**data["stages"], "judge": "gpt-prod"}}, measured={})
    assert set(r2.problems()) == {f"stage judge at tier {t} -> gpt-prod: endpoint azure is not local and "
                             "local_models_only is set" for t in R.RUN_TIERS}


def test_stage_inference():
    tr = {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "x"}]}
    assert R.stage_for({"tools": [1], "messages": [{"role": "user", "content": "q"}]}) == "plan"
    assert R.stage_for({"tools": [1], "messages": [{"role": "user", "content": "q"}, {"role": "assistant"}, tr]}) == "read"
    assert R.stage_for({"tools": [1], "messages": [{"role": "assistant", "content": []}]}) == "read"
    assert R.stage_for({"messages": [{"role": "user", "content": "q"}]}) == "answer"
    assert R.stage_for({"tools": [1], "output_schema": {"type": "object"}, "messages": []}) == "extract"
    assert R.stage_for({"stage": "judge", "messages": []}) == "judge"


def test_loop_uses_the_stage_model_and_refuses_bad_routing():
    from agentsearch.agent import loop

    p = {"tier": "lite", "messages": [{"role": "user", "content": "q"}], "tools": [{"name": "search"}]}
    req = loop.build_request(p)
    assert req["model"] == "claude-sonnet-5-5" and req["output_config"] == {"effort": "low"}
    assert loop.build_request({**p, "tier": "pro"})["model"] == "claude-opus-5-5"
    ex = loop.build_request({**p, "tier": "core", "output_schema": {"type": "object"}})
    assert ex["max_tokens"] == 32000
    assert loop.build_request({**p, "model": "claude-haiku-5-5", "max_tokens": 500000})["max_tokens"] == 128000
    R.use(R.build({}, local_models_only=True, measured={}))
    with pytest.raises(loop.LLMStepError) as ei:
        loop.build_request(p)
    assert ei.value.code == "model_routing_refused" and not ei.value.retryable
    assert loop.price({"output_tokens": 1_000_000}, "claude-sonnet-5-5") == pytest.approx(10.0)


# ---------------------------------------------------------------- anthropic adapter: rules and platforms


def test_prepare_body_follows_the_descriptor():
    haiku = KNOWN_MODELS["claude-haiku-5-5"]
    b = prepare_body({"model": "claude-haiku-5-5", "messages": [], "thinking": {"type": "disabled"},
                      "tool_choice": {"type": "tool", "name": "x"}, "temperature": 0.2, "betas": ["b"]},
                     CallContext(tier="lite", spec=haiku))
    assert b["thinking"] == {"type": "disabled"} and b["tool_choice"]["type"] == "tool"  # Haiku 5.5 accepts both
    assert "fallbacks" not in b and "temperature" not in b and b["output_config"] == {"effort": "low"}
    b = prepare_body({"model": "claude-sonnet-5-5", "messages": [], "thinking": {"type": "enabled",
                                                                                "budget_tokens": 9000}},
                     CallContext(tier="base", spec=KNOWN_MODELS["claude-sonnet-5-5"]))
    assert "thinking" not in b and b["fallbacks"] == "default"


async def _capture(provider, body, ctx):
    return await provider.create(body, ctx)


def _handler(seen):
    def h(req: httpx2.Request):
        seen.append((str(req.url), dict(req.headers), json.loads(req.content)))
        return httpx2.Response(200, json={"id": "m", "type": "message", "role": "assistant", "model": "x",
                                          "content": [], "stop_reason": "end_turn",
                                          "usage": {"input_tokens": 1, "output_tokens": 1}})
    return h


async def test_bedrock_and_vertex_request_shapes():
    seen: list = []
    hc = httpx2.AsyncClient(transport=httpx2.MockTransport(_handler(seen)))
    bed_ep = R.Endpoint("bedrock", "anthropic", platform="bedrock", region="eu-central-1")
    bedrock = AnthropicProvider(anthropic.AsyncAnthropicBedrockMantle(aws_region="eu-central-1", api_key="k",
                                                                       http_client=hc), endpoint=bed_ep)
    spec = KNOWN_MODELS["claude-opus-5-5"].with_(endpoint="bedrock", upstream="anthropic.claude-opus-5-5")
    body = {"model": "claude-opus-5-5", "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}],
            "betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
    await bedrock.create(body, CallContext(tier="core", spec=spec, endpoint=bed_ep,
                                           beta_header="server-side-fallback-2026-07-01"))
    url, headers, sent = seen[-1]
    assert url == "https://bedrock-mantle.eu-central-1.api.aws/anthropic/v1/messages"
    assert sent["model"] == "anthropic.claude-opus-5-5" and "fallbacks" not in sent
    assert sent["output_config"] == {"effort": "high"}
    assert "server-side-fallback" not in headers.get("anthropic-beta", "")

    vx_ep = R.Endpoint("vertex", "anthropic", platform="vertex", region="global", project_id="acme-prj")
    vertex = AnthropicProvider(anthropic.AsyncAnthropicVertex(project_id="acme-prj", region="global",
                                                              access_token="tok", http_client=hc), endpoint=vx_ep)
    await vertex.create({**body, "stream": False}, CallContext(tier="lite", spec=KNOWN_MODELS["claude-sonnet-5-5"]
                                                               .with_(endpoint="vertex"), endpoint=vx_ep))
    url, headers, sent = seen[-1]
    assert url == ("https://aiplatform.googleapis.com/v1/projects/acme-prj/locations/global/publishers/anthropic/"
                   "models/claude-sonnet-5-5:rawPredict")
    assert headers["authorization"] == "Bearer tok" and "fallbacks" not in sent and "model" not in sent

    # the platform clients are built from the endpoint config (construction only)
    from agentsearch.llm.providers import anthropic_client
    assert isinstance(anthropic_client(bed_ep), anthropic.AsyncAnthropicBedrockMantle)
    assert isinstance(anthropic_client(vx_ep), anthropic.AsyncAnthropicVertex)
    assert isinstance(anthropic_client(None), anthropic.AsyncAnthropic)


async def test_router_routes_by_model_and_enforces_local_only():
    calls = []

    class Stub:
        def __init__(self, name):
            self.name = name

        async def create(self, body, ctx):
            calls.append((self.name, ctx.spec.name, ctx.endpoint.name))
            return {"ok": True}

    R.use(R.build(OPEN, measured={}))
    router = Router({"anthropic": Stub("anthropic"), "vllm": Stub("vllm"), "azure": Stub("azure")})
    await router.create({"model": "qwen-32b"}, CallContext())
    await router.create({"model": "claude-sonnet-5-5"}, CallContext())
    assert calls == [("vllm", "qwen-32b", "vllm"), ("anthropic", "claude-sonnet-5-5", "anthropic")]
    with pytest.raises(ProviderError) as ei:
        await router.create({"model": "who-knows"}, CallContext())
    assert ei.value.status == 400
    R.use(R.build({**OPEN, "local_models_only": True}, measured={}))
    with pytest.raises(ProviderError) as ei:
        await router.create({"model": "claude-sonnet-5-5"}, CallContext())
    assert ei.value.status == 403 and ei.value.body["error"]["type"] == "permission_error"


def test_example_models_file_is_valid():
    """deploy/models.example.toml stays a working config (drift check)."""
    from agentsearch.config import REPO_ROOT

    r = R.build(R.read_file(REPO_ROOT / "deploy" / "models.example.toml"), measured={})
    assert r.problems() == [] and r.local_models_only and r.choose("extract", "lite").model == "qwen3-8b"
