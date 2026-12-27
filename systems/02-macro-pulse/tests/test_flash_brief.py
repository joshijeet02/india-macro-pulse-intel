from unittest.mock import patch, MagicMock
import pytest
from ai.flash_brief import generate_cpi_brief, generate_iip_brief


def _mock_client(text: str):
    """Return a mock Anthropic client whose messages.create returns text."""
    mock_msg = MagicMock()
    mock_msg.content = [MagicMock(text=text)]
    mock_client = MagicMock()
    mock_client.messages.create.return_value = mock_msg
    return mock_client


def test_generate_cpi_brief_calls_api():
    """generate_cpi_brief returns the text from the API response."""
    expected = "March CPI came in at 3.34%, a significant beat below consensus of 3.70%."
    with patch("ai.flash_brief._client", return_value=_mock_client(expected)):
        result = generate_cpi_brief(
            reference_month="2025-03",
            headline_yoy=3.34,
            food_yoy=2.69,
            fuel_yoy=-1.67,
            consensus=3.70,
        )
    assert result == expected


def test_generate_iip_brief_calls_api():
    """generate_iip_brief returns the text from the API response."""
    expected = "January IIP at 5.0% surprised above the 4.5% consensus."
    with patch("ai.flash_brief._client", return_value=_mock_client(expected)):
        result = generate_iip_brief(
            reference_month="January 2025",
            headline_yoy=5.0,
            capital_goods=8.2,
            consumer_durables=12.1,
            consumer_nondurables=2.3,
            infra_construction=7.8,
            primary_goods=4.1,
            intermediate_goods=3.9,
            consensus=4.5,
        )
    assert result == expected


def test_cpi_brief_missing_api_key_raises():
    """generate_cpi_brief raises EnvironmentError when ANTHROPIC_API_KEY is not set."""
    import os
    original = os.environ.pop("ANTHROPIC_API_KEY", None)
    try:
        with pytest.raises(EnvironmentError, match="ANTHROPIC_API_KEY"):
            generate_cpi_brief(
                reference_month="2025-03",
                headline_yoy=3.34,
                food_yoy=2.69,
                fuel_yoy=-1.67,
                consensus=3.70,
            )
    finally:
        if original:
            os.environ["ANTHROPIC_API_KEY"] = original


def test_generate_cpi_brief_handles_2026_release_with_no_fuel():
    """
    Regression guard: under CPI 2024=100 there is no Fuel & Light division, so
    fuel_contrib is None for every release from Jan 2026. Formatting it with
    :+.2f raised TypeError and broke brief generation for all current data.
    """
    expected = "May CPI at 4.38%, food-led."
    with patch("ai.flash_brief._client", return_value=_mock_client(expected)) as mock:
        result = generate_cpi_brief(
            reference_month="2026-05",
            headline_yoy=4.38,
            food_yoy=5.32,
            fuel_yoy=None,
            consensus=4.20,
        )
    assert result == expected
    prompt = mock.return_value.messages.create.call_args.kwargs["messages"][0]["content"]
    assert "not separately measured" in prompt
    assert "base 2024=100" in prompt
    assert "Core (ex-food)" in prompt


# ─── What the model is told (Dec 2026 audit) ─────────────────────────────────

def _prompt_for(fn, **kwargs) -> str:
    client = _mock_client("ok")
    with patch("ai.flash_brief._client", return_value=client):
        fn(**kwargs)
    return client.messages.create.call_args.kwargs["messages"][0]["content"]


_POLICY = {
    "meeting_date": "2026-12-04", "repo_rate": 6.0, "repo_rate_change_bps": 50,
    "stance_label": "calibrated_tightening",
    "cpi_projection_curr_value": 5.3, "cpi_projection_curr_fy": "2026-27",
}


def test_cpi_brief_does_not_invent_a_consensus():
    """No consensus has been recorded since April 2026. The view used to pass
    the headline as the consensus, so the prompt read 'IN LINE WITH
    CONSENSUS' for every release."""
    prompt = _prompt_for(
        generate_cpi_brief, reference_month="2026-11", headline_yoy=6.17,
        food_yoy=9.04, fuel_yoy=None, consensus=None, policy=_POLICY,
    )
    assert "CONSENSUS: not available" in prompt
    assert "IN LINE WITH CONSENSUS" not in prompt
    assert "6.17% YoY\n" in prompt


def test_cpi_brief_states_the_policy_setting_instead_of_assuming_cuts():
    prompt = _prompt_for(
        generate_cpi_brief, reference_month="2026-11", headline_yoy=6.17,
        food_yoy=9.04, fuel_yoy=None, consensus=None, policy=_POLICY,
    )
    assert "Repo rate 6.00% (+50bp" in prompt
    assert "calibrated tightening" in prompt
    assert "rate cut probability" not in prompt


def test_cpi_brief_uses_the_stored_decomposition_when_given():
    stored = {"food_contrib": 3.18, "fuel_contrib": None, "core_contrib": 2.99, "core_yoy": 4.73}
    prompt = _prompt_for(
        generate_cpi_brief, reference_month="2026-11", headline_yoy=6.17,
        food_yoy=9.04, fuel_yoy=None, consensus=None, decomposition=stored,
    )
    assert "Food: +3.18pp" in prompt and "core YoY 4.73%" in prompt
    assert "Core (ex-food)" in prompt


def test_cpi_brief_without_a_food_figure_quotes_no_contributions():
    prompt = _prompt_for(
        generate_cpi_brief, reference_month="2026-02", headline_yoy=3.21,
        food_yoy=None, fuel_yoy=None, consensus=3.0,
    )
    assert "DECOMPOSITION: not available" in prompt
    assert "CONSENSUS: 3.0%" in prompt


def test_iip_brief_reports_missing_components_as_missing_not_zero():
    prompt = _prompt_for(
        generate_iip_brief, reference_month="2026-11", headline_yoy=7.2,
        capital_goods=None, consumer_durables=10.3, consumer_nondurables=7.3,
        infra_construction=12.1, primary_goods=2.0, intermediate_goods=7.3,
        consensus=None,
    )
    assert "Capital Goods: not published" in prompt
    assert "+0.0%" not in prompt
    assert "not assessed" in prompt


def test_iip_brief_includes_sectors_and_negative_growth():
    prompt = _prompt_for(
        generate_iip_brief, reference_month="2026-10", headline_yoy=13.2,
        capital_goods=22.5, consumer_durables=21.4, consumer_nondurables=11.4,
        infra_construction=10.2, primary_goods=8.0, intermediate_goods=15.4,
        consensus=None, policy=_POLICY,
        sectors={"manufacturing_yoy": 14.3, "mining_yoy": -0.6, "electricity_yoy": 21.0},
    )
    assert "Manufacturing: +14.3%" in prompt and "Mining: -0.6%" in prompt
