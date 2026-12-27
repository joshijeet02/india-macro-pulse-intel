"""
The Proprietary Pulse index (engine/pulse_index.py).

Synthetic cases pin the properties the method was chosen for; the last block
runs on the committed snapshot history so a regression in the real numbers is
caught too.
"""
from datetime import date, timedelta

import pytest

from engine import pulse_index as pi
from engine.pulse_index import Observation


def _series(key, start, prices, step=7):
    slot = key.split("::")[0]
    return [
        Observation(start + timedelta(days=i * step), slot, key, p)
        for i, p in enumerate(prices) if p is not None
    ]


START = date(2026, 8, 3)   # a Monday


def test_uniform_price_rise_is_recovered_exactly():
    obs = []
    for key, base in [("rice::a", 80), ("atta::b", 60), ("sugar::c", 45), ("tea::d", 600)]:
        obs += _series(key, START, [base, base * 1.05, base * 1.10])
    idx = pi.compute_index(obs, "week")
    assert idx.values == pytest.approx([100.0, 105.0, 110.0], abs=0.01)


def test_product_churn_is_not_read_as_a_price_change():
    """A cheap listing replaced by a dear one of the same item, with neither
    changing price, must leave the index flat. Day-on-day chaining on the
    slot would have read this as a jump."""
    obs = []
    obs += _series("rice::cheap", START, [70, 70, None, None])
    obs += _series("rice::dear", START, [None, None, 120, 120])
    obs += _series("atta::x", START, [60, 60, 60, 60])
    obs += _series("sugar::y", START, [45, 45, 45, 45])
    obs += _series("tea::z", START, [600, 600, 600, 600])
    idx = pi.compute_index(obs, "week")
    assert idx.values == pytest.approx([100.0] * 4, abs=0.01)


def test_one_day_promotion_does_not_move_a_period():
    """Cells are medians: six days at 100 and one at 60 is a period at 100."""
    obs = []
    for key in ("rice::a", "atta::b", "sugar::c"):
        slot = key.split("::")[0]
        for d in range(14):
            price = 60.0 if (key == "rice::a" and d == 9) else 100.0
            obs.append(Observation(START + timedelta(days=d), slot, key, price))
    idx = pi.compute_index(obs, "week")
    assert idx.values == pytest.approx([100.0, 100.0], abs=0.01)


def test_pack_size_flip_is_downweighted():
    """One listing whose stored per-kg price doubles (a pack-size change
    under the same title) must not drag an otherwise flat basket up."""
    obs = []
    for i in range(8):
        obs += _series(f"sugar::s{i}", START, [50, 50, 50])
    obs += _series("sugar::flip", START, [50, 50, 100])
    idx = pi.compute_index(obs, "week")
    assert idx.values[-1] == pytest.approx(100.0, abs=1.5)


def test_weights_follow_the_cpi_basket():
    """Rice (weight 14.0) up 10% and tea (3.7) flat: the index moves most of
    the way with rice, not halfway."""
    obs = _series("rice::a", START, [80, 88]) + _series("rice::b", START, [90, 99])
    obs += _series("tea::c", START, [600, 600]) + _series("tea::d", START, [500, 500])
    idx = pi.compute_index(obs, "week")
    assert 107.0 < idx.values[-1] < 109.0


def test_too_little_data_yields_no_index():
    assert not pi.compute_index([], "week").ok
    assert not pi.compute_index(_series("rice::a", START, [80, 82]), "week").ok


def test_guards_reject_wrong_products_already_in_the_history():
    snaps = [{
        "fetched_at": "2026-12-01 01:00:00",
        "prices": {"food_and_beverages": {
            "paneer::healthy_vibes_matter_soya_tofu_paneer": 800.0,
            "paneer::milky_mist_paneer_200_g": 450.0,
            "tomato::priya_tomato_pickle_with_garlic_500g": 300.0,
            "potato::balasa_red_chilli_potato_papad_180g": 250.0,
            "banana::banana_plant_fresh_yellow_fruit_bunch": 199.0,
            "apple::4_pcs_apple_shape_kitchen_storage": 299.0,
            "milk::amul_milk_cake_200_g": 120.0,
            "sugar::fortune_sugar_1_kg": 99.0,
        }},
    }]
    kept = {o.key for o in pi.load_observations(snaps)}
    assert kept == {"paneer::milky_mist_paneer_200_g", "sugar::fortune_sugar_1_kg"}


