"""Chart invariants (run by scripts/ci step `deploy`): render each profile with `helm template` and check what the
security review and the air-gap claims depend on. Needs helm on PATH; run from the backend venv:

    cd backend && uv run pytest -q ../deploy/helm/test_chart.py
"""
from __future__ import annotations

import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "deploy/helm/agentsearch"
pytestmark = pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")

BASE = ["--set", "secrets.existingSecret=as", "--set", "kek.existingSecret=as-kek"]
PLACEHOLDERS = {  # values the profiles leave as <...> for the operator
    "publicUrl": "https://search.corp.example", "ingress.host": "search.corp.example",
    "global.imageRegistry": "registry.corp.example/agentsearch",
    "database.external.host": "pg.postgres.database.azure.com",
    "database.external.cidrs[0]": "10.1.2.3/32",
}


def render(*args: str, profile: str | None = None) -> list[dict]:
    cmd = ["helm", "template", "t", str(CHART), "--namespace", "ns", *BASE]
    if profile:
        cmd += ["-f", str(CHART / profile)]
        for k, v in PLACEHOLDERS.items():
            cmd += ["--set", f"{k}={v}"]
    out = subprocess.run([*cmd, *args], check=True, capture_output=True, text=True).stdout
    return [d for d in yaml.safe_load_all(out) if d]


def pods(docs: list[dict]) -> list[tuple[str, dict]]:
    out = []
    for d in docs:
        spec = d.get("spec", {})
        tpl = spec.get("template") or spec.get("jobTemplate", {}).get("spec", {}).get("template")
        if tpl:
            out.append((f"{d['kind']}/{d['metadata']['name']}", tpl["spec"]))
    return out


PROFILES = [None, "values-microsoft.yaml", "values-airgap.yaml"]


@pytest.mark.parametrize("profile", PROFILES)
def test_restricted_pod_security(profile):
    """Every pod passes the Kubernetes "restricted" Pod Security Standard and has requests and limits."""
    for name, spec in pods(render(profile=profile)):
        psc = spec.get("securityContext", {})
        assert psc.get("runAsNonRoot") is True, name
        assert psc.get("seccompProfile", {}).get("type") == "RuntimeDefault", name
        assert isinstance(psc.get("runAsUser"), int) and psc["runAsUser"] > 0, name
        assert spec.get("automountServiceAccountToken") is False, name
        assert not spec.get("hostNetwork") and not spec.get("hostPID"), name
        for c in spec.get("initContainers", []) + spec["containers"]:
            sc = c.get("securityContext", {})
            assert sc.get("allowPrivilegeEscalation") is False, (name, c["name"])
            assert sc.get("capabilities", {}).get("drop") == ["ALL"], (name, c["name"])
            assert "add" not in sc.get("capabilities", {}), (name, c["name"])
            assert c.get("resources", {}).get("limits", {}).get("memory"), (name, c["name"])
            assert c.get("resources", {}).get("requests"), (name, c["name"])
        for v in spec.get("volumes", []):
            assert "hostPath" not in v, (name, v)


@pytest.mark.parametrize("profile", PROFILES)
def test_probes(profile):
    for name, spec in pods(render(profile=profile)):
        if name.startswith("Job/"):
            continue
        for c in spec["containers"]:
            assert c.get("livenessProbe") or c.get("readinessProbe"), (name, c["name"])


def env_names(spec: dict) -> set[str]:
    return {e["name"] for c in spec["containers"] for e in c.get("env", [])}


@pytest.mark.parametrize("profile", PROFILES)
def test_model_keys_only_in_gateway(profile):
    """Model-provider keys reach the gateway pod only (the only pod that talks to model endpoints)."""
    keys = {"ANTHROPIC_API_KEY", "AZURE_OPENAI_API_KEY", "OPENAI_COMPAT_API_KEY", "VLLM_API_KEY"}
    for name, spec in pods(render(profile=profile)):
        got = env_names(spec) & keys
        if name.endswith("-gateway"):
            assert got == keys, name
        else:
            assert not got, name


