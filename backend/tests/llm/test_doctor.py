"""`model doctor` classifies the 4 reference models: three from fixtures (CI), one live (Ollama qwen3.8:27b,
marker live_openai_compat), whose recording is also replayed offline in CI.

  claude-opus-5-5   anthropic adapter, synthetic fixture                     -> T1
  llama-3.3-70b     openai_compat, vLLM-shaped synthetic fixture             -> T2 (open-model class ceiling)
  llama3.1:8b       openai_compat, Ollama-shaped; tool call written as text  -> T3 (no tool round trip; < 20 B)
  qwen3.8:27b       openai_compat, live Ollama (and its recording)           -> T2
"""
import os

import anthropic
import httpx2
import pytest
from model_fixtures import FIXTURES, RecordingTransport, load, replay_transport, replay_transport2

from agentsearch.llm import doctor as D
from agentsearch.llm import routing as R
from agentsearch.llm.capabilities import ProbeResults, classify
from agentsearch.llm.providers import AnthropicProvider

OLLAMA_URL = os.environ.get("AS_TEST_OLLAMA_URL", "http://localhost:11434/v1")
QWEN_FIXTURE = "qwen3.8-27b.ollama.doctor.json"
CONFIG = {
    "endpoints": {
        "vllm": {"provider": "openai_compat", "base_url": "http://vllm.internal:8000/v1", "local": True},
        "ollama": {"provider": "openai_compat", "base_url": OLLAMA_URL, "auth": "none", "local": True},
    },
    "models": {
        # declared optimistically: the doctor must find the real tier
        "llama-3.3-70b": {"endpoint": "vllm", "upstream": "meta-llama/Llama-3.3-70B-Instruct", "tier": "T2",
                          "context_tokens": 8192},
        "llama3.1:8b": {"endpoint": "ollama", "tier": "T2"},
        "qwen3.8:27b": {"endpoint": "ollama", "tier": "T2", "max_output_tokens": 8192},
    },
}


@pytest.fixture(autouse=True)
def _routing():
    R.use(R.build(CONFIG, measured={}))
    yield
    R.use(None)


async def test_doctor_claude_opus_fixture_is_t1():
    fx = load("claude-opus-5-5.anthropic.doctor.json")
    client = anthropic.AsyncAnthropic(api_key="k", base_url="https://api.test", max_retries=0, http_client=(
        httpx2.AsyncClient(transport=replay_transport2(fx, D.probe_name))))
    res = await D.doctor("claude-opus-5-5", provider=AnthropicProvider(client))
    assert res["tier"] == "T1", res
    assert all(res["probes"][k] for k in ("text", "tool_round_trip", "parallel_tools", "agent_tool_call",
                                          "structured"))
    assert res["structured_mode"] == "strict_schema" and res["context_tokens"] == 1_000_000
    assert [c["probe"] for c in res["calls"]] == ["text", "tool", "tool_result", "parallel", "agent", "structured"]


async def test_doctor_vllm_70b_fixture_is_t2():
    res = await D.doctor("llama-3.3-70b", transport=replay_transport(load("llama-3.3-70b.vllm.doctor.json"),
                                                                    D.probe_name))
    assert res["tier"] == "T2", res
    assert res["context_tokens"] == 131072  # discovered from vLLM's /v1/models max_model_len
    assert res["probes"]["parallel_tools"] and res["structured_mode"] == "grammar"
    assert any("T2 at most" in r for r in res["reasons"])


async def test_doctor_small_model_fixture_is_t3():
    res = await D.doctor("llama3.1:8b", transport=replay_transport(load("llama3.1-8b.ollama.doctor.json"),
                                                                   D.probe_name))
    assert res["tier"] == "T3", res
    assert res["params_b"] == 8.0 and res["probes"]["tool_round_trip"] is False
    assert res["probes"]["text"] and res["probes"]["structured"]


async def test_doctor_qwen_recording_is_t2():
    res = await D.doctor("qwen3.8:27b", transport=replay_transport(load(QWEN_FIXTURE), D.probe_name))
    assert res["tier"] == "T2", res
    assert res["params_b"] == pytest.approx(27.8) and res["context_tokens"] == 262144


def test_classify_rules():
    ok = ProbeResults(text=True, tool_round_trip=True, agent_tool_call=True, parallel_tools=True, structured=True)
    assert classify(ok, "frontier", None, 1_000_000)[0] == "T1"
    assert classify(ok, "frontier", None, 128_000)[0] == "T2"  # context below 200K
    assert classify(ok, "open", 400, 1_000_000)[0] == "T2"
    assert classify(ok, "open", 9, 1_000_000)[0] == "T3"
    assert classify(ProbeResults(**{**ok.__dict__, "agent_tool_call": False}), "frontier", None, 10**6)[0] == "T3"
    assert classify(ok, "open", 70, 16_000)[0] == "T3"  # too little context for the tool loop
    assert classify(ProbeResults(**{**ok.__dict__, "structured": False}), "frontier", None, 10**6)[0] == "T0"
    assert classify(ProbeResults(text=False), "frontier", None, 10**6)[0] == "T0"


def test_save_feeds_routing(tmp_path):
    path = tmp_path / "doctor.json"
    D.save({"model": "qwen3.8:27b", "tier": "T3", "structured_mode": "json_mode", "parallel_tools": False,
            "context_tokens": 30000, "params_b": 27.8, "at": "x", "probes": {}, "reasons": []}, path)
    r = R.build(CONFIG, measured=R.load_measured(path))
    assert r.spec("qwen3.8:27b").tier == "T3" and r.spec("qwen3.8:27b").structured_output == "json_mode"


@pytest.mark.live_openai_compat
async def test_doctor_live_ollama_qwen_is_t2():
    rec = RecordingTransport(D.probe_name) if os.environ.get("AS_RECORD_FIXTURES") == "1" else None
    res = await D.doctor("qwen3.8:27b", transport=rec)
    print({k: res[k] for k in ("tier", "reasons", "probes", "structured_mode", "context_tokens", "params_b")})
    print([(c["probe"], c["ms"], c["error"]) for c in res["calls"]])
    assert res["tier"] == "T2", res
    if rec is not None:
        rec.save(FIXTURES / QWEN_FIXTURE, "qwen3.8:27b",
                 "recorded live from Ollama qwen3.8:27b (OpenAI-compatible endpoint) by "
                 "tests/llm/test_doctor.py with AS_RECORD_FIXTURES=1")