def test_tracking_record_pairs_consecutive_months_only():
    monthly = pi.PulseIndex(periods=["2026-08", "2026-09", "2026-11"],
                            values=[100.0, 101.0, 103.0])
    rows = pi.tracking_record(monthly, official={"2026-08": 110.0, "2026-09": 111.1})
    assert [r["month"] for r in rows] == ["2026-09"]
    assert rows[0]["basket_mom"] == pytest.approx(1.0)
    assert rows[0]["official_mom"] == pytest.approx(1.0)
    assert rows[0]["gap"] == pytest.approx(0.0, abs=0.01)


def test_tracking_record_leaves_official_blank_when_not_ingested():
    monthly = pi.PulseIndex(periods=["2026-10", "2026-11"], values=[100.0, 102.0])
    rows = pi.tracking_record(monthly, official={"2026-09": 111.0})
    assert rows[0]["official_mom"] is None and rows[0]["gap"] is None


def test_latest_prices_lists_every_basket_item():
    obs = _series("rice::a", START, [80, 82])
    rows = pi.latest_prices(obs)
    assert len(rows) == 20
    rice = next(r for r in rows if r["item_id"] == "rice")
    assert rice["price"] == 82 and rice["price_basis"] == "per kg"
    milk = next(r for r in rows if r["item_id"] == "milk")
    assert milk["price"] is None and milk["days_priced_30d"] == 0


# ─── On the committed history ────────────────────────────────────────────────

@pytest.fixture(scope="module")
def real():
    return pi.summary(today=date(2026, 12, 27))


def test_real_history_produces_a_usable_index(real):
    weekly, monthly = real["weekly"], real["monthly"]
    assert weekly.ok and monthly.ok
    assert len(weekly.periods) >= 18 and len(monthly.periods) >= 5
    assert weekly.n_products >= 60


def test_real_index_is_plausible_for_grocery_prices(real):
    """Day-on-day chaining of this same data fell to ~78 within three weeks.
    Grocery prices do not do that; the index has to stay in a credible band."""
    assert all(85.0 < v < 125.0 for v in real["weekly"].values)
    assert all(90.0 < v < 120.0 for v in real["monthly"].values)


def test_real_history_overlaps_the_official_food_index(real):
    compared = [r for r in real["tracking"] if r["official_mom"] is not None]
    assert len(compared) >= 3, "Sep, Oct and Nov 2026 are all ingested"
    for r in compared:
        assert r["gap"] == pytest.approx(r["basket_mom"] - r["official_mom"], abs=0.02)


def test_signal_states_what_was_measured(real):
    text, plain, tone = pi.signal(real)
    assert "matched products" in text and "Against MOSPI's food index" in text
    assert "not the official" in plain
    assert tone == "info"


def test_verdict_does_not_flatter_a_basket_that_misses():
    """Gaps of several points against an index that moves about 1% a month is
    not tracking, and the tab has to say so."""
    compared = [
        {"basket_mom": 0.5, "official_mom": 1.3, "gap": -0.8},
        {"basket_mom": -4.2, "official_mom": 0.9, "gap": -5.1},
        {"basket_mom": 8.1, "official_mom": 0.6, "gap": 7.5},
    ]
    verdict = pi.tracking_verdict(compared)
    assert "does not track" in verdict and "4.5pp" in verdict


def test_verdict_withholds_judgement_on_a_short_record():
    verdict = pi.tracking_verdict([{"basket_mom": 0.5, "official_mom": 1.3, "gap": -0.8}])
    assert "too few months" in verdict


def test_verdict_recognises_a_close_record():
    compared = [{"basket_mom": m + 0.2, "official_mom": m, "gap": 0.2} for m in (0.8, 1.1, 0.9)]
    assert "Close so far" in pi.tracking_verdict(compared)
