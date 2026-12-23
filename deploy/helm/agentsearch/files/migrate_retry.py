"""First migration of a release with bundled Postgres: the database is created by the same install, so retry
`agentsearch.cli migrate` until it succeeds or AS_MIGRATE_RETRY_S (default 600) runs out."""
import os
import subprocess
import sys
import time

deadline = time.monotonic() + float(os.environ.get("AS_MIGRATE_RETRY_S", "600"))
while True:
    rc = subprocess.run([sys.executable, "-m", "agentsearch.cli", "migrate"]).returncode
    if rc == 0 or time.monotonic() > deadline:
        sys.exit(rc)
    print("migrate: database not ready, retrying in 5s", file=sys.stderr, flush=True)
    time.sleep(5)
