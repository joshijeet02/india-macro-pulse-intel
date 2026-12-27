import os
import anthropic
from engine.cpi_decomposer import decompose_cpi
from engine.iip_decomposer import assess_iip_composition
from engine.surprise_calc import compute_surprise

_SYSTEM = (
    "You are a senior economist at a top Indian investment bank writing a flash brief "
    "for a Chief Economist. Write concisely and analytically. Focus on: "
    "(1) What this print means for RBI rate expectations, "
    "(2) Bond yield direction (10Y G-sec), "
    "(3) Any supply vs demand signal that changes the MPC's assessment. "
    "Never pad. Three paragraphs, no headers, plain prose. "
    "Use only the figures supplied. Where the prompt says a figure is not "
    "available, do not supply one and do not describe the print as a surprise, "
    "a beat or a miss against a consensus you were not given."
)

MODEL = "claude-opus-4-7"


def _client() -> anthropic.Anthropic:
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise EnvironmentError("ANTHROPIC_API_KEY not set")
    return anthropic.Anthropic(api_key=api_key)


def _policy_block(policy: dict | None) -> str:
    """Where RBI policy stands, so the brief does not assume a direction."""
    if not policy or policy.get("repo_rate") is None:
        return "POLICY CONTEXT: not available — do not assume a rate direction."
    bps = policy.get("repo_rate_change_bps") or 0
    move = "unchanged" if bps == 0 else f"{bps:+d}bp"
    lines = [
        f"POLICY CONTEXT (RBI MPC, {policy.get('meeting_date', 'latest meeting')}):",
        f"- Repo rate {policy['repo_rate']:.2f}% ({move} at that meeting)",
        f"- Stance: {(policy.get('stance_label') or 'not stated').replace('_', ' ')}",
    ]
    if policy.get("cpi_projection_curr_value") is not None:
        lines.append(
            f"- RBI CPI projection: {policy['cpi_projection_curr_value']:.1f}% "
            f"for {policy.get('cpi_projection_curr_fy') or 'the fiscal year'}"
        )
    if policy.get("gdp_projection_curr_value") is not None:
        lines.append(
            f"- RBI GDP projection: {policy['gdp_projection_curr_value']:.1f}% "
            f"for {policy.get('gdp_projection_curr_fy') or 'the fiscal year'}"
        )
    return "\n".join(lines)


def _surprise_lines(actual: float, consensus, indicator: str) -> tuple[str, str]:
    """
    (headline suffix, consensus line). With no consensus on record — every
    release since April 2026 — the caller used to pass the headline itself as
    the consensus, and the prompt then told the model the print was "IN LINE
    WITH CONSENSUS". That is a fabricated fact in an analyst note.
    """
    if consensus is None:
        return "", "CONSENSUS: not available for this release."
    surprise = compute_surprise(actual=actual, consensus=consensus, indicator=indicator)
    return f" ({surprise.label})", f"CONSENSUS: {consensus}%"


def _text(msg) -> str:
    # Text blocks only: a response can also carry non-text blocks.
    return "".join(
        b.text for b in msg.content if isinstance(getattr(b, "text", None), str)
    ).strip()


def generate_cpi_brief(
    reference_month: str,
    headline_yoy: float,
    food_yoy: float | None,
    fuel_yoy: float | None,
    consensus: float | None,
    policy: dict | None = None,
    decomposition: dict | None = None,
) -> str:
    """
    Generate a 3-paragraph CPI flash brief via Claude.

    `decomposition` is the stored row's food/core contributions (computed at
    seed time from the Food and beverages division where available). When it
    is not supplied they are derived here from `food_yoy`.
    `policy` is engine.cross_ref.latest_mpc_decision().
    """
    dec = decomposition
    if dec is None and food_yoy is not None:
        dec = decompose_cpi(
            headline=headline_yoy,
            food_yoy=food_yoy,
            fuel_yoy=fuel_yoy,
            reference_month=reference_month,
        )
    suffix, consensus_line = _surprise_lines(headline_yoy, consensus, "CPI")

    if dec is None or dec.get("food_contrib") is None:
        decomposition_block = (
            "DECOMPOSITION: not available for this release — do not quote "
            "food, fuel or core contributions."
        )
    else:
        # Under CPI 2024=100 there is no "Fuel & Light" division, so
        # fuel_contrib is legitimately None for any release from Jan 2026.
        if dec.get("fuel_contrib") is None:
            fuel_line = (
                "- Fuel: not separately measured "
                "(no Fuel & Light division under CPI 2024=100)"
            )
        else:
            fuel_line = f"- Fuel: {dec['fuel_contrib']:+.2f}pp (fuel YoY {fuel_yoy}%)"
        ex_food = dec.get("core_definition") == "ex-food" or dec.get("fuel_contrib") is None
        core_label = "Core (ex-food)" if ex_food else "Core"
        food_note = f" (headline food inflation {food_yoy}%)" if food_yoy is not None else ""
        decomposition_block = (
            f"DECOMPOSITION (contributions to headline, pp, base {_base_year(reference_month, dec)}=100):\n"
            f"- Food: {dec['food_contrib']:+.2f}pp{food_note}\n"
            f"{fuel_line}\n"
            f"- {core_label}: {dec['core_contrib']:+.2f}pp (core YoY {dec['core_yoy']}%)"
        )

    prompt = f"""CPI Flash Brief — {reference_month}

HEADLINE: {headline_yoy}% YoY{suffix}
{consensus_line}

{decomposition_block}

{_policy_block(policy)}

Write the flash brief. Para 1: headline, and the surprise only if a consensus \
is given (≤50 words). \
Para 2: component story + MPC read (≤80 words). \
Para 3: bond yield implication and what it means for the rate path from the \
current policy setting (≤60 words)."""

    msg = _client().messages.create(
        model=MODEL,
        max_tokens=600,
        system=_SYSTEM,
        messages=[{"role": "user", "content": prompt}],
    )
    return _text(msg)


