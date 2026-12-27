"""
Proprietary Pulse — a grocery price index built from the daily price snapshots.

Where the data comes from
-------------------------
`.github/workflows/fetch-live-prices.yml` runs every morning, scrapes the
grocery basket from Amazon India and commits the prices to
`data/live_snapshots.json`. That file has grown every day since 5 Aug 2026.

The Proprietary Pulse tab did not read it. It read a separate store
(`data/amazon_prices.json` → SQLite) that is only written when a visitor
presses "Run Price Scrape" on the deployed app — where Amazon blocks the
host, and where anything that is written disappears on the next container
restart. That store holds a single scrape, so the tab showed an index of
exactly 100 with nothing to compare it to, for five months, while the real
history accumulated next door. This module is the tab's engine on the real
history.

Why a regression and not a chain
--------------------------------
The obvious construction is to chain day-on-day matched-product relatives.
On this data it fails badly: Amazon returns a different product for the same
search on most days, so a typical daily link rests on two or three matched
products, and listed prices bounce with promotions. Chaining thin, bouncing
links drifts — measured on the real snapshots it "found" a 22% fall in
grocery prices in three weeks.

The standard remedy for scraped prices with product churn is a multilateral
index. The one used here is the time-product dummy (TPD) regression:

    ln(price of product i in period t) = a_i + d_t + error

`a_i` absorbs everything fixed about a product — brand, quality, and pack
size (so a 2 kg pack priced under a 5 kg slot does no harm, because it is
only ever compared with itself). `d_t` is what is left: the common price
movement in period t. The index is 100 * exp(d_t - d_0). It uses every
observation of every product seen in at least two periods, cannot drift, and
does not care which days a product happened to be scraped.

Two refinements:
  * Each product-period cell is the MEDIAN of that product's prices in the
    period, so a one-day promotion does not move it.
  * The regression is weighted by CPI basket weight (shared between the
    products observed in a slot) and fitted robustly (Huber), so a listing
    that silently changes pack size shows up as an outlier and is
    down-weighted instead of moving the index.

What it is not: a forecast of CPI food. It prices packaged goods sold online
in one city; CPI food is a national average dominated by fresh produce sold
in markets. The tab reports the comparison with the official food index for
every month both exist, so the gap is measured rather than asserted.
"""
from __future__ import annotations

import json
import math
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Optional

from engine.ecomm_basket import BASKET, BASKET_BY_ID

DIVISION = "food_and_beverages"
DIVISION_HISTORY_PATH = Path(__file__).parent.parent / "data" / "division_indices.json"

# A period needs this many product cells to be estimated at all.
MIN_CELLS_PER_PERIOD = 3
# Huber tuning constant, in robust standard deviations.
HUBER_K = 2.0


@dataclass
class Observation:
    day: date
    slot: str          # basket item_id
    key: str           # product identity (slot::title-tokens)
    price: float


@dataclass
class PulseIndex:
    periods: list[str] = field(default_factory=list)       # ISO week start or YYYY-MM
    values: list[float] = field(default_factory=list)      # base 100 at first period
    products: list[int] = field(default_factory=list)      # products priced per period
    slots: list[int] = field(default_factory=list)         # basket slots priced per period
    n_products: int = 0                                     # products in the regression
    n_observations: int = 0                                 # raw prices used

    @property
    def ok(self) -> bool:
        return len(self.values) >= 2

    def change_pct(self, i: int = -1, j: int = -2) -> Optional[float]:
        if len(self.values) < 2:
            return None
        try:
            return (self.values[i] / self.values[j] - 1.0) * 100.0
        except (IndexError, ZeroDivisionError):
            return None


# ─── Observations ────────────────────────────────────────────────────────────

def _passes_guards(slot: str, key: str) -> bool:
    """
    Apply the basket's wrong-product guards to a stored product key.

    Snapshots keep only the first few title tokens, but that is where the
    product noun is, and it is enough to throw out what earlier scrapes let
    through: tofu recorded as paneer, tomato pickle as tomato, potato papad as
    potato, a banana plant as bananas.
    """
    item = BASKET_BY_ID.get(slot)
    if item is None:
        return False
    title = key.split("::", 1)[-1].replace("_", " ")
    include = item.get("match_include")
    if include and not any(term.lower() in title for term in include):
        return False
    exclude = item.get("match_exclude")
    if exclude and any(term.lower() in title for term in exclude):
        return False
    return True


