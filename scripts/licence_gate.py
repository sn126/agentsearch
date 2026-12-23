#!/usr/bin/env python3
"""Licence + SBOM gate.

Lists every dependency with its licence, fails on forbidden licences and writes a CycloneDX SBOM.

  python3 scripts/licence_gate.py            # run the gate; outputs under build/licences/ (gitignored)
  python3 scripts/licence_gate.py selftest   # prove the gate fails on an injected AGPL dependency

Sources (all from lockfiles / files in the repo, resolved with permissively licensed tools):
  * Python: backend/uv.lock and connectors/uv.lock, installed with `uv sync --frozen` into throwaway venvs under
    build/licences/, described by cyclonedx-bom (Apache-2.0) `cyclonedx-py environment`.
  * npm: web/package-lock.json (licence field of every locked package); SBOM by @cyclonedx/cyclonedx-npm
    (Apache-2.0).
  * Containers, Postgres extensions and model weights: every `image:` / Dockerfile FROM / `# component: <kind> <name>`
    line in a Dockerfile / `--model-id` under deploy/ (Helm values: `repository:`, `model:`) must be listed in
    scripts/licence/components.json with its licence (an unlisted one fails: it needs a decision).

Policy (scripts/licence/allowlist.json holds reviewed exceptions, each with a reason):
  DENY    AGPL, SSPL, BSL/BUSL, Elastic License, RSAL, Commons Clause, non-commercial / HFOIL / Polyform-NC
  REVIEW  GPL (strong copyleft), LGPL/MPL/EPL/CDDL/EUPL/CC-BY-SA (weak copyleft), unknown or proprietary:
          fail unless allowlisted
  OK      everything else (MIT, BSD, Apache-2.0, ISC, PSF, PostgreSQL, CC0, ...)
An SPDX `A OR B` expression passes when one alternative passes; `A AND B` needs all.
Exit code 0 = gate passed, 1 = violations, 2 = tooling error.
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "build" / "licences"
CYCLONEDX_PY = "cyclonedx-bom==9.0.2"  # Apache-2.0
CYCLONEDX_NPM = "@cyclonedx/cyclonedx-npm@7.0.1"  # Apache-2.0
OWN_PYTHON = {"agentsearch", "agentsearch-connectors"}

DENY = re.compile(
    r"AGPL|Affero|SSPL|Server[- ]Side[- ]Public|\bBUSL|\bBSL[- ]?1|Business[- ]Source|\bElastic[- ]License|"
    r"\bElastic-2|\bELv2|\bRSAL|Redis[- ]Source[- ]Available|Commons[- ]Clause|Non-?Commercial|"
    r"\bCC-BY-NC|Polyform-(?:Noncommercial|Non-Commercial)|\bHFOIL|Sustainable[- ]Use|\bFSL-|Functional Source",
    re.I)
REVIEW = re.compile(r"GPL|MPL|EPL|CDDL|EUPL|CC-BY-SA|CPL|OSL|Proprietary|Commercial|UNKNOWN|SEE LICEN|^$", re.I)
CLASSIFIER = {  # trove classifier -> SPDX-ish id, for packages that declare no SPDX licence
    "License :: OSI Approved :: BSD License": "BSD-3-Clause",
    "License :: OSI Approved :: Apache Software License": "Apache-2.0",
    "License :: OSI Approved :: MIT License": "MIT",
    "License :: OSI Approved :: ISC License (ISCL)": "ISC",
    "License :: OSI Approved :: Python Software Foundation License": "PSF-2.0",
    "License :: OSI Approved :: Mozilla Public License 2.0 (MPL 2.0)": "MPL-2.0",
    "License :: OSI Approved :: GNU Lesser General Public License v3 (LGPLv3)": "LGPL-3.0-only",
    "License :: OSI Approved :: GNU Affero General Public License v3": "AGPL-3.0-only",
    "License :: OSI Approved :: GNU General Public License v3 (GPLv3)": "GPL-3.0-only",
    "License :: Public Domain": "CC0-1.0",
}


def sh(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    r = subprocess.run(cmd, capture_output=True, text=True, **kw)
    if r.returncode != 0:
        print(f"licence gate: tooling error running {' '.join(cmd)}\n{r.stderr[-2000:]}", file=sys.stderr)
        sys.exit(2)
    return r


# ---------------------------------------------------------------- classification


def classify(expr: str) -> str:
    """-> 'deny' | 'review' | 'ok' for an SPDX-like expression (OR: best alternative; AND / list: worst)."""
    expr = expr.strip()
    if not expr:
        return "review"
    if re.search(r"\s+OR\s+", expr, re.I):
        return min((classify(p) for p in re.split(r"\s+OR\s+", expr, flags=re.I)), key=("ok", "review", "deny").index)
    if re.search(r"\s+AND\s+", expr, re.I):
        return max((classify(p) for p in re.split(r"\s+AND\s+", expr, flags=re.I)), key=("ok", "review", "deny").index)
    expr = expr.strip("() ")
    if DENY.search(expr):
        return "deny"
    if REVIEW.search(expr):
        return "review"
    return "ok"


def python_licence(c: dict) -> str:
    """One expression from a CycloneDX component's declared licences (SPDX ids first, classifiers as a fallback)."""
    ids, names = [], []
    for item in c.get("licenses") or []:
        if "expression" in item:
            ids.append(item["expression"])
            continue
        lic = item.get("license", {})
        if lic.get("id"):
            ids.append(lic["id"])
        elif lic.get("name"):
            names.append(CLASSIFIER.get(lic["name"], lic["name"]))
    got = ids or names
    return " AND ".join(dict.fromkeys(got)) if got else "UNKNOWN"


