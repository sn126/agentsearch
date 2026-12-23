"""Init container of every app pod: wait until each migration shipped in this image is applied.

The migration hook Job applies them (helm pre-install/pre-upgrade, or post-install with bundled Postgres); this keeps a
new pod from serving on an older schema, and an old pod's check passes on a newer schema (expand-only migrations).
Uses only the image's own settings and migration directory, so it works with any backend image version.
"""
import os
import sys
import time

import psycopg

from agentsearch.config import settings
from agentsearch.db.migrate import MIGRATIONS

try:
    from agentsearch.db import tls_kwargs
except ImportError:  # images before the TLS settings
    def tls_kwargs(url):
        return {}

want = {f.name for f in MIGRATIONS.glob("*.sql")}
url = settings().system_database_url
deadline = time.monotonic() + float(os.environ.get("AS_WAIT_MIGRATIONS_S", "900"))
while True:
    try:
        with psycopg.connect(url, connect_timeout=5, **tls_kwargs(url)) as conn:
            done = {r[0] for r in conn.execute("SELECT name FROM schema_migrations")}
        missing = sorted(want - done)
        if not missing:
            print(f"schema current: {len(want)} migrations applied", flush=True)
            sys.exit(0)
        msg = f"waiting for {len(missing)} migration(s), first {missing[0]}"
    except Exception as e:  # database not up yet, or schema_migrations not created yet
        msg = f"waiting for the database: {type(e).__name__}"
    if time.monotonic() > deadline:
        print(f"gave up: {msg}", file=sys.stderr)
        sys.exit(1)
    print(msg, flush=True)
    time.sleep(5)