def load_observations(snapshots: Optional[list] = None) -> list[Observation]:
    """Every guarded grocery price in the snapshot history, oldest first."""
    if snapshots is None:
        from engine.live_sources import load_snapshots
        snapshots = load_snapshots()

    out: list[Observation] = []
    for snap in snapshots:
        items = (snap.get("prices") or {}).get(DIVISION)
        if not isinstance(items, dict):
            continue
        try:
            day = date.fromisoformat(str(snap.get("fetched_at", ""))[:10])
        except ValueError:
            continue
        for key, price in items.items():
            slot = key.split("::", 1)[0]
            if not isinstance(price, (int, float)) or price <= 0:
                continue
            if not _passes_guards(slot, key):
                continue
            out.append(Observation(day, slot, key, float(price)))
    return out


# ─── Periods ─────────────────────────────────────────────────────────────────

def week_of(day: date) -> str:
    """ISO date of the Monday starting the week."""
    return (day - timedelta(days=day.weekday())).isoformat()


def month_of(day: date) -> str:
    return day.isoformat()[:7]


_PERIOD_FN = {"week": week_of, "month": month_of}


# ─── The index ───────────────────────────────────────────────────────────────

def compute_index(
    observations: list[Observation],
    period: str = "week",
    slots: Optional[set[str]] = None,
    min_cells: int = MIN_CELLS_PER_PERIOD,
) -> PulseIndex:
    """
    Weighted, robust time-product dummy index. See the module docstring.

    `slots` restricts the basket (used for the per-group indices).
    Returns an empty PulseIndex when there is too little data to estimate.
    """
    import numpy as np

    period_fn = _PERIOD_FN[period]
    obs = [o for o in observations if slots is None or o.slot in slots]

    # Product-period cells: median price, so a one-day promotion cannot move it.
    raw: dict[tuple[str, str], list[float]] = defaultdict(list)
    for o in obs:
        raw[(o.key, period_fn(o.day))].append(o.price)
    cells = {c: statistics.median(v) for c, v in raw.items()}

    # A product seen in one period says nothing about change; and a period
    # with a couple of cells is not an estimate. Dropping one can expose the
    # other, so repeat until stable.
    while True:
        per_product = Counter(k for k, _ in cells)
        per_period = Counter(t for _, t in cells)
        keep = {
            c: v for c, v in cells.items()
            if per_product[c[0]] >= 2 and per_period[c[1]] >= min_cells
        }
        if len(keep) == len(cells):
            break
        cells = keep

    periods = sorted({t for _, t in cells})
    products = sorted({k for k, _ in cells})
    if len(periods) < 2 or not products:
        return PulseIndex()

    p_idx = {k: i for i, k in enumerate(products)}
    t_idx = {t: i for i, t in enumerate(periods)}
    slot_count = Counter((k.split("::", 1)[0], t) for k, t in cells)

    n = len(cells)
    X = np.zeros((n, len(products) + len(periods) - 1))
    y = np.zeros(n)
    w = np.zeros(n)
    for row, ((key, t), price) in enumerate(cells.items()):
        slot = key.split("::", 1)[0]
        X[row, p_idx[key]] = 1.0
        if t_idx[t] > 0:                       # first period is the base
            X[row, len(products) + t_idx[t] - 1] = 1.0
        y[row] = math.log(price)
        # A slot's CPI weight is shared by the products priced in it that
        # period, so a slot with five listings counts no more than one with one.
        w[row] = BASKET_BY_ID[slot]["weight"] / slot_count[(slot, t)]

    # Iteratively reweighted least squares with Huber weights.
    robust = np.ones(n)
    beta = None
    for _ in range(12):
        sw = np.sqrt(w * robust)
        beta, *_ = np.linalg.lstsq(X * sw[:, None], y * sw, rcond=None)
        resid = y - X @ beta
        mad = float(np.median(np.abs(resid - np.median(resid))))
        scale = max(1.4826 * mad, 0.02)        # never tighter than ~2%
        new = np.minimum(1.0, HUBER_K * scale / np.maximum(np.abs(resid), 1e-12))
        if np.allclose(new, robust, atol=1e-4):
            robust = new
            break
        robust = new

    deltas = [0.0] + [float(b) for b in beta[len(products):]]
    used_periods = {t for _, t in cells}
    per_period_products = Counter(t for _, t in cells)
    per_period_slots: dict[str, set] = defaultdict(set)
    for key, t in cells:
        per_period_slots[t].add(key.split("::", 1)[0])
    used_keys = {k for k, _ in cells}

    return PulseIndex(
        periods=periods,
        values=[round(100.0 * math.exp(d), 2) for d in deltas],
        products=[per_period_products[t] for t in periods],
        slots=[len(per_period_slots[t]) for t in periods],
        n_products=len(products),
        n_observations=sum(
            1 for o in obs if o.key in used_keys and period_fn(o.day) in used_periods
        ),
    )


