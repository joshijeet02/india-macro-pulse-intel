"""
Extract structured numeric facts from an MPC Governor's Statement / Resolution.

Targets the templated phrasings RBI uses every meeting:
  - Repo rate decision: "policy repo rate ... unchanged at 6.50 per cent" /
    "reduced by 25 basis points to 6.25 per cent"
  - Vote split: "5 members voted in favour ... 1 member voted against"
  - Stance: "remain neutral" / "withdrawal of accommodation" / "remain accommodative"
  - GDP projection: "real GDP growth for 2026-27 is projected at 6.9 per cent"
  - CPI projection: "CPI inflation for 2026-27 is projected at 4.6 per cent"

Returns None on parse failure for any required field; returns a partial dict
when only optional fields fail (e.g. a Minutes document has vote splits but
no projections).

All extracted numbers go through bounds checks. Repo rate ∈ [0, 12].
GDP/CPI projections ∈ [-12, 15] (2020-21 real GDP was projected at -7.5).
Vote split sums to 6.
"""
from __future__ import annotations

import logging
import re
from typing import Optional

log = logging.getLogger(__name__)

# Bounds — anything outside is almost certainly a misparse
REPO_RATE_BOUNDS = (0.0, 12.0)
PROJECTION_BOUNDS = (-12.0, 15.0)
MPC_MEMBERS = 6  # statutory composition


# ─── Repo rate ───────────────────────────────────────────────────────────────

_REPO_PATTERNS = [
    # "reduce/increase the policy repo rate ... by N basis points (bps) to X.XX per cent"
    # also "... by 25 basis points from 6.5 per cent to 6.25 per cent" (2016-19
    # Resolutions) and "... by 40 bps to 4.0 per cent" (May 2020).
    # — verb BEFORE "policy repo rate", with optional parentheticals "(LAF)" between
    # "rate" and "by N basis points", and optional "(bps)" after the number.
    re.compile(
        r"(?P<dir>reduce|increase|cut|raise|reduced|increased|cut|raised|"
        r"reducing|increasing|cutting|raising)"
        r"\s+(?:the\s+)?policy\s+repo\s+rate\b[^.]{0,150}?"
        r"by\s+(?P<bps>\d+)\s+(?:basis\s+points?(?:\s*\(bps?\))?|bps)"
        r"(?:\s+from\s+\d+(?:\.\d+)?\s*per\s*cent)?"
        r"\s+to\s+(?P<rate>\d+(?:\.\d+)?)\s*per\s*cent",
        re.IGNORECASE | re.DOTALL,
    ),
    # "policy repo rate ... reduced/increased by N basis points to X.XX per cent"
    # — verb AFTER "policy repo rate" (older RBI phrasing).
    re.compile(
        r"policy\s+repo\s+rate\s+(?:was\s+)?(?P<dir>reduced|increased|cut|raised)"
        r"\s+by\s+(?P<bps>\d+)\s+basis\s+points?(?:\s*\(bps?\))?"
        r"\s+to\s+(?P<rate>\d+(?:\.\d+)?)\s*per\s*cent",
        re.IGNORECASE,
    ),
    # Flexible "policy repo rate ... unchanged at X.XX per cent"
    re.compile(
        r"policy\s+repo\s+rate\b[^.]{0,150}?unchanged\s+at\s+"
        r"(\d+(?:\.\d+)?)\s*per\s*cent",
        re.IGNORECASE | re.DOTALL,
    ),
    # "keep the policy repo rate ... at X.XX per cent"
    re.compile(
        r"keep\s+the\s+policy\s+repo\s+rate\b[^.]{0,150}?at\s+"
        r"(\d+(?:\.\d+)?)\s*per\s*cent",
        re.IGNORECASE | re.DOTALL,
    ),
    # Catch-all
    re.compile(
        r"policy\s+repo\s+rate\s+at\s+(\d+(?:\.\d+)?)\s*per\s*cent",
        re.IGNORECASE,
    ),
]

