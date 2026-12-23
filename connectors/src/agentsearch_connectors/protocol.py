"""stdio NDJSON protocol helpers shared by connectors. Never imports agentsearch."""
import json
import sys
from collections.abc import Callable, Iterable
from typing import Any

Handler = Callable[[dict[str, Any]], Iterable[dict[str, Any]]]


def emit(rec: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(rec, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main(handlers: dict[str, Handler], argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1 or argv[0] not in handlers:
        print(f"usage: <{'|'.join(handlers)}>", file=sys.stderr)
        return 2
    raw = sys.stdin.read()
    payload = json.loads(raw) if raw.strip() else {}
    try:
        for rec in handlers[argv[0]](payload):
            emit(rec)
    except Exception as e:
        print(f"{type(e).__name__}: {e}", file=sys.stderr)
        return 1
    return 0