# ─── Breakdowns ──────────────────────────────────────────────────────────────

def group_changes(observations: list[Observation]) -> list[dict]:
    """
    Per CPI food sub-group: change from the first to the latest month the
    group could be priced in. Groups with too little data are reported as
    unpriced rather than left out, so the gaps are visible.
    """
    groups: dict[str, set[str]] = defaultdict(set)
    weights: dict[str, float] = defaultdict(float)
    for item in BASKET:
        groups[item["cpi_group"]].add(item["item_id"])
        weights[item["cpi_group"]] += item["weight"]

    rows = []
    for group, slots in groups.items():
        # A sub-group has only a handful of products, so accept thinner
        # months than the headline index does; the product count is reported.
        idx = compute_index(observations, period="month", slots=slots, min_cells=2)
        rows.append({
            "cpi_group": group,
            "weight": round(weights[group], 1),
            "change_pct": round((idx.values[-1] / idx.values[0] - 1) * 100, 1) if idx.ok else None,
            "from": idx.periods[0] if idx.ok else None,
            "to": idx.periods[-1] if idx.ok else None,
            "products": idx.n_products,
        })
    return sorted(rows, key=lambda r: -r["weight"])


def latest_prices(observations: list[Observation], today: Optional[date] = None) -> list[dict]:
    """
    One row per basket slot: the most recently priced product and how often
    the slot was priced in the last 30 days.
    """
    today = today or (max(o.day for o in observations) if observations else date.today())
    last: dict[str, Observation] = {}
    recent_days: dict[str, set] = defaultdict(set)
    for o in observations:
        if o.slot not in last or o.day >= last[o.slot].day:
            last[o.slot] = o
        if (today - o.day).days < 30:
            recent_days[o.slot].add(o.day)

    rows = []
    for item in BASKET:
        o = last.get(item["item_id"])
        rows.append({
            "item_id": item["item_id"],
            "name": item["name"],
            "cpi_group": item["cpi_group"],
            "weight": item["weight"],
            "product": _display_name(o.key) if o else None,
            "price": o.price if o else None,
            "price_basis": _price_basis(item["unit"]),
            "last_seen": o.day.isoformat() if o else None,
            "days_priced_30d": len(recent_days.get(item["item_id"], ())),
        })
    return rows


def _display_name(key: str) -> str:
    return key.split("::", 1)[-1].replace("_", " ").title()


def _price_basis(unit: str) -> str:
    """What the stored number is per — the scraper normalises weights and volumes."""
    u = unit.lower()
    if u.endswith("kg") or u.endswith("g"):
        return "per kg"
    if u.endswith("ml") or u.endswith("l"):
        return "per litre"
    return f"per {unit}"


def coverage(observations: list[Observation], today: Optional[date] = None) -> dict:
    """How current and how complete the price collection is."""
    if not observations:
        return {"first_day": None, "last_day": None, "days_with_data": 0,
                "days_30d": 0, "slots_30d": 0, "weight_30d": 0.0, "age_days": None}
    days = sorted({o.day for o in observations})
    today = today or date.today()
    recent = [o for o in observations if (days[-1] - o.day).days < 30]
    slots = {o.slot for o in recent}
    total_weight = sum(i["weight"] for i in BASKET)
    return {
        "first_day": days[0].isoformat(),
        "last_day": days[-1].isoformat(),
        "days_with_data": len(days),
        "days_30d": len({o.day for o in recent}),
        "slots_30d": len(slots),
        "weight_30d": round(
            100.0 * sum(BASKET_BY_ID[s]["weight"] for s in slots) / total_weight, 1
        ),
        "age_days": (today - days[-1]).days,
    }


# ─── Against the official print ──────────────────────────────────────────────

def official_food_index(path: Path = DIVISION_HISTORY_PATH) -> dict[str, float]:
    """{YYYY-MM: MOSPI food & beverages index level} from the committed releases."""
    try:
        months = json.loads(path.read_text()).get("months", {})
    except (OSError, json.JSONDecodeError, AttributeError):
        return {}
    out = {}
    for month, entry in months.items():
        level = ((entry or {}).get("divisions") or {}).get(DIVISION)
        if isinstance(level, (int, float)):
            out[month] = float(level)
    return out


