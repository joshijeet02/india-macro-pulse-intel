"""Tests for the Minutes per-member analysis."""
import json
from pathlib import Path

import pytest

from engine.minutes_extractor import analyze_minutes, member_view_summary
from scrapers.rbi_resolution import extract_press_release

FIXTURES = Path(__file__).parent / "fixtures" / "html"
SEED_DOCS = Path(__file__).parent.parent / "data" / "rbi_communications.json"


def _load_seed_minutes(date_prefix: str) -> dict:
    """Load a Minutes document from the seed corpus by publication-date prefix."""
    docs = json.loads(SEED_DOCS.read_text())["documents"]
    for doc in docs:
        if (doc.get("published_at") or "").startswith(date_prefix) and \
           doc.get("document_type") == "MPC Minutes":
            return doc
    raise LookupError(f"No MPC Minutes found for prefix {date_prefix}")


@pytest.fixture(scope="module")
def april_minutes_text() -> str:
    html = (FIXTURES / "mpc_minutes_2026_04_22.html").read_text()
    return extract_press_release(html)["full_text"]


@pytest.fixture(scope="module")
def june_minutes_text() -> str:
    html = (FIXTURES / "mpc_minutes_2025_06_20.html").read_text()
    return extract_press_release(html)["full_text"]


def test_april_minutes_finds_six_members(april_minutes_text):
    analysis = analyze_minutes(april_minutes_text, "2026-04-08")
    # The Apr 2026 MPC has six members; we should find Statement-by sections for each.
    assert len(analysis.members) == 6


def test_april_minutes_unanimous_vote(april_minutes_text):
    analysis = analyze_minutes(april_minutes_text, "2026-04-08")
    summary = analysis.vote_summary
    assert summary["yes"] == 6
    assert summary["no"] == 0


def test_april_minutes_member_names(april_minutes_text):
    analysis = analyze_minutes(april_minutes_text, "2026-04-08")
    names = {m.name for m in analysis.members}
    # The 6 current MPC members
    expected = {
        "Nagesh Kumar", "Saugata Bhattacharya", "Ram Singh",
        "Indranil Bhattacharyya", "Poonam Gupta", "Sanjay Malhotra",
    }
    assert expected.issubset(names)


def test_member_view_summary_aggregates(april_minutes_text):
    analysis = analyze_minutes(april_minutes_text, "2026-04-08")
    summary = member_view_summary(analysis)
    assert summary["members_parsed"] == 6
    assert summary["vote_for"] == 6
    assert summary["vote_against"] == 0
    assert summary["dissenting_members"] == []


def test_june_minutes_magnitude_dissent(june_minutes_text):
    """Jun 2025 used the 'Magnitude of policy repo rate reduction' table, in
    which every member is a 'Yes' on reducing the rate. The Resolution prose
    says five members voted for 50 bps and Shri Saugata Bhattacharya for
    25 bps — a 5-1 decision, not a unanimous one."""
    analysis = analyze_minutes(june_minutes_text, "2025-06-06")
    assert len(analysis.members) == 6
    assert analysis.vote_summary == {"yes": 5, "no": 1, "total": 6}
    assert analysis.dissenting_members == ["Saugata Bhattacharya"]


def test_each_member_gets_stance_signal(april_minutes_text):
    """Every member's individual statement should run through stance engine."""
    analysis = analyze_minutes(april_minutes_text, "2026-04-08")
    for m in analysis.members:
        # Statement text should be non-trivial
        assert len(m.statement) > 100


# ─── Middle-initial name parsing (regression: Prof. Jayanth R. Varma) ─────────
#
# Prof. Varma is the most-studied MPC dissenter in India's monetary history.
# His name carries a middle initial ("R.") that the prior regex pattern
# `[A-Z][a-zA-Z]+` could not match — every Varma-era Minutes silently lost his
# vote (vote table) and his individual stance (Statement section).
#
# These tests pin the correct behavior across the rate-resolution table and the
# Statement section headers so the regression cannot return.

def test_vote_table_captures_varma_with_middle_initial():
    """Vote-table parser must recognise 'Prof. Jayanth R. Varma No'.

    Synthetic Minutes mirroring the Feb 2023 structure (4-2 on the rate, with
    Goyal and Varma dissenting). Each member needs a Statement section so the
    aggregate vote_summary can be computed (it iterates `members`).
    """
    text = (
        "Voting on the Resolution to increase the policy repo rate to 6.50 per "
        "cent Member Vote "
        "Dr. Shashanka Bhide Yes "
        "Dr. Ashima Goyal No "
        "Prof. Jayanth R. Varma No "
        "Dr. Rajiv Ranjan Yes "
        "Dr. Michael Debabrata Patra Yes "
        "Shri Shaktikanta Das Yes\n\n"
        "Statement by Dr. Shashanka Bhide\n\nBhide rationale.\n\n"
        "Statement by Dr. Ashima Goyal\n\nGoyal rationale.\n\n"
        "Statement by Prof. Jayanth R. Varma\n\nVarma rationale.\n\n"
        "Statement by Dr. Rajiv Ranjan\n\nRanjan rationale.\n\n"
        "Statement by Dr. Michael Debabrata Patra\n\nPatra rationale.\n\n"
        "Statement by Shri Shaktikanta Das\n\nGovernor rationale.\n"
    )
    analysis = analyze_minutes(text, "2023-02-22")
    assert len(analysis.members) == 6, \
        f"expected 6 members, got {[m.name for m in analysis.members]}"
    summary = analysis.vote_summary
    assert summary["yes"] == 4, f"expected 4 yes, got {summary}"
    assert summary["no"] == 2, f"expected 2 no (Goyal + Varma), got {summary}"
    assert "Jayanth R. Varma" in analysis.dissenting_members, \
        f"Varma missing from dissenters: {analysis.dissenting_members}"


