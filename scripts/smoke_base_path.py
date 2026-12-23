"""Helpers of scripts/smoke-base-path (run in the backend venv).

proxy <port> <api port> <web port>   route by path: the `path:` regexes are read from docs/operations.md,
                                     paths are passed on unchanged, anything unmatched gets "company site"
check <public url> <file with the bootstrap output>
"""
import http.client
import re
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx

RULES_DOC = Path(__file__).resolve().parents[1] / "docs/operations.md"
HOP = {"connection", "transfer-encoding", "keep-alive", "content-length"}


def rules() -> list[tuple[str, int]]:
    found = re.findall(r"^ +path: (\S+)\n +service: http://127\.0\.0\.1:(\d+)$", RULES_DOC.read_text(), re.M)
    assert [p for _, p in found] == ["8121", "8120"], found
    return [(pattern, int(port)) for pattern, port in found]


def proxy(port: int, api: int, web: int) -> None:
    table = [(re.compile(pattern), {8121: api, 8120: web}[p]) for pattern, p in rules()]

    class Handler(BaseHTTPRequestHandler):
        def handle_any(self):
            body = self.rfile.read(int(self.headers.get("content-length") or 0))
            path = self.path.split("?", 1)[0]
            target = next((p for rx, p in table if rx.search(path)), None)
            if target is None:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"company site")
                return
            conn = http.client.HTTPConnection("127.0.0.1", target, timeout=60)
            conn.request(self.command, self.path, body, dict(self.headers))  # Host unchanged, like a reverse proxy
            r = conn.getresponse()
            self.send_response(r.status)
            for k, v in r.getheaders():
                if k.lower() not in HOP:
                    self.send_header(k, v)
            self.send_header("x-smoke-target", "api" if target == api else "web")
            self.end_headers()
            while chunk := r.read1(65536):
                self.wfile.write(chunk)
                self.wfile.flush()

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = handle_any

        def log_message(self, *a): ...

    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()


def check(base: str, keyfile: str) -> None:
    origin, prefix = re.fullmatch(r"(https?://[^/]+)(/.+)", base).groups()
    key = re.search(r"ask_[\w-]+", Path(keyfile).read_text()).group()
    n = 0

    def ok(cond, what):
        nonlocal n
        n += 1
        print(("ok   " if cond else "FAIL ") + what)
        if not cond:
            sys.exit(1)

    with httpx.Client(headers={"origin": origin}, timeout=30) as c:
        for path in ("/healthz", "/signin"):  # wait for both processes
            for _ in range(120):
                try:
                    if c.get(base + path).status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(0.5)

        ok(c.get(origin + "/").text == "company site" and c.get(base + "x").text == "company site",
           "the rest of the host is left to the company site")
        r = c.get(base + "/")
        ok(r.status_code == 308 and r.headers["location"] in (prefix, base), "/ drops its slash within the prefix")
        assets: set[str] = set()
        for path in ("", "/signin", "/signup", "/chat", "/connectors", "/admin", "/auth/callback"):
            r = c.get(base + path)
            nonce = re.search(r"'nonce-([^']+)'", r.headers.get("content-security-policy", ""))
            ok(r.status_code == 200 and r.headers["x-smoke-target"] == "web", f"page {path or '(project page)'}")
            ok(nonce and f'nonce="{nonce[1]}"' in r.text, "  has its content policy and nonce")
            links = [u for u in re.findall(r'(?:src|href)="(/[^"]*)"', r.text)]
            ok(links and all(u == prefix or u.startswith((prefix + "/", prefix + "?")) for u in links),
               f"  all {len(links)} root-relative links and assets carry the prefix")
            assets |= {u for u in links if "/_next/" in u or "favicon" in u}
            if path == "":
                ok("<title>agentsearch" in r.text, "  is titled agentsearch")
                for target in ("/docs", "/openapi.json", "/llms.txt", "/healthz", "/signin"):
                    ok(f'href="{prefix}{target}"' in r.text, f"  links to {prefix}{target}")
        ok(assets and all(c.get(origin + a.replace("&amp;", "&")).status_code == 200 for a in assets),
           f"{len(assets)} assets load")

        for path in ("/v1", "/docs", "/openapi.json", "/llms.txt", "/healthz"):
            r = c.get(base + path)
            ok(r.status_code == 200 and r.headers["x-smoke-target"] == "api", f"API {path}")
        ok(f"'{prefix}/openapi.json'" in c.get(base + "/docs").text, "docs page loads its own openapi.json")
        r = c.get(base + "/scim/v2/Users")
        ok(r.status_code == 401 and r.headers["x-smoke-target"] == "api", "SCIM reaches the API")

        r = c.get(base + "/v1/auth/google/start", params={"return_to": prefix + "/chat"})
        ok(r.status_code == 302 and httpx.URL(r.headers["location"]).params["redirect_uri"]
           == base + "/v1/auth/oidc/callback", "Google sign-in sends the prefixed redirect URI")
        r = c.get(base + "/v1/auth/oidc/callback", params={"state": "nope"})
        ok(r.headers["location"].startswith(base + "/auth/callback#error="), "callback returns to the prefixed page")

        r = c.post(base + "/v1/auth/session", json={"api_key": key})
        ok(r.status_code == 200 and f"path={prefix};" in (r.headers["set-cookie"] + ";").lower(),
           "sign-in sets a cookie limited to the prefix")
        csrf = r.json()["csrf_token"]
        ok(c.get(base + "/v1/me").json()["email"] == "boss@smoke.test", "the cookie signs requests in")
        ok("cookie" not in c.build_request("GET", origin + "/").headers, "the cookie is not sent to the company site")
        ok(c.post(base + "/v1/keys", json={}).status_code == 403, "a write without the CSRF token is refused")
        ok(c.post(base + "/v1/keys", json={}, headers={"x-csrf-token": csrf}).status_code == 201,
           "a write with it succeeds")
    print(f"{n} checks passed")


if __name__ == "__main__":
    if sys.argv[1] == "proxy":
        proxy(*map(int, sys.argv[2:5]))
    else:
        check(*sys.argv[2:4])