def load_allowlist() -> list[dict]:
    return json.loads((ROOT / "scripts/licence/allowlist.json").read_text())["entries"]


def allowed(c: dict, allowlist: list[dict]) -> dict | None:
    for e in allowlist:
        if e["ecosystem"] != c["ecosystem"] or not fnmatch.fnmatch(c["name"], e["name"]):
            continue
        if e.get("licence") and e["licence"] != c["licence"]:
            continue
        if e.get("version") and e["version"] != c["version"]:
            continue
        return e
    return None


# ---------------------------------------------------------------- collectors


def python_components(project: str) -> tuple[list[dict], dict]:
    """Components of backend/ or connectors/ from its lockfile + the CycloneDX document for them."""
    OUT.mkdir(parents=True, exist_ok=True)
    venv = OUT / f"venv-{project}"
    env = {**os.environ, "UV_PROJECT_ENVIRONMENT": str(venv)}
    sh(["uv", "sync", "--frozen", "--all-groups", "--no-install-project", "--project", str(ROOT / project)], env=env)
    exp = sh(["uv", "export", "--frozen", "--no-dev", "--no-hashes", "--no-emit-project", "--project",
              str(ROOT / project)]).stdout
    runtime = {re.split(r"[=<>;\[ ]", ln, maxsplit=1)[0].lower().replace("_", "-") for ln in exp.splitlines()
               if ln and not ln.startswith(("#", " ", "-"))}
    bom_path = OUT / f"{project}.cdx.json"
    sh(["uvx", "--from", CYCLONEDX_PY, "cyclonedx-py", "environment", str(venv), "--of", "JSON", "--sv", "1.6",
        "-o", str(bom_path)])
    bom = json.loads(bom_path.read_text())
    comps = []
    for c in bom.get("components", []):
        name = c["name"].lower().replace("_", "-")
        if name in OWN_PYTHON:
            continue
        comps.append({"ecosystem": "pypi", "scope": project, "name": c["name"], "version": c.get("version", ""),
                      "licence": python_licence(c), "runtime": name in runtime})
    return comps, bom


def npm_components() -> tuple[list[dict], dict]:
    lock = json.loads((ROOT / "web/package-lock.json").read_text())
    comps = []
    for path, v in lock["packages"].items():
        if not path:
            continue
        name = v.get("name") or path.split("node_modules/")[-1]
        lic = v.get("license")
        if isinstance(lic, dict):
            lic = lic.get("type")
        if isinstance(lic, list):
            lic = " OR ".join(x.get("type", str(x)) if isinstance(x, dict) else str(x) for x in lic)
        comps.append({"ecosystem": "npm", "scope": "web", "name": name, "version": v.get("version", ""),
                      "licence": lic or "UNKNOWN", "runtime": not v.get("dev", False)})
    bom_path = OUT / "web.cdx.json"
    sh(["npx", "--yes", CYCLONEDX_NPM, "--package-lock-only", "--omit", "dev", "--of", "JSON", "--sv", "1.6",
        "--output-reproducible", "-o", str(bom_path), str(ROOT / "web/package.json")], cwd=ROOT / "web")
    return comps, json.loads(bom_path.read_text())