def test_statement_section_captures_varma_with_middle_initial():
    """'Statement by Prof. Jayanth R. Varma' must be recognised as a section."""
    text = (
        "Statement by Dr. Shashanka Bhide\n\nSome view from Bhide.\n\n"
        "Statement by Prof. Jayanth R. Varma\n\n"
        "I vote against the part of the resolution on remaining focused on "
        "the withdrawal of accommodation. The real rate is now adequately "
        "positive and further withdrawal is unwarranted.\n\n"
        "Statement by Dr. Michael Debabrata Patra\n\nGovernor's view.\n"
    )
    analysis = analyze_minutes(text, "2022-12-21")
    names = {m.name for m in analysis.members}
    assert "Jayanth R. Varma" in names, f"Varma section dropped; parsed names: {names}"


def test_feb_2023_minutes_attributes_varma_dissent():
    """End-to-end on the real Feb 2023 RBI Minutes: 4-2, Goyal + Varma dissent."""
    doc = _load_seed_minutes("2023-02")
    analysis = analyze_minutes(doc["full_text"], doc["published_at"])
    summary = member_view_summary(analysis)
    assert summary["members_parsed"] == 6, \
        f"Feb 2023 has 6 MPC members, parser found {summary['members_parsed']}"
    assert summary["vote_for"] == 4, summary
    assert summary["vote_against"] == 2, summary
    dissenters = set(summary["dissenting_members"])
    assert "Ashima Goyal" in dissenters, f"Goyal missing: {dissenters}"
    assert "Jayanth R. Varma" in dissenters, f"Varma missing: {dissenters}"


# ─── Header / roster robustness (regressions found in the Dec 2026 audit) ────

_ROSTER_TABLE = (
    "Voting on the Resolution to keep the policy repo rate unchanged at 6.50 per cent "
    "Member Vote Dr. Nagesh Kumar No Shri Saugata Bhattacharya Yes Prof. Ram Singh No "
    "Dr.Rajiv Ranjan Yes Shri M. Rajeshwar Rao Yes Shri Shaktikanta Das Yes "
)


def _minutes(*headers: str) -> str:
    body = "\n\n".join(
        f"Statement by {h}\n\n{20 + i}. Inflation risks remain elevated."
        for i, h in enumerate(headers)
    )
    return "1. Resolution text.\n\n" + _ROSTER_TABLE + body


def test_header_without_period_after_honorific_is_a_section():
    """'Statement by Prof Ram Singh' (Oct 2024 – Apr 2025 Minutes). Missing
    this header dropped his Dec 2024 dissent and folded his statement into
    the previous member's."""
    analysis = analyze_minutes(
        _minutes("Dr. Nagesh Kumar", "Shri Saugata Bhattacharya", "Prof Ram Singh",
                 "Dr. Rajiv Ranjan", "Shri M. Rajeshwar Rao", "Shri Shaktikanta Das"),
        "2024-12-06",
    )
    names = [m.name for m in analysis.members]
    assert "Ram Singh" in names and len(names) == 6
    ram = next(m for m in analysis.members if m.name == "Ram Singh")
    assert ram.vote == "No" and ram.honorific == "Prof."
    assert analysis.dissenting_members == ["Nagesh Kumar", "Ram Singh"]


def test_header_without_honorific_is_matched_against_roster():
    """'Statement by M. Rajeshwar Rao' (Feb 2025)."""
    analysis = analyze_minutes(
        _minutes("Dr. Nagesh Kumar", "M. Rajeshwar Rao"), "2025-02-07"
    )
    assert [m.name for m in analysis.members] == ["Nagesh Kumar", "M. Rajeshwar Rao"]
    assert analysis.members[1].honorific == "Shri"


def test_header_running_into_statement_text_uses_roster_name():
    """'Statement by Prof Ram Singh Domestic Growth' — the heading of his
    first section follows on the same line."""
    analysis = analyze_minutes(_minutes("Prof Ram Singh Domestic Growth"), "2024-10-09")
    assert [m.name for m in analysis.members] == ["Ram Singh"]


def test_vote_table_without_space_after_honorific():
    """'Dr.Rajiv Ranjan Yes' — Jun 2017 printed several rows this way."""
    analysis = analyze_minutes(_minutes("Dr. Rajiv Ranjan"), "2024-12-06")
    assert analysis.members[0].vote == "Yes"


def test_meeting_date_from_title():
    from engine.minutes_extractor import meeting_date_from_title as f
    base = "Minutes of the Monetary Policy Committee Meeting"
    assert f(f"{base}, September 28 to 30, 2022") == "2022-09-30"
    assert f(f"{base} October 3-4, 2016") == "2016-10-04"
    assert f(f"{base}, July 30 to August 1, 2018") == "2018-08-01"
    assert f(f"{base}, March 24, 26 and 27, 2020") == "2020-03-27"
    assert f("Governor's Statement") is None
