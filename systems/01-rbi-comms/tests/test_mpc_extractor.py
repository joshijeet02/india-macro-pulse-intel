"""Unit tests for the MPC field extractor (regex-based)."""
import pytest

from engine.mpc_extractor import (
    extract_mpc_decision, extract_projections, extract_repo_rate,
    extract_stance, extract_vote_split,
)


def test_extract_repo_rate_unchanged():
    text = (
        "the MPC voted unanimously to keep the policy repo rate under the "
        "liquidity adjustment facility (LAF) unchanged at 5.25 per cent"
    )
    rate, bps = extract_repo_rate(text)
    assert rate == pytest.approx(5.25)
    assert bps == 0


def test_extract_repo_rate_cut():
    text = (
        "the policy repo rate was reduced by 25 basis points to 6.00 per cent"
    )
    rate, bps = extract_repo_rate(text)
    assert rate == pytest.approx(6.00)
    assert bps == -25


def test_extract_repo_rate_hike():
    text = (
        "the policy repo rate was increased by 50 basis points to 5.40 per cent"
    )
    rate, bps = extract_repo_rate(text)
    assert rate == pytest.approx(5.40)
    assert bps == 50


def test_extract_repo_rate_rejects_out_of_bounds():
    """Catches a misparse where some other 'X per cent' string slips in."""
    text = "policy repo rate at 99.9 per cent"  # out of [0, 12]
    rate, bps = extract_repo_rate(text)
    assert rate is None


def test_extract_vote_split_explicit():
    text = "5 members voted in favour of the proposal while 1 member voted against"
    f, a = extract_vote_split(text)
    assert f == 5 and a == 1


def test_extract_vote_split_unanimous():
    text = "the MPC voted unanimously to keep the rate unchanged"
    f, a = extract_vote_split(text)
    assert f == 6 and a == 0


def test_extract_vote_split_must_sum_to_six():
    """Reject parses that don't add up — common misparse."""
    text = "3 members in favour and 4 against"  # 7 total — invalid
    f, a = extract_vote_split(text)
    assert f is None and a is None


def test_unanimous_with_explicit_six_members():
    text = "All six members of the MPC voted unanimously to keep the rate unchanged."
    f, a = extract_vote_split(text)
    assert f == 6 and a == 0


def test_unanimous_with_five_member_quorum():
    """Vacancy case — five-member meeting should NOT be recorded as 6-0."""
    text = (
        "All five members of the MPC voted unanimously to keep the policy "
        "repo rate unchanged at 6.50 per cent."
    )
    f, a = extract_vote_split(text)
    assert f == 5 and a == 0


def test_unanimous_no_count_falls_back_to_six():
    """Plain 'unanimously' without a count should fall back to the statutory 6."""
    text = "The MPC voted unanimously to keep rates on hold."
    f, a = extract_vote_split(text)
    assert f == 6 and a == 0


def test_unanimous_with_word_count():
    """Some statements use number words — 'all four members'."""
    text = "All four members voted unanimously in favour."
    f, a = extract_vote_split(text)
    # 4 is below the sanity floor (3) but within bounds — accept
    assert f == 4 and a == 0


def test_extract_stance_neutral():
    text = "The MPC also decided to continue with the neutral stance"
    label, phrase = extract_stance(text)
    assert label == "neutral"


def test_extract_stance_withdrawal():
    text = "The stance remains focused on withdrawal of accommodation"
    label, phrase = extract_stance(text)
    assert label == "withdrawal_of_accommodation"


def test_extract_stance_accommodative():
    text = "The MPC decided to remain accommodative as long as necessary"
    label, _ = extract_stance(text)
    assert label == "accommodative"


def test_extract_projections_gdp_and_cpi():
    text = (
        "Considering all these factors, real GDP growth for 2026-27 is "
        "projected at 7.5 per cent. CPI inflation for 2026-27 is projected "
        "at 4.0 per cent."
    )
    p = extract_projections(text)
    assert p["gdp_projection_curr_value"] == pytest.approx(7.5)
    assert p["gdp_projection_curr_fy"] == "2026-27"
    assert p["cpi_projection_curr_value"] == pytest.approx(4.0)
    assert p["cpi_projection_curr_fy"] == "2026-27"


def test_extract_projections_handles_missing():
    p = extract_projections("no projections in this text")
    assert "gdp_projection_curr_value" not in p


def test_combined_extractor_returns_full_record():
    text = (
        "After detailed assessment, the MPC voted to keep the policy repo rate "
        "unchanged at 6.50 per cent. "
        "5 members voted in favour, 1 against. Stance to remain neutral. "
        "real GDP growth for 2025-26 is projected at 6.5 per cent. "
        "CPI inflation for 2025-26 is projected at 4.5 per cent."
    )
    record = extract_mpc_decision(text, publication_date="2025-08-08")
    assert record["repo_rate"] == 6.50
    assert record["vote_for"] == 5 and record["vote_against"] == 1
    assert record["stance_label"] == "neutral"
    assert record["gdp_projection_curr_value"] == 6.5
    assert record["cpi_projection_curr_value"] == 4.5


# ─── Real phrasings the original patterns missed (Dec 2026 audit) ────────────