@pytest.mark.parametrize("profile", PROFILES)
def test_default_deny_network_policy(profile):
    docs = render(profile=profile)
    nps = {d["metadata"]["name"]: d["spec"] for d in docs if d["kind"] == "NetworkPolicy"}
    deny = nps["t-agentsearch-default-deny"]
    assert deny["policyTypes"] == ["Ingress", "Egress"] and "ingress" not in deny and "egress" not in deny
    # nothing allows egress to the whole internet
    for name, spec in nps.items():
        for rule in spec.get("egress", []):
            for peer in rule.get("to", []):
                assert peer.get("ipBlock", {}).get("cidr") != "0.0.0.0/0", name
    # the model endpoint rule selects the gateway only
    for name, spec in nps.items():
        if name.endswith("-gateway-egress"):
            assert spec["podSelector"]["matchLabels"]["app.kubernetes.io/component"] == "gateway"


def test_airgap_profile_has_no_egress_beyond_cluster():
    docs = render(profile="values-airgap.yaml")
    for d in docs:
        if d["kind"] == "NetworkPolicy":
            for rule in d["spec"].get("egress", []):
                for peer in rule.get("to", []):
                    assert "ipBlock" not in peer, d["metadata"]["name"]
    cm = next(d for d in docs if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "t-agentsearch")
    assert cm["data"]["AS_LOCAL_MODELS_ONLY"] == "true" and cm["data"]["HF_HUB_OFFLINE"] == "1"
    for name, spec in pods(docs):
        if "-tei-" in name:
            args = spec["containers"][0]["args"]
            assert args[1].startswith("/model/"), name  # weights from the models image, never the hub
            assert spec["initContainers"][0]["image"].startswith("registry.corp.example/agentsearch/")


def test_images_follow_global_registry():
    docs = render(profile="values-microsoft.yaml")
    for name, spec in pods(docs):
        for c in spec.get("initContainers", []) + spec["containers"]:
            assert c["image"].startswith("registry.corp.example/agentsearch/"), (name, c["image"])
    tei = [c["image"] for n, s in pods(docs) if "-tei-" in n for c in s["containers"]]
    assert tei and all(i.endswith("/huggingface/text-embeddings-inference:cpu-1.9") for i in tei)


def test_migration_hook_order():
    def job(docs):
        return next(d for d in docs if d["kind"] == "Job")
    # bundled Postgres: a plain Job on install (a post-install hook would deadlock helm install --wait), a hook on
    # upgrade
    bundled = job(render())
    assert "annotations" not in bundled["metadata"] and bundled["metadata"]["name"].endswith("-migrate-install")
    upgraded = job(render("--is-upgrade"))
    assert upgraded["metadata"]["annotations"]["helm.sh/hook"] == "pre-upgrade"
    assert upgraded["spec"]["template"]["spec"]["containers"][0]["command"][-1] == "migrate"
    external = job(render(profile="values-microsoft.yaml"))
    assert external["metadata"]["annotations"]["helm.sh/hook"] == "pre-install,pre-upgrade"
    # everything the pre-install job needs exists before it: its Secret is external, its ServiceAccount a hook
    sa = next(d for d in render(profile="values-microsoft.yaml") if d["kind"] == "ServiceAccount")
    assert "pre-install" in sa["metadata"]["annotations"]["helm.sh/hook"]
    assert external["spec"]["template"]["spec"]["containers"][0]["command"][-1] == "migrate"
    # app pods wait for the schema
    for name, spec in pods(render()):
        if any(name.endswith(s) for s in ("-api", "-worker", "-gateway", "-projector")):
            assert spec["initContainers"][0]["name"] == "wait-for-migrations"


def test_external_db_urls_and_tls():
    docs = render(profile="values-microsoft.yaml")
    cm = next(d for d in docs if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "t-agentsearch")
    assert cm["data"]["AS_PG_SSLMODE"] == "verify-full"
    api = next(s for n, s in pods(docs) if n.endswith("-api"))
    env = {e["name"]: e for e in api["containers"][0]["env"]}
    assert env["AS_DATABASE_URL"]["value"] == \
        "postgresql://as_app:$(AS_PG_APP_PASSWORD)@pg.postgres.database.azure.com:5432/agentsearch"
    assert not any(d["kind"] == "StatefulSet" and d["metadata"]["name"].endswith("-postgres") for d in docs)