def deploy_components() -> tuple[list[dict], list[dict]]:
    """Container images and model weights named in deploy/. -> (components, unlisted problems)."""
    known = json.loads((ROOT / "scripts/licence/components.json").read_text())
    found: dict[tuple[str, str], str] = {}  # (kind, key) -> where
    for f in sorted((ROOT / "deploy").rglob("*.y*ml")):
        text = f.read_text()
        if "helm" in f.parts:
            if "templates" in f.parts:  # Go templates: images come from the values files
                continue
            # Helm values: `repository: <image>` and TEI `model: <hub id>` entries
            for m in re.finditer(r"\brepository:\s*[\"']?([^\s\"',}#<]+)", text):
                if not m.group(1).startswith("agentsearch-"):
                    found.setdefault(("image", m.group(1)), str(f))
            for m in re.finditer(r"^\s*model:\s*[\"']?([\w.-]+/[\w.-]+)", text, re.M):
                found.setdefault(("model", m.group(1)), str(f))
            continue
        for m in re.finditer(r"^\s*image:\s*[\"']?([^\s\"'#]+)", text, re.M):
            img = re.sub(r"\$\{[^}:]*:-([^}]*)\}", r"\1", m.group(1))
            if img.startswith("agentsearch-"):  # our own images
                continue
            found.setdefault(("image", img.rsplit(":", 1)[0] if "/" not in img.rsplit(":", 1)[-1] else img), str(f))
        for m in re.finditer(r"--model-id\W+([\w.-]+/[\w.-]+)", text):  # hub ids; local paths and ${VARS} skipped
            found.setdefault(("model", m.group(1)), str(f))
    for f in sorted((ROOT / "deploy").rglob("*Dockerfile")):
        for m in re.finditer(r"^FROM\s+(\S+)", f.read_text(), re.M):
            found.setdefault(("image", m.group(1).split(":")[0]), str(f))
        # components a Dockerfile installs on top of its base image declare themselves: "# component: <kind> <name>"
        for m in re.finditer(r"^#\s*component:\s*(\w+)\s+(\S+)", f.read_text(), re.M):
            found.setdefault((m.group(1), m.group(2)), str(f))
    comps, problems = [], []
    for (kind, key), where in sorted(found.items()):
        entry = known.get(kind, {}).get(key)
        rel = str(Path(where).relative_to(ROOT))
        if not entry:
            problems.append(f"{kind} {key} (in {rel}) has no entry in scripts/licence/components.json")
            entry = {"licence": "UNKNOWN"}
        comps.append({"ecosystem": kind, "scope": rel, "name": key, "version": "", "licence": entry["licence"],
                      "runtime": True, "source": entry.get("source", "")})
    return comps, problems


# ---------------------------------------------------------------- evaluate + report


def evaluate(comps: list[dict], allowlist: list[dict]) -> tuple[list[dict], list[dict], list[dict]]:
    """-> (violations, reviewed-and-allowlisted, informational warnings)."""
    violations, excepted = [], []
    for c in comps:
        cls = classify(c["licence"])
        c["class"] = cls
        if cls == "ok":
            continue
        entry = allowed(c, allowlist)
        if entry:
            c["exception"] = entry["reason"]
            excepted.append(c)
        else:
            violations.append(c)
    return violations, excepted, []


def merged_sbom(boms: list[dict], deploy: list[dict]) -> dict:
    comps = []
    for b in boms:
        comps += b.get("components", [])
    for d in deploy:
        comps.append({"type": "container" if d["ecosystem"] == "image" else "machine-learning-model",
                      "name": d["name"], "version": d["version"] or "unversioned",
                      "licenses": [{"expression": d["licence"]}] if re.search(r"\s(AND|OR)\s", d["licence"])
                      else [{"license": {"id": d["licence"]}}],
                      "properties": [{"name": "agentsearch:declared-in", "value": d["scope"]}]})
    return {"bomFormat": "CycloneDX", "specVersion": "1.6", "version": 1,
            "metadata": {"component": {"type": "application", "name": "agentsearch"}}, "components": comps}