def tracking_record(monthly: PulseIndex, official: Optional[dict] = None) -> list[dict]:
    """
    Month-on-month change in the basket next to the official food index, for
    every pair of consecutive months both series cover.

    The first month of the basket is partial (collection began mid-month), so
    the first comparison is flagged rather than hidden.
    """
    official = official_food_index() if official is None else official
    level = dict(zip(monthly.periods, monthly.values))
    rows = []
    for prev, cur in zip(monthly.periods, monthly.periods[1:]):
        if not _consecutive(prev, cur):
            continue
        basket = (level[cur] / level[prev] - 1) * 100
        off = None
        if prev in official and cur in official:
            off = (official[cur] / official[prev] - 1) * 100
        rows.append({
            "month": cur,
            "basket_mom": round(basket, 2),
            "official_mom": round(off, 2) if off is not None else None,
            "gap": round(basket - off, 2) if off is not None else None,
        })
    return rows


def tracking_verdict(compared: list[dict]) -> str:
    """
    One sentence on how the basket has done against the official index, from
    the months compared so far. Says what the record supports and no more.
    """
    n = len(compared)
    mae = sum(abs(r["gap"]) for r in compared) / n
    official_scale = sum(abs(r["official_mom"]) for r in compared) / n
    if n < 3:
        return (
            f"mean absolute gap {mae:.1f}pp, on too few months to judge."
        )
    if mae > max(1.0, 2 * official_scale):
        return (
            f"mean absolute gap {mae:.1f}pp, several times the official index's "
            f"own typical monthly move ({official_scale:.1f}%). On this record "
            f"the basket does not track food CPI month to month and should not "
            f"be read as a signal for the next print."
        )
    return (
        f"mean absolute gap {mae:.1f}pp against a typical official move of "
        f"{official_scale:.1f}%. Close so far, on a short record."
    )


def _consecutive(prev: str, cur: str) -> bool:
    py, pm = int(prev[:4]), int(prev[5:7])
    return cur == (f"{py + 1}-01" if pm == 12 else f"{py}-{pm + 1:02d}")


def signal(s: Optional[dict] = None) -> tuple[str, str, str]:
    """
    (analyst text, plain-English text, tone) describing what the basket shows.

    States what was measured and nothing more. The previous version of this
    text told readers a rising basket "historically precedes a CPI food
    surprise of +0.3-0.6pp" — a track record that did not exist: the basket
    had one observation. Until the comparison table has enough months to
    support a claim like that, none is made.
    """
    s = summary() if s is None else s
    weekly, monthly, cov = s["weekly"], s["monthly"], s["coverage"]
    if not weekly.ok:
        return (
            "No basket signal yet: the daily price job has not collected enough "
            "repeat observations of the same products to measure a change.",
            "We don't have enough grocery price data yet to say which way prices "
            "are moving.",
            "info",
        )

    back = min(4, len(weekly.values) - 1)
    recent = (weekly.values[-1] / weekly.values[-1 - back] - 1) * 100
    total = (weekly.values[-1] / weekly.values[0] - 1) * 100
    direction = "up" if recent > 0.5 else "down" if recent < -0.5 else "flat"

    text = (
        f"Online grocery basket {direction} {abs(recent):.1f}% over the last "
        f"{back} week{'s' if back != 1 else ''} and {total:+.1f}% since "
        f"{cov['first_day']} ({weekly.n_products} matched products, "
        f"{cov['weight_30d']:.0f}% of basket weight priced in the last 30 days)."
    )
    compared = [r for r in s["tracking"] if r["official_mom"] is not None]
    if compared:
        last = compared[-1]
        text += (
            f" Against MOSPI's food index over {len(compared)} "
            f"month{'s' if len(compared) != 1 else ''} (latest {last['month']}: "
            f"basket {last['basket_mom']:+.1f}% m/m, official "
            f"{last['official_mom']:+.1f}%): {tracking_verdict(compared)}"
        )
    else:
        text += " It has not yet overlapped with an official food index month."

    plain = {
        "up": f"Packaged grocery prices online have risen about {abs(recent):.1f}% "
              f"over the past month.",
        "down": f"Packaged grocery prices online have fallen about {abs(recent):.1f}% "
                f"over the past month.",
        "flat": "Packaged grocery prices online have barely moved over the past month.",
    }[direction] + (
        " This is our own measurement from one online store, not the official "
        "inflation figure, and it mostly misses fresh vegetables, fruit and milk."
    )
    # Neutral tone: a move in this basket has not been shown to carry over to
    # CPI, so it is information, not a warning.
    return text, plain, "info"


def summary(today: Optional[date] = None) -> dict:
    """Everything the tab and the alpha signal need, computed once."""
    obs = load_observations()
    weekly = compute_index(obs, "week")
    monthly = compute_index(obs, "month")
    return {
        "observations": obs,
        "weekly": weekly,
        "monthly": monthly,
        "coverage": coverage(obs, today),
        "tracking": tracking_record(monthly) if monthly.ok else [],
    }