# Lookup for changes in basis points (negative for cut)
def _change_sign(direction: str) -> int:
    d = direction.lower()
    if d in ("reduce", "reduced", "reducing", "cut", "cutting"):
        return -1
    if d in ("increase", "increased", "increasing", "raise", "raised", "raising", "hike", "hiked"):
        return +1
    return 0


def extract_repo_rate(text: str) -> tuple[Optional[float], Optional[int]]:
    """
    Return (repo_rate, change_bps). change_bps is 0 for unchanged decisions.
    """
    for pat in _REPO_PATTERNS:
        m = pat.search(text)
        if not m:
            continue
        # Pattern with named change group?
        if "dir" in pat.groupindex:
            try:
                rate = float(m.group("rate"))
                bps = int(m.group("bps")) * _change_sign(m.group("dir"))
            except (ValueError, TypeError):
                continue
            if REPO_RATE_BOUNDS[0] <= rate <= REPO_RATE_BOUNDS[1]:
                return rate, bps
        else:
            try:
                rate = float(m.group(1))
            except (ValueError, TypeError):
                continue
            if REPO_RATE_BOUNDS[0] <= rate <= REPO_RATE_BOUNDS[1]:
                return rate, 0
    return None, None


# ─── Vote split ──────────────────────────────────────────────────────────────

# "5 members voted in favour ... 1 member voted against"
# "Dr. ... voted against the proposed reduction"
_VOTE_PATTERNS = [
    # "5 members voted in favour ... 1 member voted against"
    # Also: "5 members voted in favour, 1 against" (members optional after comma)
    re.compile(
        r"(?P<for>\d+)\s+members?\s+(?:voted\s+)?in\s+favou?r"
        r"[^.]*?(?P<against>\d+)\s+(?:members?\s+)?(?:voted\s+)?against",
        re.IGNORECASE | re.DOTALL,
    ),
    # "vote by 5 to 1"
    re.compile(
        r"vote(?:d|s)?\s+by\s+(?P<for>\d+)\s+to\s+(?P<against>\d+)",
        re.IGNORECASE,
    ),
    # Various unanimity phrasings — RBI uses different ones in different cycles:
    # "voted unanimously to keep / reduce ..."
    # "MPC voted unanimously"
    # "all six members ... voted unanimously"
    # "All members of the MPC voted to ..."
    re.compile(
        r"(?:MPC|members?|committee)\s+(?:[a-z\s]{0,40})?voted\s+unanimous(?:ly)?",
        re.IGNORECASE,
    ),
    re.compile(
        r"unanimous(?:ly)?\s+(?:decision|vote|voted)",
        re.IGNORECASE,
    ),
]

# "All six members voted ..." / "all five members of the MPC ..." — used to
# detect the actual quorum size when a unanimity pattern fires (handles the
# vacancy case where the MPC was meeting with 5 members instead of 6).
_QUORUM_NUMBER_WORDS = {
    "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
}
_QUORUM_PATTERN = re.compile(
    r"all\s+(?P<count>\d+|two|three|four|five|six|seven)\s+members?",
    re.IGNORECASE,
)


# RBI votes on two things at most meetings: the repo rate and the stance.
# Only the RATE vote belongs in vote_for / vote_against, so the majority and
# unanimity phrasings below are matched sentence by sentence and accepted only
# when the sentence is about the rate. Without that scoping, "decided by a
# majority of 5 out of 6 members to remain focused on withdrawal of
# accommodation" (a stance vote) would be recorded as the rate vote.
_SENTENCE_SPLIT_RX = re.compile(r"(?<=[.;])\s+(?=[A-Z])")
_RATE_WORD_RX = re.compile(r"\brates?\b", re.IGNORECASE)
_UNANIMOUS_RX = re.compile(r"\bunanimous(?:ly)?\b", re.IGNORECASE)
_COUNT_WORD = r"\d+|two|three|four|five|six|seven"
# "a majority of 5 out of 6 members" / "a majority of five members out of six"
_MAJORITY_OUT_OF_RX = re.compile(
    rf"majority\s+of\s+(?P<for>{_COUNT_WORD})\s+(?:members?\s+)?out\s+of\s+"
    rf"(?P<total>{_COUNT_WORD})",
    re.IGNORECASE,
)
# "a majority of 5 to 1" / "a 5 to 1 majority" / "a 4:2 majority"
_MAJORITY_TO_RX = re.compile(
    r"majority\s+of\s+(?P<for>\d+)\s*(?:to|:|-|–)\s*(?P<against>\d+)"
    r"|(?P<for2>\d+)\s*(?:to|:|-|–)\s*(?P<against2>\d+)\s+majority",
    re.IGNORECASE,
)