def report(comps: list[dict], violations: list[dict], excepted: list[dict], problems: list[str]) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "licences.json").write_text(json.dumps(comps, indent=1))
    by: dict[str, int] = {}
    for c in comps:
        by[c["licence"]] = by.get(c["licence"], 0) + 1
    with (OUT / "licences.csv").open("w") as f:
        f.write("ecosystem,scope,name,version,licence,runtime,class\n")
        for c in sorted(comps, key=lambda c: (c["ecosystem"], c["scope"], c["name"].lower())):
            f.write(",".join(f'"{c[k]}"' if "," in str(c[k]) else str(c[k]) for k in
                             ("ecosystem", "scope", "name", "version", "licence", "runtime", "class")) + "\n")
    counts: dict[str, int] = {}
    for c in comps:
        counts[c["ecosystem"]] = counts.get(c["ecosystem"], 0) + 1
    print("components:", ", ".join(f"{k}={v}" for k, v in sorted(counts.items())), f"(total {len(comps)})")
    print("licences:", ", ".join(f"{k} x{v}" for k, v in sorted(by.items(), key=lambda kv: -kv[1])[:14]), "...")
    groups: dict[tuple[str, str], list[str]] = {}
    for c in excepted:
        groups.setdefault((c["licence"], c["exception"]), []).append(f"{c['ecosystem']}:{c['name']}")
    for (lic, why), names in groups.items():
        print(f"  reviewed exception [{lic}] x{len(names)} ({', '.join(sorted(set(names))[:3])}, ...): {why[:100]}")
    for p in problems:
        print(f"  VIOLATION: {p}")
    for c in violations:
        scope = "runtime" if c["runtime"] else "dev"
        print(f"  VIOLATION: {c['ecosystem']}:{c['name']} {c['version']} [{c['licence']}] class={c['class']} ({scope}, "
              f"{c['scope']})")


def run(inject: list[dict] | None = None) -> int:
    allowlist = load_allowlist()
    comps: list[dict] = []
    boms = []
    for project in ("backend", "connectors"):
        c, b = python_components(project)
        comps += c
        boms.append(b)
    c, b = npm_components()
    comps += c
    boms.append(b)
    dcomps, problems = deploy_components()
    comps += dcomps
    comps += inject or []
    violations, excepted, _ = evaluate(comps, allowlist)
    (OUT / "sbom.cdx.json").write_text(json.dumps(merged_sbom(boms, dcomps), indent=1))
    report(comps, violations, excepted, problems)
    print(f"SBOM: {OUT.relative_to(ROOT)}/sbom.cdx.json (+ backend/connectors/web .cdx.json, licences.csv/json)")
    bad = len(violations) + len(problems)
    print("licence gate:", "FAILED" if bad else "passed", f"({bad} violation(s), {len(excepted)} reviewed exception(s))")
    return 1 if bad else 0


def selftest() -> int:
    """The gate must fail on injected forbidden licences and pass on permissive ones."""
    cases = {"AGPL-3.0-only": 1, "SSPL-1.0": 1, "BUSL-1.1": 1, "Elastic-2.0": 1, "RSALv2": 1, "Commons-Clause": 1,
             "CC-BY-NC-4.0": 1, "MIT OR AGPL-3.0-only": 0, "MIT AND AGPL-3.0-only": 1, "Apache-2.0": 0,
             "GPL-3.0-only": 2, "UNKNOWN": 2}
    want = {1: "deny", 2: "review", 0: "ok"}
    bad = [(k, classify(k), want[v]) for k, v in cases.items() if classify(k) != want[v]]
    if bad:
        print("selftest: classifier mismatch", bad)
        return 1
    OUT.mkdir(parents=True, exist_ok=True)
    fake = {"ecosystem": "pypi", "scope": "backend", "name": "injected-agpl-package", "version": "1.0",
            "licence": "AGPL-3.0-or-later", "runtime": True}
    v, _, _ = evaluate([fake], load_allowlist())
    if len(v) != 1:
        print("selftest: injected AGPL dependency was not flagged")
        return 1
    print("selftest: ok (injected AGPL-3.0-or-later dependency is a violation; classifier cases pass)")
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "selftest":
        sys.exit(selftest())
    if len(sys.argv) > 1 and sys.argv[1] == "inject-agpl":  # end-to-end proof: full run with a fake AGPL package
        sys.exit(run([{"ecosystem": "pypi", "scope": "backend", "name": "injected-agpl-package", "version": "1.0",
                       "licence": "AGPL-3.0-or-later", "runtime": True}]))
    sys.exit(run())