def _base_year(reference_month: str, dec: dict) -> str:
    """Weight base of a decomposition; stored rows do not carry it."""
    if dec.get("base_year"):
        return dec["base_year"]
    try:
        from engine.basket_weights import base_year_for_month
        return base_year_for_month(reference_month)
    except (ValueError, TypeError):
        return "2012"


def _pct(value) -> str:
    return f"{value:+.1f}%" if value is not None else "not published"


def generate_iip_brief(
    reference_month: str,
    headline_yoy: float,
    capital_goods: float | None,
    consumer_durables: float | None,
    consumer_nondurables: float | None,
    infra_construction: float | None,
    primary_goods: float | None,
    intermediate_goods: float | None,
    consensus: float | None,
    policy: dict | None = None,
    sectors: dict | None = None,
) -> str:
    """
    Generate a 3-paragraph IIP flash brief via Claude.

    Missing components are passed as None and reported to the model as "not
    published". They used to be replaced with 0.0, which the prompt then
    presented as a measured +0.0% growth rate.
    `sectors` may carry manufacturing_yoy / mining_yoy / electricity_yoy.
    """
    use_based = (capital_goods, consumer_durables, consumer_nondurables,
                 infra_construction, primary_goods, intermediate_goods)
    if all(v is not None for v in use_based):
        signal = assess_iip_composition(
            headline=headline_yoy,
            capital_goods=capital_goods,
            consumer_durables=consumer_durables,
            consumer_nondurables=consumer_nondurables,
            infra_construction=infra_construction,
            primary_goods=primary_goods,
            intermediate_goods=intermediate_goods,
        )
        investment = f" [investment demand: {signal.investment_demand}]"
        consumption = f" [consumption demand: {signal.consumption_demand}]"
        growth_read = f"MPC GROWTH READ: {signal.mpc_growth_read}"
    else:
        investment = consumption = ""
        growth_read = "MPC GROWTH READ: not assessed — use-based breakdown incomplete."

    suffix, consensus_line = _surprise_lines(headline_yoy, consensus, "IIP")

    sectors = sectors or {}
    sector_block = ""
    if any(sectors.get(k) is not None for k in ("manufacturing_yoy", "mining_yoy", "electricity_yoy")):
        sector_block = (
            "SECTORAL (YoY%):\n"
            f"- Manufacturing: {_pct(sectors.get('manufacturing_yoy'))}\n"
            f"- Mining: {_pct(sectors.get('mining_yoy'))}\n"
            f"- Electricity: {_pct(sectors.get('electricity_yoy'))}\n\n"
        )

    prompt = f"""IIP Flash Brief — {reference_month}

HEADLINE: {headline_yoy}% YoY{suffix}
{consensus_line}

{sector_block}USE-BASED BREAKDOWN (YoY%):
- Capital Goods: {_pct(capital_goods)}{investment}
- Consumer Durables: {_pct(consumer_durables)}{consumption}
- Consumer Non-Durables: {_pct(consumer_nondurables)}
- Infra/Construction: {_pct(infra_construction)}
- Primary Goods: {_pct(primary_goods)}
- Intermediate Goods: {_pct(intermediate_goods)}

{growth_read}

{_policy_block(policy)}

Write the flash brief. Para 1: headline, and the surprise only if a consensus \
is given (≤50 words). \
Para 2: decomposition — investment vs consumption signal, MPC growth assessment (≤80 words). \
Para 3: implication for the growth outlook and the rate path from the current \
policy setting (≤60 words)."""

    msg = _client().messages.create(
        model=MODEL,
        max_tokens=600,
        system=_SYSTEM,
        messages=[{"role": "user", "content": prompt}],
    )
    return _text(msg)