@pytest.mark.parametrize("text,expected", [
    # majority stated on the rate
    ("the MPC decided by a majority of 5 members out of 6 to increase the policy "
     "repo rate by 35 basis points to 6.25 per cent.", (5, 1)),
    ("the MPC decided by a majority of five members out of six to increase the "
     "policy repo rate by 50 basis points to 5.90 per cent.", (5, 1)),
    ("it decided by a 4 to 2 majority to keep the policy repo rate unchanged at "
     "6.50 per cent.", (4, 2)),
    # "decided unanimously" (not "voted unanimously")
    ("The MPC decided unanimously to increase the policy repo rate by 50 basis "
     "points to 5.40 per cent.", (6, 0)),
    # rate vote and stance vote in one sentence: the rate vote wins
    ("the MPC voted unanimously to maintain status quo with regard to the policy "
     "repo rate and by a majority of 5 to 1 to retain the accommodative policy "
     "stance.", (6, 0)),
])
def test_vote_split_real_phrasings(text, expected):
    assert extract_vote_split(text) == expected


def test_stance_vote_is_not_reported_as_rate_vote():
    """Dec 2024: 4-2 on the rate, unanimous on the stance. A stance-only
    unanimity sentence must not produce a 6-0 rate vote."""
    text = (
        "The MPC voted to keep the policy repo rate unchanged at 6.50 per cent. "
        "The MPC also decided unanimously to continue with the neutral stance."
    )
    assert extract_vote_split(text) == (None, None)
    text = (
        "it decided by a 4 to 2 majority to keep the policy repo rate unchanged "
        "at 6.50 per cent. The MPC also decided by a majority of 5 out of 6 "
        "members to remain focused on withdrawal of accommodation."
    )
    assert extract_vote_split(text) == (4, 2)


@pytest.mark.parametrize("text,date,fy,value", [
    ("real GDP growth for 2025-26 is now projected at 6.8 per cent, with Q2 at 7.0",
     "2025-10-01", "2025-26", 6.8),
    ("real GDP growth is projected at (-) 7.5 per cent in 2020-21: (+) 0.1 per cent in Q3",
     "2020-12-04", "2020-21", -7.5),
    ("the real GDP growth projection for 2022-23 is retained at 7.2 per cent, with Q1",
     "2022-08-05", "2022-23", 7.2),
    ("real GDP growth for the next year is projected at 6.7 per cent with Q1 at 6.7",
     "2025-02-07", "2025-26", 6.7),
])
def test_gdp_projection_templates(text, date, fy, value):
    p = extract_projections(text, date)
    assert p["gdp_projection_curr_fy"] == fy
    assert p["gdp_projection_curr_value"] == pytest.approx(value)


@pytest.mark.parametrize("text,date,fy,value", [
    ("CPI inflation for the financial year 2025-26 is now projected at 3.7 per cent",
     "2025-06-06", "2025-26", 3.7),
    ("CPI inflation for 2026-27 is projected to be at 5.1 per cent with Q1 at 4.2",
     "2026-06-05", "2026-27", 5.1),
    ("inflation is now projected at 6.7 per cent in 2022-23, with Q1 at 7.5 per cent",
     "2022-06-08", "2022-23", 6.7),
    ("CPI inflation is projected at 5.4 per cent for the current year (2023-24) with Q4",
     "2024-02-08", "2023-24", 5.4),
    ("our latest CPI inflation projections for 2023-24, assuming a normal monsoon, "
     "is revised to 5.4 per cent", "2023-08-10", "2023-24", 5.4),
])
def test_cpi_projection_templates(text, date, fy, value):
    p = extract_projections(text, date)
    assert p["cpi_projection_curr_fy"] == fy
    assert p["cpi_projection_curr_value"] == pytest.approx(value)


def test_projection_ignores_quarterly_and_core():
    text = (
        "CPI inflation for Q1:2026-27 is projected at 4.5 per cent. "
        "Core inflation is projected at 4.4 per cent for 2026-27. "
        "Real GDP growth for Q1:2027-28 is projected at 7.2 per cent."
    )
    assert extract_projections(text, "2026-12-04") == {}


def test_february_statement_reports_the_year_ahead():
    text = (
        "CPI inflation for the current financial year is projected at 4.8 per cent "
        "with Q4 at 4.4 per cent. Assuming a normal monsoon, CPI inflation for the "
        "financial year 2025-26 is projected at 4.2 per cent."
    )
    p = extract_projections(text, "2025-02-07")
    assert (p["cpi_projection_curr_fy"], p["cpi_projection_curr_value"]) == ("2025-26", 4.2)


@pytest.mark.parametrize("text,label", [
    ("Hence, the MPC also decided to change the stance from accommodative to neutral.",
     "neutral"),
    ("Moreover, it also decided to change the stance from neutral to accommodative.",
     "accommodative"),
    ("Further, the MPC decided unanimously to change the stance to ‘neutral’ and to "
     "remain unambiguously focused on a durable alignment of inflation.", "neutral"),
    ("The MPC also decided to retain the stance of calibrated tightening.",
     "calibrated_tightening"),
    ("The MPC also decided to maintain the neutral monetary policy stance. "
     "Dr. Ravindra H. Dholakia voted to change the stance from neutral to "
     "accommodative.", "neutral"),
])
def test_stance_from_decision_sentence(text, label):
    assert extract_stance(text)[0] == label


@pytest.mark.parametrize("text,rate,bps", [
    ("decided to: reduce the policy repo rate under the liquidity adjustment "
     "facility (LAF) by 25 basis points from 6.5 per cent to 6.25 per cent", 6.25, -25),
    ("decided to: reduce the policy repo rate under the liquidity adjustment "
     "facility (LAF) by 40 bps to 4.0 per cent", 4.0, -40),
])
def test_repo_rate_older_resolution_phrasings(text, rate, bps):
    assert extract_repo_rate(text) == (rate, bps)
