"""Operator-approved roots for the files connector.

A files root is allowed when it resolves (strictly, following symlinks) to a directory equal to or under
`<files_base_dir>/<workspace>/` or one of the tenant's `allowed_file_roots`. The same check runs at the API
(create/update) and in the worker before every sync; the connector process only ever receives the resolved path.
"""
import re
from pathlib import Path
from typing import Any

from agentsearch.config import settings

SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class RootNotAllowed(ValueError):
    pass


def workspace_dir(workspace: str) -> Path | None:
    """The workspace's default directory (not created here); None for names unsafe to use as a path part."""
    if not SAFE_NAME.match(workspace or "") or ".." in workspace:
        return None
    return settings().files_base_dir / workspace


def ensure_workspace_dir(workspace: str) -> Path | None:
    d = workspace_dir(workspace)
    if d is not None:
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError:
            return None
    return d


def allowed_roots(workspace: str, extra: list[str] | None) -> list[Path]:
    """Resolved, existing allowed directories (anything that does not resolve is dropped)."""
    cands: list[str | Path] = list(extra or [])
    wd = workspace_dir(workspace)
    if wd is not None:
        cands.append(wd)
    out: list[Path] = []
    for c in cands:
        try:
            r = Path(c).resolve(strict=True)
        except (OSError, ValueError, RuntimeError):
            continue
        if r.is_dir():
            out.append(r)
    return out


def validate_root(root: Any, workspace: str, extra: list[str] | None) -> Path:
    """Return the resolved root or raise RootNotAllowed. One message for every failure, so the response does
    not reveal whether a path outside the approved roots exists."""
    msg = "root must be an existing directory under an approved root"
    if not isinstance(root, str) or not root.strip() or "\x00" in root:
        raise RootNotAllowed(msg)
    p = Path(root)
    if not p.is_absolute():
        raise RootNotAllowed("root must be an absolute path; " + msg)
    try:
        r = p.resolve(strict=True)
    except (OSError, ValueError, RuntimeError):
        raise RootNotAllowed(msg) from None
    if not r.is_dir():
        raise RootNotAllowed(msg)
    if not any(r == a or a in r.parents for a in allowed_roots(workspace, extra)):
        raise RootNotAllowed(msg)
    return r


def validate_config(kind: str, config: dict, workspace: str, extra: list[str] | None) -> dict:
    """Config with a validated, resolved root for files connectors; other kinds pass through unchanged."""
    if kind != "files":
        return config
    return {**config, "root": str(validate_root(config.get("root"), workspace, extra))}