def _count(raw: str) -> Optional[int]:
    raw = raw.lower()
    if raw.isdigit():
        return int(raw)
    return _QUORUM_NUMBER_WORDS.get(raw)


def _plausible_split(f: Optional[int], a: Optional[int]) -> bool:
    """A split is plausible for a 4-7 member committee with a real majority."""
    return (
        f is not None and a is not None
        and a >= 0 and f > a and 4 <= f + a <= 7
    )


def _vote_in(fragment: str, full_text: str) -> tuple[Optional[int], Optional[int]]:
    m = _MAJORITY_OUT_OF_RX.search(fragment)
    if m:
        f, total = _count(m.group("for")), _count(m.group("total"))
        if f is not None and total is not None and _plausible_split(f, total - f):
            return f, total - f
    m = _MAJORITY_TO_RX.search(fragment)
    if m:
        f = int(m.group("for") or m.group("for2"))
        a = int(m.group("against") or m.group("against2"))
        if _plausible_split(f, a):
            return f, a
    if _UNANIMOUS_RX.search(fragment):
        return _parse_quorum_count(full_text), 0
    return None, None


def _rate_sentence_vote(text: str) -> tuple[Optional[int], Optional[int]]:
    """
    Vote split stated in a sentence that is about the policy rate.

    RBI sometimes puts both votes in one sentence — "voted unanimously to
    maintain status quo with regard to the policy repo rate and by a majority
    of 5 to 1 to retain the accommodative policy stance" — so the part of the
    sentence up to the word "rate" is read first; the remainder is consulted
    only when it does not go on to talk about the stance.
    """
    flat = " ".join(text.split())
    for sentence in _SENTENCE_SPLIT_RX.split(flat):
        rate = _RATE_WORD_RX.search(sentence)
        if not rate:
            continue
        f, a = _vote_in(sentence[: rate.end()], text)
        if f is None:
            rest = sentence[rate.end():]
            if not re.search(r"stance|accommodati", rest, re.IGNORECASE):
                f, a = _vote_in(rest, text)
        if f is not None:
            return f, a
    return None, None


def extract_vote_split(text: str) -> tuple[Optional[int], Optional[int]]:
    """
    Return (for, against) for the vote on the policy RATE. Unanimous votes
    return (quorum, 0); both None if the document does not state the split
    (the Minutes then supply it — see seed.historical_data).
    """
    # Rate-scoped majority / unanimity phrasing — the form RBI has used in
    # every Governor's Statement since 2022.
    f, a = _rate_sentence_vote(text)
    if f is not None:
        return f, a

    # Explicit head-counts: "5 members voted in favour ... 1 voted against"
    for pat in _VOTE_PATTERNS[:2]:
        m = pat.search(text)
        if not m:
            continue
        try:
            f = int(m.group("for"))
            a = int(m.group("against"))
        except (ValueError, TypeError):
            continue
        # Sanity: should sum to 6 (statutory MPC size)
        if 0 <= f <= MPC_MEMBERS and 0 <= a <= MPC_MEMBERS and (f + a) == MPC_MEMBERS:
            return f, a

    # Unanimity with no rate word in the sentence. Trust it only when the
    # document carries no separate rate-decision sentence; otherwise the
    # unanimity is about the stance (Dec 2024: stance unanimous, rate 4-2).
    if "policy repo rate" not in text.lower():
        for pat in _VOTE_PATTERNS[2:]:
            if pat.search(text):
                return _parse_quorum_count(text), 0

    return None, None


