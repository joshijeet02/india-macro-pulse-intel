"""
Proprietary Pulse tab — an online grocery price index, updated daily.

Reads `data/live_snapshots.json`, which the fetch-live-prices GitHub Action
appends to every morning. Until Dec 2026 this tab read a different store that
only a "Run Price Scrape" button on the deployed app could fill; Amazon blocks
the Streamlit Cloud host and the container's files do not persist, so that
store held one scrape from 5 Aug and the tab showed an index of 100 with
nothing to compare it to. The button is gone: nothing a visitor does on the
deployed app can add to the history, and saying otherwise was the bug.

The index itself is in engine/pulse_index.py.
"""
from __future__ import annotations

from datetime import date

import pandas as pd
import streamlit as st

from engine import pulse_index
from engine.data_sync import file_signature
from engine.live_sources import SNAPSHOT_PATH
from ui._mode import is_plain
from ui._provenance import BASKET_ESTIMATE

_TONE = {"success": st.success, "info": st.info, "warning": st.warning, "error": st.error}


@st.cache_data(show_spinner=False)
def _load(signature: str, today: str) -> dict:
    """Recomputed when the snapshot file changes or the day rolls over."""
    s = pulse_index.summary(date.fromisoformat(today))
    s["groups"] = pulse_index.group_changes(s["observations"])
    s["prices"] = pulse_index.latest_prices(s["observations"])
    s["signal"] = pulse_index.signal(s)
    return s


def render_ecomm_section(ensure_browser=None):
    """`ensure_browser` is accepted for backwards compatibility and unused:
    this tab no longer launches a scrape."""
    del ensure_browser
    s = _load(file_signature(SNAPSHOT_PATH), date.today().isoformat())
    weekly, monthly, cov = s["weekly"], s["monthly"], s["coverage"]

    st.markdown(
        "**Online grocery price index** · Amazon India · Delhi (110001) · "
        "matched products, CPI food weights"
    )
    st.warning(BASKET_ESTIMATE)

    if not weekly.ok:
        st.info(
            "Not enough price history to build the index yet. The daily job "
            "needs to price the same products in at least two different weeks."
        )
        with st.expander("Basket composition (20 items)"):
            _render_basket_reference()
        return

    _render_freshness(cov)
    _render_headline(weekly, monthly, cov)

    text, plain, tone = s["signal"]
    st.subheader("What the basket shows")
    _TONE.get(tone, st.info)(plain if is_plain() else text)

    _render_chart(weekly)
    _render_tracking(s["tracking"], monthly)
    _render_groups(s["groups"])
    _render_prices(s["prices"], cov)

    with st.expander("How this index is built"):
        _render_method(weekly, monthly, cov)
    with st.expander("Basket composition (20 items)"):
        _render_basket_reference()


# ─── Sections ────────────────────────────────────────────────────────────────

def _render_freshness(cov: dict) -> None:
    age = cov["age_days"]
    when = "today" if age == 0 else "yesterday" if age == 1 else f"{age} days ago"
    line = (
        f"Last priced **{cov['last_day']}** ({when}) · priced on "
        f"**{cov['days_30d']} of the last 30 days** · "
        f"**{cov['slots_30d']} of 20** basket items "
        f"({cov['weight_30d']:.0f}% of basket weight) seen in that time · "
        f"collecting since {cov['first_day']}"
    )
    if age is not None and age > 4:
        st.error(
            f"{line}\n\nThe daily price job has not delivered grocery prices for "
            f"{age} days — Amazon is probably blocking it. The figures below are "
            f"as of {cov['last_day']}."
        )
    else:
        st.caption(line)


