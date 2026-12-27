"""
Natural-language → FTS5 query builder for the corpus search.

Translates a user's question ("Will my home loan EMI go up?") into an FTS5
OR-query. Two passes:

1. **Direct tokens** — keep the user's content words (drop stopwords + short tokens).
2. **Intent expansion** — when the user uses lay vocabulary like "EMI" or "jobs",
   expand to RBI domain terms ("repo", "transmission", "lending"; "growth",
   "demand", "output"). This is what lets a non-economist ask plain-English
   questions and still hit the FTS index.

The intent map is the most important part — it's the bridge between the
user's mental model and RBI's vocabulary. Tuned for India-rates-watcher
language. Ported from joshijeet02/rbi-comms-intel.
"""
from __future__ import annotations

import re

STOPWORDS = {
    "a", "about", "an", "and", "any", "are", "as", "at",
    "been", "can", "did", "does", "do", "for", "from",
    "has", "have", "how", "in", "is", "it", "its",
    "last", "me", "my", "of", "on", "or", "since",
    "tell", "the", "their", "think", "thinking", "this",
    "to", "us", "was", "what", "when", "which", "who", "will",
    "with", "years", "year",
}

# Map natural-language concepts to RBI domain keywords. Non-exhaustive but
# covers the questions a sell-side analyst or curious lay reader would ask.
INTENT_KEYWORDS: dict[str, list[str]] = {
    "evolve":     ["inflation", "growth", "stance", "guidance", "liquidity"],
    "evolution":  ["inflation", "growth", "stance", "guidance", "liquidity"],
    "change":     ["inflation", "growth", "stance", "guidance"],
    "changed":    ["inflation", "growth", "stance", "guidance"],
    "thinking":   ["inflation", "growth", "stance", "policy"],
    "view":       ["inflation", "growth", "stance"],
    "views":      ["inflation", "growth", "stance"],
    "stance":     ["stance", "hawkish", "dovish", "accommodation"],
    "emi":        ["repo", "transmission", "rate", "lending"],
    "loan":       ["repo", "transmission", "credit", "lending"],
    "homeloan":   ["repo", "transmission", "credit"],
    "savings":    ["repo", "liquidity", "deposit"],
    "prices":     ["inflation", "food", "core", "supply"],
    "food":       ["food", "inflation", "supply", "monsoon"],
    "economy":    ["growth", "gdp", "demand", "output"],
    "jobs":       ["growth", "demand", "output", "employment"],
    "rbi":        ["inflation", "growth", "stance", "guidance", "liquidity"],
    "vote":       ["voted", "members", "favour", "against", "unanimous"],
    "dissent":    ["voted", "members", "against", "dissent"],
    "transmission": ["transmission", "lags", "lending", "deposit"],
    "monsoon":    ["monsoon", "rural", "food", "agriculture"],
    "global":     ["global", "external", "spillover", "uncertainty"],
}


def prepare_search_query(query: str) -> str:
    """
    Convert user question into an FTS5 OR-query string.

    Returns empty string if no usable terms remain (caller should treat as
    "no FTS match" and fall back to recent docs).
    """
    raw_tokens = re.findall(r"[a-zA-Z0-9]+", query.lower())

    # Expand any intent triggers to domain terms
    expansions: list[str] = []
    for token in raw_tokens:
        # "dissents" / "votes" / "loans" should trigger the same expansion
        # as the singular the map is keyed on.
        key = token if token in INTENT_KEYWORDS else token.rstrip("s")
        if key in INTENT_KEYWORDS:
            expansions.extend(INTENT_KEYWORDS[key])

    # Direct content tokens (skip stopwords + tiny tokens)
    direct_tokens = [t for t in raw_tokens if len(t) > 2 and t not in STOPWORDS]

    # Merge, dedupe (preserving order), drop blanks
    combined = list(dict.fromkeys(direct_tokens + expansions))
    if not combined:
        return ""
    return " OR ".join(combined)


# ─── Time scope ──────────────────────────────────────────────────────────────
# FTS5 ranks on term frequency alone, so "which dissents appeared in the past
# year?" used to come back with passages from 2018 and 2020. When a question
# states a period, retrieval is restricted to documents published in it.

_MONTHS = {
    m: i + 1 for i, m in enumerate([
        "january", "february", "march", "april", "may", "june", "july",
        "august", "september", "october", "november", "december",
    ])
}
_MONTH_ALT = "|".join(_MONTHS)
_NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "couple": 2, "few": 3,
}
_DAYS_PER_MEETING = 62  # the MPC meets every two months


def date_window(query: str, today=None) -> tuple[str | None, str | None]:
    """
    Return (start, end) ISO dates implied by the question, or (None, None).

      "since February 2025"            → (2025-02-01, None)
      "at the April 2026 MPC"          → (2026-04-01, 2026-05-31)  meeting + its Minutes
      "in the past year" / "last year" → (today - 365d, None)
      "the last three meetings"        → (today - 3 meetings, None)
      "latest" / "recent" / "will ..." → (today - 2 meetings, None)
    """
    from datetime import date, timedelta

    today = today or date.today()
    q = query.lower()

    m = re.search(rf"since\s+({_MONTH_ALT})\s+(\d{{4}})", q)
    if m:
        return f"{int(m.group(2)):04d}-{_MONTHS[m.group(1)]:02d}-01", None
    m = re.search(r"since\s+(\d{4})", q)
    if m:
        return f"{m.group(1)}-01-01", None

    m = re.search(rf"\b({_MONTH_ALT})\s+(\d{{4}})\b", q)
    if m:
        year, month = int(m.group(2)), _MONTHS[m.group(1)]
        # Through the end of the following month, so the Minutes published
        # two weeks after the meeting are in scope too.
        end_year, end_month = (year, month + 2) if month <= 10 else (year + 1, month - 10)
        end = date(end_year, end_month, 1) - timedelta(days=1)
        return f"{year:04d}-{month:02d}-01", end.isoformat()

    m = re.search(
        r"(?:past|last)\s+(\d+|one|two|three|four|five|six|couple|few)?\s*"
        r"(?:of\s+)?(year|month|meeting|mpc|polic)", q,
    )
    if m:
        raw = m.group(1)
        n = int(raw) if raw and raw.isdigit() else _NUMBER_WORDS.get(raw or "one", 1)
        days = {"year": 365, "month": 31}.get(m.group(2), _DAYS_PER_MEETING)
        # +3 weeks so the Minutes of the earliest meeting in scope are included
        return (today - timedelta(days=n * days + 21)).isoformat(), None

    # Present- and future-tense questions ("Will my EMI go up?", "Are rates
    # likely to be cut?") are about where policy stands now.
    if re.search(
        r"\b(latest|recent|recently|currently|current|now|soon|today|will|"
        r"likely|going to|next)\b", q,
    ):
        return (today - timedelta(days=2 * _DAYS_PER_MEETING + 21)).isoformat(), None

    return None, None


def build_context_window(rows: list[dict]) -> str:
    """Format retrieval results as a citation-ready LLM context block."""
    blocks = []
    for row in rows:
        blocks.append(
            f"[{row['chunk_id']}] {row['title']} ({row['published_at']})\n"
            f"{row['text']}"
        )
    return "\n\n".join(blocks)