def _parse_quorum_count(text: str) -> int:
    """
    Extract the actual member count from phrases like "all six members" /
    "all five members of the MPC". Falls back to MPC_MEMBERS (6) when not
    found — preserves prior behavior on documents that don't state the count.
    """
    m = _QUORUM_PATTERN.search(text)
    if not m:
        return MPC_MEMBERS
    raw = m.group("count").lower()
    if raw.isdigit():
        n = int(raw)
    else:
        n = _QUORUM_NUMBER_WORDS.get(raw, MPC_MEMBERS)
    # Sanity bound — RBI's MPC has historically been 5-7
    return n if 3 <= n <= 9 else MPC_MEMBERS


# ─── Stance phrase ───────────────────────────────────────────────────────────

# Order matters — most specific first, since "neutral" appears in some
# accommodative-stance statements as a transitional phrase.
_STANCE_PHRASES = [
    ("withdrawal_of_accommodation", "withdrawal of accommodation"),
    ("calibrated_tightening",        "calibrated tightening"),
    ("calibrated_withdrawal",        "calibrated withdrawal of accommodation"),
    ("accommodative",                "remain accommodative"),
    ("accommodative",                "stance is accommodative"),
    ("accommodative",                "accommodative stance"),
    ("neutral",                      "remain neutral"),
    ("neutral",                      "neutral stance"),
    ("neutral",                      "stance to neutral"),
]


_STANCE_TARGETS = [
    ("calibrated_withdrawal",        "calibrated withdrawal of accommodation"),
    ("calibrated_tightening",        "calibrated tightening"),
    ("withdrawal_of_accommodation",  "withdrawal of accommodation"),
    ("accommodative",                "accommodative"),
    ("neutral",                      "neutral"),
]
# "change the stance from accommodative to neutral" — the destination is the
# stance; the origin must not be picked up as the current stance.
_STANCE_CHANGE_RX = re.compile(
    r"stance\s+(?:of\s+monetary\s+policy\s+)?from\s+[a-z ]{3,45}?\s+to\s+(?P<to>"
    + "|".join(re.escape(p) for _, p in _STANCE_TARGETS) + r")"
)
# April / May 2022: RBI's own wording kept "accommodative" as the stance while
# signalling the pivot. Recorded as accommodative, with the full phrase kept.
_STANCE_TRANSITION_RX = re.compile(
    r"remain(?:ing)? accommodative while focus+ing on withdrawal of accommodation"
)
_QUOTE_CHARS = str.maketrans("", "", "‘’“”'\"")


# A sentence in which the committee states its stance decision.
_STANCE_DECISION_RX = re.compile(r"\b(?:decided|voted|decision of the mpc)\b")
_STANCE_WORD_RX = re.compile(r"stance|accommodat")
# An individual member's vote ("Dr. X voted to change the stance ...") is not
# the committee's decision.
_MEMBER_SENTENCE_RX = re.compile(r"^(?:dr|shri|smt|prof|mr|ms|mrs)\b")


def _stance_from_fragment(fragment: str) -> tuple[Optional[str], Optional[str]]:
    m = _STANCE_CHANGE_RX.search(fragment)
    if m:
        for label, phrase in _STANCE_TARGETS:
            if m.group("to") == phrase:
                return label, m.group(0)
    m = _STANCE_TRANSITION_RX.search(fragment)
    if m:
        return "accommodative", m.group(0)
    hits = [
        (fragment.find(phrase), label, phrase)
        for label, phrase in _STANCE_TARGETS if phrase in fragment
    ]
    if not hits:
        return None, None
    # Earliest phrase wins; the longer phrase wins when two start together
    # ("calibrated withdrawal of accommodation" over "withdrawal of ...").
    idx = min(h[0] for h in hits)
    # "calibrated withdrawal of accommodation" starts 11 chars before the
    # "withdrawal of accommodation" it contains — _STANCE_TARGETS is ordered
    # most-specific first, so the first hit at the minimum index is right.
    for start, label, phrase in hits:
        if start == idx:
            return label, phrase
    return None, None


