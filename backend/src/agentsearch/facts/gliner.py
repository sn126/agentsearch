"""Optional GLiNER party detector for the no-LLM tier (T0).

GLiNER (github.com/urchade/GLiNER, Apache-2.0) with Apache-2.0 weights only: the default `urchade/gliner_medium-v2.1`
(licence apache-2.0 on its model card; DeBERTa-v3 base encoder, MIT). It is not a dependency of the product image:
install it where T0 runs (`uv pip install gliner sentencepiece "transformers<4.48"`, which pulls torch; newer
transformers fail to load the DeBERTa-v3 tokenizer, checked 2026-12-17) and set AS_FACTS_GLINER_MODEL; without the
package the rules tier runs alone. Weight licences are listed in scripts/licence/components.json.

Use: organisation spans in the opening of a contract-like document, kept only when they sit in a parties sentence
("between ... and ...", "Customer:", "Supplier:", "Client:") and are not already found by the rules. The quote is
that sentence, so verification is the same as for every other value.
"""
from __future__ import annotations

import asyncio
import re
from functools import lru_cache

from agentsearch.facts import normalize as N
from agentsearch.facts.schemas import FieldValue

DEFAULT_MODEL = "urchade/gliner_medium-v2.1"
ALLOWED = {"urchade/gliner_medium-v2.1", "urchade/gliner_small-v2.1", "urchade/gliner_multi-v2.1",
           "urchade/gliner_large-v2.1"}  # Apache-2.0 model cards (checked 2026-12-17)
_CUE = re.compile(r"\bbetween\b|\b(?:customer|client|supplier|vendor|processor|controller|bill(?:ed)? to)\s*:", re.IGNORECASE)
THRESHOLD = 0.5


@lru_cache(maxsize=2)
def _model(name: str):
    from gliner import GLiNER  # optional dependency

    return GLiNER.from_pretrained(name)


def available() -> bool:
    try:
        import gliner  # noqa: F401
    except ImportError:
        return False
    return True


class Gliner:
    def __init__(self, model: str = DEFAULT_MODEL):
        if model not in ALLOWED:
            raise ValueError(f"GLiNER model {model} is not on the Apache-2.0 allowlist {sorted(ALLOWED)}")
        self.name = model

    def _spans(self, text: str) -> list[dict]:
        return _model(self.name).predict_entities(text, ["organization", "company"], threshold=THRESHOLD)

    async def parties(self, text: str, found: list[FieldValue], self_names: list[str] | None) -> list[FieldValue]:
        head = text[:2000]
        have = {N.name_norm(str(f.value)) for f in found if f.field == "party"}
        ents = await asyncio.to_thread(self._spans, head)
        out = []
        for e in ents:
            name = N.clean_party(e["text"])
            k = N.name_norm(name)
            if not k or k in have or len(k) < 3:
                continue
            # the sentence around the span must be a parties sentence
            s0 = max(head.rfind("\n", 0, e["start"]), head.rfind(". ", 0, e["start"])) + 1
            s1 = min([i for i in (head.find("\n", e["end"]), head.find(". ", e["end"])) if i >= 0] or [len(head)])
            sentence = head[s0:s1 + 1].strip()
            if not _CUE.search(sentence):
                continue
            have.add(k)
            out.append(FieldValue("party", "party", name, sentence, "gliner", confidence=float(e.get("score", 0.5))))
        return out