def test_kek_file_mounted_read_only():
    api = next(s for n, s in pods(render()) if n.endswith("-api"))
    mounts = {m["name"]: m for m in api["containers"][0]["volumeMounts"]}
    assert mounts["kek"]["readOnly"] is True
    vol = next(v for v in api["volumes"] if v["name"] == "kek")
    assert vol["secret"]["secretName"] == "as-kek"


def test_rerank_base_optional():
    cm = lambda docs: next(d for d in docs if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "t-agentsearch")
    off = render()
    assert cm(off)["data"]["AS_TEI_RERANK_URL"] == cm(off)["data"]["AS_TEI_RERANK_FAST_URL"]
    on = render("--set", "tei.rerank.enabled=true")
    assert cm(on)["data"]["AS_TEI_RERANK_URL"].startswith("http://t-agentsearch-tei-rerank:")


def test_gpu_variant():
    docs = render("--set", "tei.variant=gpu")
    tei = [s for n, s in pods(docs) if "-tei-" in n]
    for s in tei:
        assert s["containers"][0]["resources"]["limits"]["nvidia.com/gpu"] == 1
        assert s["containers"][0]["image"].endswith(":1.9")


@pytest.mark.parametrize("profile", ["values-microsoft.yaml", "values-airgap.yaml"])
def test_profile_models_file_routes(profile, monkeypatch):
    """The models file in each profile is a valid routing config (every stage at every tier has a model)."""
    from agentsearch.llm import routing
    data = yaml.safe_load((CHART / profile).read_text())["config"]["modelsToml"]
    r = routing.build(tomllib.loads(data.replace("<", "x").replace(">", "x")), measured={})
    assert r.problems() == []
    if profile == "values-airgap.yaml":
        assert r.local_models_only


def test_postgres_init_script_in_sync():
    """The bundled-Postgres init script is a copy of the compose one (Helm cannot read files outside the chart)."""
    assert (CHART / "files/postgres-init.sh").read_text() == (ROOT / "deploy/prod/postgres-init.sh").read_text()


def test_wait_migrations_script_compiles():
    compile((CHART / "files/wait_migrations.py").read_text(), "wait_migrations.py", "exec")


def test_managed_postgres_roles():
    """docs/security.md §7: no BYPASSRLS requirement, never as_system granted to the app role, no roles from the chart
    on an external database."""
    sql = (CHART / "files/managed-postgres-setup.sql").read_text()
    code = "\n".join(l.split("--")[0] for l in sql.splitlines())
    assert "BYPASSRLS" not in code and "TO as_app" not in code
    init = (CHART / "files/postgres-init.sh").read_text()
    assert "insufficient_privilege" in init and "TO as_app" not in init
    docs = render(profile="values-microsoft.yaml")
    assert not any(d["kind"] == "ConfigMap" and d["metadata"]["name"].endswith("-postgres-init") for d in docs)


def _ingress_paths(*args: str) -> list[tuple[str, str]]:
    ing = next(d for d in render("--set", "ingress.enabled=true", *args) if d["kind"] == "Ingress")
    return [(p["path"], p["backend"]["service"]["name"]) for p in ing["spec"]["rules"][0]["http"]["paths"]]


def test_public_url_path_prefixes_ingress_and_probe():
    """publicUrl with a path: every ingress path and the web readiness probe carry it; without one, none does."""
    root = _ingress_paths()
    assert root[0][0] == "/v1" and root[-1][0] == "/"
    for url in ("https://corp.example/agentsearch", "https://corp.example/agentsearch/"):
        got = _ingress_paths("--set", f"publicUrl={url}")
        assert got == [("/agentsearch" + p if p != "/" else "/agentsearch", svc) for p, svc in root]
    for args, want in (((), "/signin"), (("--set", "publicUrl=https://corp.example/agentsearch"), "/agentsearch/signin")):
        web = next(s for n, s in pods(render(*args)) if n.endswith("-web"))
        assert web["containers"][0]["readinessProbe"]["httpGet"]["path"] == want
