"""Tests for the NL → FTS5 query builder."""
from engine.retrieval import (
    INTENT_KEYWORDS, build_context_window, prepare_search_query,
)


def test_direct_tokens_kept():
    q = prepare_search_query("inflation forecast for 2026")
    assert "inflation" in q
    assert "forecast" in q
    # Stopwords are dropped
    assert "for" not in q.split(" OR ")


def test_stopwords_filtered():
    q = prepare_search_query("what is the stance")
    # "what" and "is" and "the" are stopwords
    parts = q.split(" OR ")
    assert "what" not in parts and "the" not in parts and "is" not in parts


def test_intent_expansion_emi():
    """'EMI' is lay vocabulary; should expand to RBI domain terms."""
    q = prepare_search_query("Will my home loan EMI go up?")
    parts = q.split(" OR ")
    assert "repo" in parts
    assert "transmission" in parts


def test_intent_expansion_food():
    q = prepare_search_query("Are food prices stabilizing?")
    parts = q.split(" OR ")
    # 'food' triggers expansion to inflation/supply/monsoon
    assert "monsoon" in parts or "supply" in parts


def test_empty_query_returns_empty_string():
    """No usable terms after filtering — caller treats as 'no FTS match'."""
    assert prepare_search_query("") == ""
    assert prepare_search_query("the in is to a") == ""


def test_combined_or_joined():
    q = prepare_search_query("growth and inflation")
    assert " OR " in q


def test_intent_keywords_have_unique_targets():
    """Sanity: each intent maps to a non-empty list of domain terms."""
    for token, expansions in INTENT_KEYWORDS.items():
        assert expansions, f"INTENT_KEYWORDS[{token!r}] is empty"
        assert all(isinstance(t, str) for t in expansions)


def test_build_context_window_formats_with_citations():
    rows = [
        {"chunk_id": "doc-1::0", "title": "Title A", "published_at": "2026-04-08", "text": "Body A."},
        {"chunk_id": "doc-2::1", "title": "Title B", "published_at": "2026-02-06", "text": "Body B."},
    ]
    out = build_context_window(rows)
    assert "[doc-1::0]" in out
    assert "[doc-2::1]" in out
    assert "Title A" in out and "Body A." in out


# ─── Time scope + fallback snippets (Dec 2026 audit) ─────────────────────────

from datetime import date

import pytest

from engine.retrieval import date_window

_TODAY = date(2026, 12, 27)


@pytest.mark.parametrize("question,expected", [
    ("How has the MPC described transmission lags since February 2025?",
     ("2025-02-01", None)),
    ("What did Dr. Nagesh Kumar say about growth at the April 2026 MPC?",
     ("2026-04-01", "2026-05-31")),
    ("What happened at the December 2025 meeting?", ("2025-12-01", "2026-01-31")),
    ("When did food inflation language first soften in the cycle?", (None, None)),
])
def test_date_window_explicit(question, expected):
    assert date_window(question, _TODAY) == expected


def test_date_window_relative():
    start, end = date_window("Which dissents appeared in the past year?", _TODAY)
    assert end is None and "2025-11-15" < start < "2025-12-28"
    start, _ = date_window("Has the stance changed in the last three meetings?", _TODAY)
    assert "2026-05-01" < start < "2026-07-01"
    start, _ = date_window("Will my home loan EMI go up?", _TODAY)
    assert start > "2026-07-01"


def test_plural_triggers_intent_expansion():
    parts = prepare_search_query("Which dissents appeared?").split(" OR ")
    assert "voted" in parts and "against" in parts


def test_fallback_answer_quotes_the_passage_not_its_paragraph_number():
    """Passages start with their paragraph number; the fallback used to
    return just '29.' and Markdown turned the citation into a list item."""
    from ai.brief import _fallback_cited_answer
    rows = [{
        "chunk_id": "rbi-pr-1::29", "published_at": "2026-12-18",
        "text": "29. Dr. Nagesh Kumar voted against the resolution. He argued "
                "that a 25 bps increase was sufficient.",
    }]
    answer = _fallback_cited_answer("q", rows)
    assert "Dr. Nagesh Kumar voted against the resolution." in answer
    assert "rbi-pr-1::29" in answer and "2026-12-18" in answer
