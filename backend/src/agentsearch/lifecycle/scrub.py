"""Rewrite JSON documents (run outputs, events, task checkpoints, sync state) so they no longer name or quote an
erased document, keeping their shape.

- an object that names the document (doc_id / chunk_id / source_id) becomes a tombstone that keeps its citation id
  (`sid`) and drops everything else (title, uri, excerpt, ...);
- an object key that is the document id (or, in connector-scoped state, the source id) is dropped with its value;
- a list element equal to the id is dropped; any other string has the id replaced by its `erased:<sha256>` ref.
"""
from typing import Any

DOC_KEYS = ("doc_id", "chunk_id", "id")
KEEP_KEYS = ("sid", "doc_version", "role", "step", "listed")


def tombstone(ref: str, original: dict[str, Any]) -> dict[str, Any]:
    out = {k: original[k] for k in KEEP_KEYS if k in original}
    return {**out, "doc_id": ref, "erased": True}


class Scrubber:
    def __init__(self, doc_id: str, ref: str, source_id: str | None = None):
        """source_id: also match the bare source id (only for state scoped to the document's connector, where a
        short source id like `notes.md` cannot be confused with another connector's)."""
        self.doc_id, self.ref, self.source_id = doc_id, ref, source_id
        self.changed = 0

    def _names(self, v: Any) -> bool:
        return isinstance(v, str) and (v == self.doc_id or v.startswith(self.doc_id + "#")
                                       or (self.source_id is not None and v == self.source_id))

    def __call__(self, obj: Any) -> Any:
        if isinstance(obj, dict):
            if any(self._names(obj.get(k)) for k in DOC_KEYS) or (
                    self.source_id is not None and obj.get("source_id") == self.source_id):
                self.changed += 1
                return tombstone(self.ref, obj)
            out = {}
            for k, v in obj.items():
                if self._names(k) or (isinstance(k, str) and self.doc_id in k):
                    self.changed += 1
                    continue
                out[k] = self(v)
            return out
        if isinstance(obj, list):
            out_l = []
            for v in obj:
                if self._names(v):
                    self.changed += 1
                    continue
                out_l.append(self(v))
            return out_l
        if isinstance(obj, str) and self.doc_id in obj:
            self.changed += 1
            return obj.replace(self.doc_id, self.ref)
        return obj
