"""Build check: every connector kind's manifest must tell an admin where
each secret comes from. A failure here fails the build."""
import importlib
import pkgutil
import re

import pytest

import agentsearch_connectors

KINDS = sorted(m.name for m in pkgutil.iter_modules(agentsearch_connectors.__path__) if m.ispkg)
PLACEHOLDER = re.compile(r"\{([^{}]*)\}")
FIELD_TYPES = {"text", "email", "secret", "file"}


def manifest(kind: str) -> dict:
    mod = importlib.import_module(f"agentsearch_connectors.{kind}")
    recs = list(mod.HANDLERS["spec"]({}))
    assert recs and recs[0]["type"] == "spec" and "config_schema" in recs[0], kind
    return recs[0]["manifest"]


def steps_of(method: dict) -> list[tuple[str, dict]]:
    out = [(f"next_steps[{i}]", s) for i, s in enumerate(method.get("next_steps") or [])]
    out += [(f"handoff.steps[{i}]", s) for i, s in enumerate((method.get("handoff") or {}).get("steps") or [])]
    for f in method.get("fields") or []:
        out += [(f"{f['key']}.how_to_get.steps[{i}]", s) for i, s in enumerate((f.get("how_to_get") or {})
                                                                                 .get("steps") or [])]
    return out


def problems(m: dict, kind: str) -> list[str]:
    errs: list[str] = []
    if m.get("kind") != kind:
        errs.append(f"manifest kind {m.get('kind')!r} != {kind!r}")
    for k in ("title", "summary"):
        if not m.get(k):
            errs.append(f"missing {k}")
    if not m.get("methods"):
        errs.append("no methods")
    ids = [x.get("id") for x in m.get("methods") or []]
    if len(set(ids)) != len(ids):
        errs.append("duplicate method ids")
    for meth in m.get("methods") or []:
        mid = meth.get("id")
        where = f"method {mid}"
        for k in ("label", "description", "coverage"):
            if not meth.get(k):
                errs.append(f"{where}: missing {k}")
        fields = {f.get("key"): f for f in meth.get("fields") or []}
        for key, f in fields.items():
            if f.get("type") not in FIELD_TYPES:
                errs.append(f"{where}: field {key} has type {f.get('type')!r}")
            if f.get("type") in ("secret", "file"):
                if not ((f.get("how_to_get") or {}).get("steps")):
                    errs.append(f"{where}: secret/file field {key} has no how_to_get.steps")
            if (f.get("how_to_get") or {}).get("docs_url") and not f["how_to_get"]["docs_url"].startswith("https://"):
                errs.append(f"{where}: field {key} docs_url is not https")
        for path, step in steps_of(meth):
            if not step.get("text"):
                errs.append(f"{where}: {path} has no text")
            if "url" in step and not str(step["url"]).startswith("https://"):
                errs.append(f"{where}: {path} url is not https: {step['url']}")
            for part in ("text", "url", "copy"):
                for ph in PLACEHOLDER.findall(str(step.get(part) or "")):
                    if ph == "@scopes":
                        if not meth.get("scopes"):
                            errs.append(f"{where}: {path} uses {{@scopes}} but the method has no scopes")
                    elif ph.split(".")[0] not in fields:
                        errs.append(f"{where}: {path} placeholder {{{ph}}} names no field")
        for v in (meth.get("handoff") or {}).get("values") or []:
            if v != "@scopes" and v.split(".")[0] not in fields:
                errs.append(f"{where}: handoff value {v} names no field")
            f = fields.get(v.split(".")[0])
            if f and f.get("type") in ("secret", "file") and "." not in v:
                errs.append(f"{where}: handoff value {v} would hand over a secret")
        if mid == "credentials" and not meth.get("checks"):
            errs.append(f"{where}: credentials method declares no checks")
        if mid == "oauth" and not meth.get("provider"):
            errs.append(f"{where}: oauth method names no provider")
    return errs


@pytest.mark.parametrize("kind", KINDS)
def test_manifest_build_check(kind):
    assert problems(manifest(kind), kind) == []


def test_every_kind_is_checked():
    assert {"files", "gdrive"} <= set(KINDS)


def test_build_check_catches_mistakes():
    bad = {"kind": "x", "title": "X", "summary": "s", "methods": [
        {"id": "credentials", "label": "k", "description": "d", "coverage": "c", "fields": [
            {"key": "key", "label": "Key", "type": "file", "how_to_get": {"summary": "s", "steps": []}}],
         "next_steps": [{"text": "see {nope.x}", "url": "http://insecure", "copy": "{@scopes}"}],
         "handoff": {"steps": [], "values": ["key"]}}]}
    errs = problems(bad, "x")
    assert any("no how_to_get.steps" in e for e in errs)
    assert any("not https" in e for e in errs)
    assert any("{nope.x} names no field" in e for e in errs)
    assert any("{@scopes}" in e for e in errs)
    assert any("declares no checks" in e for e in errs)
    assert any("hand over a secret" in e for e in errs)