def extract_stance(text: str) -> tuple[Optional[str], Optional[str]]:
    """
    Return (stance_label, raw_phrase).

    Stance labels: 'accommodative' | 'neutral' | 'withdrawal_of_accommodation' |
    'calibrated_tightening' | 'calibrated_withdrawal'.
    """
    # RBI writes the stance in quotes in some cycles ("change the stance to
    # ‘neutral’"); strip them so the phrase list matches.
    lc = " ".join(text.lower().translate(_QUOTE_CHARS).split())

    # 1. The sentence where the committee decides the stance — "The MPC also
    #    decided to continue with the neutral stance", "decided to change the
    #    stance from accommodative to neutral", "The decision of the MPC is
    #    consistent with the stance of calibrated tightening".
    for sentence in re.split(r"(?<=[.;])\s+", lc):
        if not _STANCE_DECISION_RX.search(sentence):
            continue
        if not _STANCE_WORD_RX.search(sentence):
            continue
        if _MEMBER_SENTENCE_RX.match(sentence):
            continue
        label, phrase = _stance_from_fragment(sentence)
        if label:
            return label, phrase

    # 2. No decision sentence found — fall back to the earliest stance phrase
    #    anywhere in the document.
    m = _STANCE_TRANSITION_RX.search(lc)
    if m:
        return "accommodative", m.group(0)

    matches: list[tuple[str, str, int]] = []
    for label, phrase in _STANCE_PHRASES:
        idx = lc.find(phrase.lower())
        if idx >= 0:
            matches.append((label, phrase, idx))

    if not matches:
        return None, None

    matches.sort(key=lambda m: m[2])
    label, phrase, _ = matches[0]
    return label, phrase


# ─── Projections ─────────────────────────────────────────────────────────────

# RBI states the full-year projection in several templates. All of these have
# appeared in Governor's Statements since 2020:
#   "real GDP growth for 2026-27 is projected at 6.9 per cent"
#   "real GDP growth for 2025-26 is now projected at 6.8 per cent"
#   "real GDP growth is projected at (-) 7.5 per cent in 2020-21"
#   "CPI inflation for the financial year 2025-26 is now projected at 3.7 per cent"
#   "CPI inflation for 2026-27 is projected to be at 5.1 per cent"
#   "CPI inflation is projected at 5.4 per cent for the current year (2023-24)"
#   "inflation is now projected at 6.7 per cent in 2022-23"
#   "CPI inflation for the current financial year is projected at 4.8 per cent"
#   "real GDP growth for the next year is projected at 6.7 per cent"
#   "the real GDP growth projection for 2022-23 is retained at 7.2 per cent"
#   "CPI inflation projections for 2023-24, assuming a normal monsoon, is
#    revised to 5.4 per cent"
# Quarterly projections ("for Q1:2026-27") are deliberately not matched.
_FY = r"(?P<fy>\d{4}[-–]\d{2,4})"
_NUM = r"(?P<neg>\(-\)\s*)?(?P<rate>-?\d+(?:\.\d+)?)\s*per\s*cent"
_VERB = (
    r"(?:is|are)\s+(?:now\s+)?"
    r"(?:(?:projected|retained|estimated|placed)\s+"
    r"(?:to\s+(?:be|moderate\s+to|average)\s+)?(?:at\s+)?"
    r"|revised\s+(?:(?:up|down)(?:wards?)?\s+)?to\s+)"
)
_GDP_SUBJECT = r"real\s+GDP\s+growth(?:\s+projections?)?"
# Bare "inflation" is the headline in RBI prose; exclude the sub-aggregates.
_CPI_SUBJECT = (
    r"(?<!core\s)(?<!global\s)(?<!food\s)(?<!fuel\s)"
    r"(?:CPI\s+(?:headline\s+)?|headline\s+(?:CPI\s+)?)?inflation"
    r"(?:\s+projections?)?"
)


