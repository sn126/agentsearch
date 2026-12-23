"""Object store: local directory (S3 backend later)."""
from pathlib import Path

from agentsearch.config import settings


def _path(key: str) -> Path:
    root = settings().object_store_dir.resolve()
    p = (root / key).resolve()
    if root not in p.parents and p != root:
        raise ValueError(f"key escapes object store: {key}")
    return p


def put_bytes(key: str, data: bytes) -> str:
    p = _path(key)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(p)
    return key


def put_text(key: str, text: str) -> str:
    return put_bytes(key, text.encode())


def get_bytes(key: str) -> bytes:
    return _path(key).read_bytes()


def get_text(key: str) -> str:
    return get_bytes(key).decode()


def exists(key: str) -> bool:
    return _path(key).exists()


def delete(key: str) -> bool:
    """Remove one object. -> whether it existed. Idempotent."""
    p = _path(key)
    try:
        p.unlink()
    except FileNotFoundError:
        return False
    _prune_empty(p.parent)
    return True


def list_keys(prefix: str = "") -> list[str]:
    """Every object key under `prefix` (a directory-like prefix), sorted. Temporary files are included: a crashed
    put leaves `.tmp` files that hold data too."""
    root = settings().object_store_dir.resolve()
    base = _path(prefix) if prefix else root
    if base.is_file():
        return [prefix]
    if not base.is_dir():
        return []
    return sorted(str(f.relative_to(root)) for f in base.rglob("*") if f.is_file())


def delete_prefix(prefix: str) -> int:
    """Remove every object under `prefix`. -> objects removed."""
    return sum(1 for k in list_keys(prefix) if delete(k))


def modified_at(key: str) -> float:
    """POSIX mtime of the object (staging cleanup)."""
    return _path(key).stat().st_mtime


def _prune_empty(d: Path) -> None:
    """Remove empty directories up to the store root (directory names can carry identifiers)."""
    root = settings().object_store_dir.resolve()
    while d != root and root in d.parents:
        try:
            d.rmdir()
        except OSError:
            return
        d = d.parent
