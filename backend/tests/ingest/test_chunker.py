from agentsearch.ingest.chunker import approx_tokens, chunk_text
from agentsearch.ingest.writer import content_hash


def test_empty_and_short():
    assert chunk_text("") == [] and chunk_text("  \n\n ") == []
    assert chunk_text("One short sentence.") == ["One short sentence."]


def _sentences(n):
    return " ".join(f"Sentence number {i} has exactly seven words." for i in range(n))


def test_windows_and_overlap():
    text = _sentences(200)  # 1600 words
    chunks = chunk_text(text)
    assert len(chunks) > 3
    for c in chunks:
        assert approx_tokens(c) <= 400 + 10
    # consecutive chunks overlap (last sentence of chunk i opens chunk i+1's region)
    for a, b in zip(chunks, chunks[1:]):
        tail = a.split(". ")[-1]
        assert tail in b
    # sentence-aligned: every chunk starts at a sentence start and ends at a period
    assert all(c.startswith("Sentence number") and c.endswith(".") for c in chunks)
    # coverage: every sentence appears somewhere
    joined = " ".join(chunks)
    assert all(f"Sentence number {i} " in joined for i in range(200))


def test_paragraph_boundaries_kept():
    text = "Para one is here.\n\nPara two is here."
    assert chunk_text(text) == [text]


def test_giant_sentence_is_cut():
    text = " ".join(f"w{i}" for i in range(2000))
    chunks = chunk_text(text)
    assert len(chunks) >= 6 and all(approx_tokens(c) <= 410 for c in chunks)


def test_content_hash_covers_text_acl_title():
    base = content_hash("t", ["b", "a"], "T")
    assert base == content_hash("t", ["a", "b"], "T")
    assert base != content_hash("t2", ["a", "b"], "T")
    assert base != content_hash("t", ["a"], "T")
    assert base != content_hash("t", ["a", "b"], "T2")
    assert content_hash("ab", ["c"], "") != content_hash("a", ["bc"], "")
