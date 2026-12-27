"""
Per-member analysis of MPC Minutes.

The Minutes document follows a templated structure:
1. Generic intro paragraphs (committee-level discussion summary).
2. A **voting table**: "Voting on the Resolution to keep policy repo rate
   unchanged at X per cent / Member Vote / Dr. <Name> Yes / Shri <Name> No / ..."
3. **Per-member sections**: "Statement by Dr. <Name>" followed by 1-3
   paragraphs of that member's individual remarks.
4. Concluding paragraphs.

This module:
- Splits a Minutes document into per-member sections
- Parses the voting table for explicit Yes/No votes per member
- Runs the stance engine on each member's section to get an individual
  stance score → reveals which member is the most hawkish vs dovish

Output is a `MemberViews` dataclass per meeting, ready for the UI heatmap.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from engine.stance_engine import analyze_communication

# Member name patterns. RBI honorifics: Dr. / Shri / Smt. The period is
# optional because RBI is not consistent about it — the Oct 2024 to Apr 2025
# Minutes head one section "Statement by Prof Ram Singh". With a mandatory
# period that header was missed, his statement was folded into the previous
# member's section, and his Dec 2024 dissent disappeared.
_HONORIFICS = r"(?:Dr|Shri|Smt|Prof|Mr|Ms|Mrs)\.?"

# A name token is either a full word (Jayanth, Varma) or a single-letter
# initial with optional period (R., D). Without the initial branch, names
# like "Jayanth R. Varma" silently fail to match — which is exactly what
# happened to Prof. Varma's votes across the entire Dec 2022 – Oct 2023
# dissent series. Tests in tests/test_minutes_extractor.py pin this.
_NAME_TOKEN = r"(?:[A-Z][a-zA-Z]+|[A-Z]\.?)"

# Tokens are separated by horizontal whitespace only — never by newlines —
# so the regex cannot greedy-extend across a line break into the body of a
# Statement section.
_NAME_BODY = rf"(?P<name>{_NAME_TOKEN}(?:[ \t]+{_NAME_TOKEN}){{1,3}})"
# Whitespace after the honorific is optional: the Jun 2017 vote table prints
# "Dr.Pami Dua" / "Dr.Ravindra H. Dholakia" (the latter a dissent).
_NAME_PATTERN = rf"(?P<honorific>{_HONORIFICS})[ \t]*{_NAME_BODY}"

# "Statement by Dr. Foo Bar" — the section delimiter
# The honorific itself is optional in a header ("Statement by M. Rajeshwar
# Rao", Feb 2025); such a header is accepted only when the name is on the
# vote-table roster, so prose like "Statement by RBI on ..." is not a section.
_SECTION_HEADER_RX = re.compile(
    rf"Statement\s+by\s+(?:(?P<honorific>{_HONORIFICS})[ \t]*)?{_NAME_BODY}",
)

_MONTH_NUM = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11,
    "december": 12,
}
_MONTH_RX = re.compile("|".join(_MONTH_NUM), re.IGNORECASE)


def meeting_date_from_title(title: str) -> Optional[str]:
    """
    'Minutes of the Monetary Policy Committee Meeting, September 28 to 30, 2022'
    → '2022-09-30' (the meeting's final day, which is the decision date).

    Handles 'October 3-4, 2016', 'March 24, 26 and 27, 2020' and meetings that
    straddle a month end ('July 30 to August 1, 2018'). Returns None when the
    title carries no date.
    """
    if not title:
        return None
    year_match = None
    for year_match in re.finditer(r"\b(20\d{2})\b", title):
        pass
    if year_match is None:
        return None
    head = title[: year_match.start()]
    month_match = None
    for month_match in _MONTH_RX.finditer(head):
        pass
    if month_match is None:
        return None
    days = re.findall(r"\b(\d{1,2})\b", head[month_match.end():])
    if not days:
        return None
    day = int(days[-1])
    if not 1 <= day <= 31:
        return None
    month = _MONTH_NUM[month_match.group(0).lower()]
    return f"{int(year_match.group(1)):04d}-{month:02d}-{day:02d}"


_MAGNITUDE_VOTE_RX = re.compile(
    r"voted\s+(?:to|for)\b[^.;]*?(?P<bps>\d+)\s*(?:basis\s+points|bps)",
    re.IGNORECASE,
)


def _magnitude_dissenters(
    resolution_text: str, roster: dict[str, tuple[str, str]]
) -> list[str]:
    """
    Members who voted for a different-sized rate move than the one adopted.

    Reads prose such as "Dr. A, Dr. B, Dr. C, Dr. D and Shri E voted to
    decrease the policy repo rate by 50 bps. Shri F voted for a 25 bps cut in
    repo rate." Each "voted ... N bps" clause is attributed to the roster
    names that appear between it and the previous such clause; the size most
    members voted for is the decision, and the rest are dissenters. Recorded
    as a "No" vote, matching how the split is reported (5-1).
    """
    flat = " ".join(resolution_text.split())
    by_size: dict[int, list[str]] = {}
    prev_end = 0
    for m in _MAGNITUDE_VOTE_RX.finditer(flat):
        region = flat[max(prev_end, m.start() - 400): m.start()]
        prev_end = m.end()
        named = [n for n in roster if n in region]
        if named:
            by_size.setdefault(int(m.group("bps")), []).extend(named)
    if len(by_size) < 2:
        return []
    majority_size = max(by_size, key=lambda k: len(by_size[k]))
    assigned = {n for names in by_size.values() for n in names}
    # Only trust the reading when it accounts for the whole committee.
    if assigned != set(roster):
        return []
    return [
        n for size, names in by_size.items() if size != majority_size for n in names
    ]


def _canonical_honorific(raw: Optional[str]) -> str:
    """'Prof' → 'Prof.', 'Dr.' → 'Dr.', 'Shri' → 'Shri'."""
    if not raw:
        return ""
    base = raw.rstrip(".")
    return base if base in ("Shri", "Smt") else f"{base}."


def _match_roster(name: str, roster: dict[str, tuple[str, str]]) -> Optional[str]:
    """
    Map a section-header name onto the vote-table roster. A header can run on
    into the first words of the statement ('Ram Singh Domestic Growth'), so a
    roster name that is a token-prefix of the header name is a match.
    """
    tokens = name.split()
    for roster_name in sorted(roster, key=len, reverse=True):
        r_tokens = roster_name.split()
        if tokens[: len(r_tokens)] == r_tokens:
            return roster_name
    return None

# Voting table parser: looks for "Voting on the Resolution" anywhere in the
# text. The table content varies (e.g. "Member Vote" vs "Magnitude of policy
# repo rate reduction (basis points)"), so we don't anchor on the column
# header — we just scan a window forward looking for member-vote pairs.
_VOTE_TABLE_START_RX = re.compile(
    r"Voting\s+on\s+the\s+Resolution",
    re.IGNORECASE,
)
_VOTE_PAIR_RX = re.compile(
    rf"{_NAME_PATTERN}\s+(?P<vote>Yes|No|Abstain)",
)


@dataclass
class MemberView:
    name: str
    honorific: str            # 'Dr.' / 'Shri' / 'Smt.'
    vote: Optional[str]        # 'Yes' / 'No' / 'Abstain' / None if not parsed
    statement: str             # full text of their Statement section
    stance_label: Optional[str]
    stance_score: Optional[float]
    inflation_label: Optional[str]
    growth_label: Optional[str]


@dataclass
class MinutesAnalysis:
    meeting_date: str
    members: list[MemberView] = field(default_factory=list)
    raw_vote_table: str = ""

    @property
    def dissenting_members(self) -> list[str]:
        return [m.name for m in self.members if m.vote and m.vote.lower() != "yes"]

    @property
    def vote_summary(self) -> dict:
        yes = sum(1 for m in self.members if m.vote == "Yes")
        no = sum(1 for m in self.members if m.vote == "No")
        return {"yes": yes, "no": no, "total": len(self.members)}


def analyze_minutes(full_text: str, meeting_date: str) -> MinutesAnalysis:
    """
    Parse a Minutes document into per-member views with stance scores.

    Returns a MinutesAnalysis even on partial parse — caller checks
    .members for completeness.
    """
    out = MinutesAnalysis(meeting_date=meeting_date)

    # ── Vote table ─────────────────────────────────────────────────────
    # roster: bare name → (honorific, vote), in table order
    roster: dict[str, tuple[str, str]] = {}
    table_match = _VOTE_TABLE_START_RX.search(full_text)
    if table_match:
        # Take a window of ~600 chars after the table header
        window = full_text[table_match.end(): table_match.end() + 600]
        out.raw_vote_table = window
        for vm in _VOTE_PAIR_RX.finditer(window):
            roster.setdefault(
                vm.group("name").strip(),
                (_canonical_honorific(vm.group("honorific")), vm.group("vote")),
            )

        # Some tables record only "Yes" for everyone plus a "Magnitude"
        # column that does not survive text extraction (Aug 2019, Oct 2019,
        # Mar 2020, May 2020, Jun 2025). The split is then stated in the
        # Resolution prose just above the table.
        if "magnitude" in window[:200].lower():
            for name in _magnitude_dissenters(full_text[: table_match.start()], roster):
                roster[name] = (roster[name][0], "No")

    # ── Per-member sections ────────────────────────────────────────────
    # Find every "Statement by <Name>" header and slice the document.
    sections: list[tuple[re.Match, str, str]] = []  # (match, name, honorific)
    for hdr in _SECTION_HEADER_RX.finditer(full_text):
        raw_name = hdr.group("name").strip()
        on_roster = _match_roster(raw_name, roster)
        if on_roster:
            sections.append((hdr, on_roster, roster[on_roster][0]))
        elif hdr.group("honorific"):
            sections.append(
                (hdr, raw_name, _canonical_honorific(hdr.group("honorific")))
            )
        # no honorific and not on the roster → not a section header

    for i, (hdr, name, honorific) in enumerate(sections):
        section_start = hdr.end()
        section_end = (
            sections[i + 1][0].start() if i + 1 < len(sections) else len(full_text)
        )
        statement = full_text[section_start:section_end].strip()

        # Run the stance engine on this individual's text
        signal = analyze_communication(statement)

        out.members.append(MemberView(
            name=name,
            honorific=honorific,
            vote=roster[name][1] if name in roster else None,
            statement=statement,
            stance_label=signal.stance.label,
            stance_score=signal.stance.score,
            inflation_label=signal.inflation_assessment.label,
            growth_label=signal.growth_assessment.label,
        ))

    return out


def member_view_summary(analysis: MinutesAnalysis) -> dict:
    """
    Aggregate stats for the Minutes UI header — vote summary, hawk/dove
    distribution, dissent count.
    """
    vs = analysis.vote_summary
    hawks = sum(
        1 for m in analysis.members
        if m.stance_label in ("hawkish", "leaning_hawkish")
    )
    doves = sum(
        1 for m in analysis.members
        if m.stance_label in ("dovish", "leaning_dovish")
    )
    return {
        "members_parsed":     len(analysis.members),
        "vote_for":           vs["yes"],
        "vote_against":       vs["no"],
        "dissenting_members": analysis.dissenting_members,
        "hawks":              hawks,
        "doves":              doves,
    }