def _render_headline(weekly, monthly, cov: dict) -> None:
    cols = st.columns(4)
    latest = weekly.values[-1]
    cols[0].metric(
        "Index (latest week)",
        f"{latest:.1f}",
        help=f"100 = week of {weekly.periods[0]}. Week of {weekly.periods[-1]}, "
             f"{weekly.products[-1]} products priced.",
    )
    back = min(4, len(weekly.values) - 1)
    four = (latest / weekly.values[-1 - back] - 1) * 100
    cols[1].metric(
        f"Last {back} weeks", f"{four:+.1f}%",
        help=f"Change from the week of {weekly.periods[-1 - back]}.",
    )
    # Latest COMPLETE month: the current one is still filling in.
    this_month = date.today().isoformat()[:7]
    full = [i for i, m in enumerate(monthly.periods) if m < this_month]
    if monthly.ok and len(full) >= 2:
        i, j = full[-1], full[-2]
        mom = (monthly.values[i] / monthly.values[j] - 1) * 100
        cols[2].metric(
            f"{_month_label(monthly.periods[i])} vs {_month_label(monthly.periods[j])}",
            f"{mom:+.1f}%",
            help="Month-on-month change between the two most recent complete months.",
        )
    else:
        cols[2].metric("Latest full month", "—")
    cols[3].metric(
        "Since collection began", f"{latest - 100:+.1f}%",
        help=f"From the week of {weekly.periods[0]}.",
    )


def _render_chart(weekly) -> None:
    st.subheader("Basket price change since collection began (%)")
    # Plotted as % change, not the index level: a level chart starts its axis
    # at zero and flattens a 10-point move into a near-straight line.
    df = pd.DataFrame(
        {"Change since first week (%)": [round(v - 100.0, 2) for v in weekly.values]},
        index=pd.to_datetime(weekly.periods),
    )
    df.index.name = "Week starting"
    st.line_chart(df)
    thin = [p for p, n in zip(weekly.periods, weekly.products) if n < 12]
    st.caption(
        f"0 = week of {weekly.periods[0]}. Built from {weekly.n_products} products "
        f"and {weekly.n_observations:,} daily prices. Week-to-week moves of a point "
        f"or two are within the noise of a basket this size"
        + (f"; {len(thin)} of {len(weekly.periods)} weeks rest on fewer than 12 "
           f"products." if thin else ".")
        + " October includes Amazon's festival sale."
    )


def _render_tracking(rows: list[dict], monthly) -> None:
    st.subheader("Against MOSPI's food index")
    if not rows:
        st.info("The basket needs two consecutive months before it can be compared.")
        return
    this_month = date.today().isoformat()[:7]
    first_month = monthly.periods[0]
    table = []
    for r in rows:
        note = []
        if r["month"] == this_month:
            note.append("month in progress")
        if r["month"] == _next_month(first_month):
            note.append(f"{_month_label(first_month)} was a partial month")
        table.append({
            "Month": _month_label(r["month"]),
            "Basket, m/m": f"{r['basket_mom']:+.1f}%",
            "Official food index, m/m": (
                f"{r['official_mom']:+.1f}%" if r["official_mom"] is not None
                else "not in our data yet"
            ),
            "Gap": f"{r['gap']:+.1f}pp" if r["gap"] is not None else "—",
            "Note": "; ".join(note),
        })
    st.dataframe(pd.DataFrame(table), width="stretch", hide_index=True)
    compared = [r for r in rows if r["gap"] is not None]
    if compared:
        st.caption(
            f"Compared for {len(compared)} month{'s' if len(compared) != 1 else ''}: "
            f"{pulse_index.tracking_verdict(compared)} The official column fills "
            f"in as each MOSPI release is ingested."
        )
    else:
        st.caption(
            "No month has both a basket reading and an official division-level "
            "index yet."
        )