def _projection_patterns(subject: str) -> list[re.Pattern]:
    return [
        # FY before the verb
        re.compile(
            rf"{subject}\s+for\s+(?:the\s+)?(?:financial\s+year\s+)?{_FY}"
            rf"(?:,[^,.]{{0,40}},)?\s+{_VERB}{_NUM}",
            re.IGNORECASE,
        ),
        # FY after the number
        re.compile(
            rf"{subject}\s+{_VERB}{_NUM}\s+(?:for|in|during)\s+(?:the\s+)?"
            rf"(?:current\s+year\s+\(\s*|financial\s+year\s+)?{_FY}",
            re.IGNORECASE,
        ),
        # Relative FY — resolved against the publication date
        re.compile(
            rf"{subject}\s+for\s+the\s+(?P<rel>current|next)\s+"
            rf"(?:financial\s+)?year\s+{_VERB}{_NUM}",
            re.IGNORECASE,
        ),
    ]


_GDP_PATTERNS = _projection_patterns(_GDP_SUBJECT)
_CPI_PATTERNS = _projection_patterns(_CPI_SUBJECT)


def _fiscal_year(publication_date: Optional[str], offset: int = 0) -> Optional[str]:
    """'2025-02-07' → '2024-25' (India's fiscal year runs April to March)."""
    if not publication_date or len(publication_date) < 7:
        return None
    try:
        year, month = int(publication_date[:4]), int(publication_date[5:7])
    except ValueError:
        return None
    start = (year if month >= 4 else year - 1) + offset
    return f"{start}-{(start + 1) % 100:02d}"


def _best_projection(
    text: str, patterns: list[re.Pattern], publication_date: Optional[str]
) -> Optional[tuple[str, float]]:
    """
    Return (fy, value) for the furthest-out full-year projection. February
    statements carry two (the year that is ending and the year ahead); the
    year ahead is the one analysts track, and it is the year the GDP
    projection in the same statement refers to.
    """
    candidates: list[tuple[int, int, str, float]] = []
    for pat in patterns:
        for m in pat.finditer(text):
            try:
                value = float(m.group("rate"))
            except ValueError:
                continue
            if m.group("neg"):
                value = -abs(value)
            if not (PROJECTION_BOUNDS[0] <= value <= PROJECTION_BOUNDS[1]):
                continue
            if "rel" in pat.groupindex:
                fy = _fiscal_year(
                    publication_date, 1 if m.group("rel").lower() == "next" else 0
                )
                if fy is None:
                    continue
            else:
                fy = m.group("fy").replace("–", "-")
            candidates.append((int(fy[:4]), -m.start(), fy, value))
    if not candidates:
        return None
    _, _, fy, value = max(candidates)
    return fy, value


def extract_projections(text: str, publication_date: Optional[str] = None) -> dict:
    """
    Return dict with optional keys:
      gdp_projection_curr_fy, gdp_projection_curr_value,
      cpi_projection_curr_fy, cpi_projection_curr_value

    `publication_date` (YYYY-MM-DD) is needed only to resolve "the current
    financial year" / "the next year" phrasings.
    """
    flat = " ".join(text.split())
    out: dict = {}

    gdp = _best_projection(flat, _GDP_PATTERNS, publication_date)
    if gdp:
        out["gdp_projection_curr_fy"], out["gdp_projection_curr_value"] = gdp

    cpi = _best_projection(flat, _CPI_PATTERNS, publication_date)
    if cpi:
        out["cpi_projection_curr_fy"], out["cpi_projection_curr_value"] = cpi

    return out


# ─── Combined extractor ──────────────────────────────────────────────────────

def extract_mpc_decision(text: str, publication_date: Optional[str] = None) -> dict:
    """
    Run all extractors and return a single decision record. Missing fields
    are simply absent from the dict (use .get() at the call site).
    """
    repo_rate, repo_change = extract_repo_rate(text)
    vote_for, vote_against = extract_vote_split(text)
    stance_label, stance_phrase = extract_stance(text)
    projections = extract_projections(text, publication_date)

    record: dict = {
        "meeting_date":         publication_date,
        "repo_rate":            repo_rate,
        "repo_rate_change_bps": repo_change,
        "vote_for":             vote_for,
        "vote_against":         vote_against,
        "stance_label":         stance_label,
        "stance_phrase":        stance_phrase,
        **projections,
    }
    return record
