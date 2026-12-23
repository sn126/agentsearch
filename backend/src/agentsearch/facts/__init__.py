"""Fact layer: exact counts, sums and lists over typed documents.

  ingest -> facts.extract task: classify (rules, then the `extract` stage model when unsure) -> extract (rules,
  optional GLiNER, optional model with a per-type JSON schema) -> verify every value against its quote -> store
  (doc_card + fact rows with provenance) -> facts.resolve (entity aliases).
  agent -> query_documents: filter / count / sum / group over the asker's visible, current, verified facts, with
  coverage and the count-equals-citations gate (consistency.py).

Modules: schemas (types and fields), normalize (typed parsers), verify, rules (T0), gliner (optional T0 NER),
llm (model extraction), pipeline, resolve (name clusters), store (tables, purge registry), query, consistency,
tasks (task kinds, backfill).
"""