def _render_groups(groups: list[dict]) -> None:
    st.subheader("By CPI food sub-group")
    priced = [g for g in groups if g["change_pct"] is not None]
    if priced:
        chart = pd.DataFrame(
            {"Change (%)": [g["change_pct"] for g in priced]},
            index=[g["cpi_group"] for g in priced],
        )
        st.bar_chart(chart)
    table = pd.DataFrame([
        {
            "CPI sub-group": g["cpi_group"],
            "Basket weight": f"{g['weight']:.1f}%",
            "Price change": f"{g['change_pct']:+.1f}%" if g["change_pct"] is not None else "not priceable",
            "Period": (
                f"{_month_label(g['from'])} → {_month_label(g['to'])}"
                if g["change_pct"] is not None else "—"
            ),
            "Products tracked": g["products"],
        }
        for g in groups
    ])
    st.dataframe(table, width="stretch", hide_index=True)
    unpriced = [g for g in groups if g["change_pct"] is None]
    if unpriced:
        share = sum(g["weight"] for g in unpriced)
        st.caption(
            f"{', '.join(g['cpi_group'] for g in unpriced)} "
            f"({share:.0f}% of basket weight) could not be priced consistently: "
            f"Amazon lists fresh produce and dairy only for some delivery "
            f"locations, and what the search returns instead is often not the "
            f"product. Those results are rejected rather than counted, so the "
            f"index is in practice a packaged-staples index."
        )


def _render_prices(prices: list[dict], cov: dict) -> None:
    st.subheader("Latest price per basket item")
    last_day = date.fromisoformat(cov["last_day"])
    rows = []
    for p in prices:
        if p["price"] is None:
            status = "never priced"
        else:
            age = (last_day - date.fromisoformat(p["last_seen"])).days
            status = "current" if age <= 7 else f"stale ({age} days)"
        rows.append({
            "Item": p["name"],
            "CPI sub-group": p["cpi_group"],
            "Product last matched": p["product"] or "—",
            "Price (₹)": f"{p['price']:,.0f} {p['price_basis']}" if p["price"] else "—",
            "Last seen": p["last_seen"] or "—",
            "Days priced (last 30)": p["days_priced_30d"],
            "Status": status,
        })
    st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)
    st.caption(
        "Prices are normalised using the basket's pack size, so a product sold "
        "in a different pack shows a per-kg figure that is off. The index is "
        "unaffected: each product is only ever compared with its own earlier "
        "prices."
    )


def _render_method(weekly, monthly, cov: dict) -> None:
    st.markdown(
        f"""
- **Collection.** A scheduled job searches Amazon India for each of the 20
  basket items every morning and commits the prices to the repository. It has
  delivered grocery prices on {cov['days_with_data']} days since
  {cov['first_day']}. Results that are not the product (tofu for paneer, pickle
  for tomato, a banana plant for bananas) are rejected.
- **Same product, not same search.** A price only counts when the same
  product has been seen in at least two different periods. A new listing
  starts its own series; it is never compared with the listing it replaced.
- **Index.** A time-product dummy regression: log price = product effect +
  period effect. The period effects are the index. It uses every repeat
  observation, does not drift the way a day-on-day chain does, and is weighted
  by CPI food weights. Each product's price for a period is its median, so a
  one-day promotion does not move it, and a listing whose price jumps out of
  line (usually a pack-size change) is down-weighted.
- **What it covers.** {weekly.n_products} products across the items that can
  be priced online. It is one retailer in one city, including its sale events.
- **What it is not.** A nowcast of CPI food. The official index is a national
  average in which fresh vegetables, fruit and milk carry about two-fifths of
  the weight; this basket prices almost none of that.
"""
    )


def _render_basket_reference() -> None:
    from engine.ecomm_basket import BASKET
    rows = [
        {"Item": i["name"], "CPI sub-group": i["cpi_group"],
         "Pack searched": i["unit"], "Basket weight": f"{i['weight']:.1f}%"}
        for i in BASKET
    ]
    st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)


# ─── Helpers ─────────────────────────────────────────────────────────────────

def _month_label(month: str) -> str:
    return pd.Timestamp(f"{month}-01").strftime("%b %Y")


def _next_month(month: str) -> str:
    y, m = int(month[:4]), int(month[5:7])
    return f"{y + 1}-01" if m == 12 else f"{y}-{m + 1:02d}"
