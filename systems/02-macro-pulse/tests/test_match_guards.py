"""
Wrong-product guards for the Amazon matcher.

Every case below is a REAL bad match from the first live scrape on
2026-08-05. Before these guards the scraper recorded egg cartons at Rs.7722
as the price of a dozen eggs, and an onion as the price of potato. Outlier
rejection could not catch either: it needs trailing history, and a first
observation has none.
"""
import pytest

from engine.ecomm_basket import BASKET, BASKET_BY_ID
from scrapers.amazon import passes_match_guards


@pytest.mark.parametrize("item_id,title,price", [
    ("eggs",          "Zhanmai Egg Cartons 12 Count, 25 Pack Bulk Paper Pulp", 7722.0),
    ("potato",        "Fresh Onion, 1kg", 35.0),
    ("sunflower_oil", "Fortune Xpert Pro Immunity Oil 850g pouch | Blend of oils", 171.0),
    ("tomato",        "Fresh", 50.0),
    ("milk",          "Amul", 83.0),
])
def test_real_bad_matches_are_rejected(item_id, title, price):
    assert passes_match_guards(title, price, BASKET_BY_ID[item_id]) is False


@pytest.mark.parametrize("item_id,title,price", [
    ("rice",             "India Gate Basmati Rice Everyday 5 kg", 369.0),
    ("atta",             "Nature's Superfoods Aashirvaad Organic Atta, 5kg", 382.0),
    ("mustard_oil",      "Fortune Premium Kachi Ghani Pure Mustard Oil, 1 ltr", 205.0),
    ("paneer",           "Amul Fresh Malai Paneer Block Pouch, 200 g", 92.0),
    ("coriander_powder", "Catch Coriander Powder | Dhaniya Powder, 200g", 50.0),
    ("tea",              "Society Leaf Tea 100% Pure Assam CTC", 155.0),
])
def test_real_good_matches_are_kept(item_id, title, price):
    assert passes_match_guards(title, price, BASKET_BY_ID[item_id]) is True


def test_absurd_price_rejected_even_with_right_keyword():
    """A correct keyword must not rescue an implausible price."""
    assert passes_match_guards("Farm Fresh Eggs 12 pack", 7722.0, BASKET_BY_ID["eggs"]) is False


def test_every_basket_item_carries_guards():
    """A guardless item silently reverts to the old, unprotected behaviour."""
    for item in BASKET:
        assert item.get("match_include"), f"{item['item_id']} has no match_include"
        assert item.get("price_range"), f"{item['item_id']} has no price_range"
        lo, hi = item["price_range"]
        assert 0 < lo < hi, f"{item['item_id']} has a nonsensical price_range"


def test_item_with_no_guards_configured_passes():
    """Guards are opt-in per item — absent config must not reject everything."""
    assert passes_match_guards("anything at all", 42.0, {"item_id": "x"}) is True


# ─── Tracking the same product across days (Dec 2026) ────────────────────────

def _cand(title, price, sponsored=False):
    return {"title": title, "price": price, "sponsored": sponsored}


def test_tracked_product_is_chosen_over_the_median():
    """The median rule returned a different product most days, so a typical
    day shared two or three products with the one before. A product already
    being tracked must win when it is on the page."""
    from engine.ecomm_basket import BASKET_BY_ID
    from scrapers.amazon import _pick_matches, title_key

    cands = [
        _cand("Cheap Brand Sugar 1kg", 60),
        _cand("Median Brand Sugar 1kg", 80),
        _cand("Fortune Sugar, 1 kg", 99),
    ]
    picked = _pick_matches(cands, BASKET_BY_ID["sugar"], [title_key("Fortune Sugar, 1 kg")], 1)
    assert [c["title"] for c in picked] == ["Fortune Sugar, 1 kg"]


def test_without_tracking_the_original_median_rule_applies():
    from engine.ecomm_basket import BASKET_BY_ID
    from scrapers.amazon import _pick_matches

    cands = [_cand("A Sugar 1kg", 60), _cand("B Sugar 1kg", 80), _cand("C Sugar 1kg", 99)]
    assert _pick_matches(cands, BASKET_BY_ID["sugar"], None, 1)[0]["price"] == 80


def test_several_distinct_products_per_item_tracked_first():
    from engine.ecomm_basket import BASKET_BY_ID
    from scrapers.amazon import _pick_matches, title_key

    cands = [
        _cand("A Sugar 1kg", 60), _cand("B Sugar 1kg", 80), _cand("C Sugar 1kg", 99),
        _cand("C Sugar 1kg", 101),          # same product listed twice
        _cand("Sponsored Sugar 1kg", 70, sponsored=True),
    ]
    picked = _pick_matches(cands, BASKET_BY_ID["sugar"], [title_key("C Sugar 1kg")], 3)
    titles = [c["title"] for c in picked]
    assert titles[0] == "C Sugar 1kg"
    assert len(titles) == len(set(titles)) == 3
    assert "Sponsored Sugar 1kg" not in titles


def test_tracked_product_still_has_to_pass_the_guards():
    """Tofu was tracked as paneer for months; being tracked is not a pass."""
    from engine.ecomm_basket import BASKET_BY_ID
    from scrapers.amazon import _pick_matches, title_key

    tofu = "Healthy Vibes Matter Soya Tofu Paneer 200g"
    picked = _pick_matches(
        [_cand(tofu, 160), _cand("Milky Mist Paneer 200 g", 95)],
        BASKET_BY_ID["paneer"], [title_key(tofu)], 1,
    )
    assert [c["title"] for c in picked] == ["Milky Mist Paneer 200 g"]


@pytest.mark.parametrize("item_id,title", [
    ("paneer", "Urban Platter Firm Tofu 200g Ambient"),
    ("tomato", "Priya Tomato Pickle with Garlic 500g"),
    ("tomato", "Midday fresh Tomato Flavoured Murukku Snacks, 500 gm"),
    ("potato", "Balasa Red Chilli Potato Papad 180g"),
    ("banana", "Banana Plant Fresh Yellow Fruit Bunch"),
    ("banana", "Banana Flower Fresh Produce Pack of 1"),
    ("apple", "4 Pcs Apple Shape Kitchen Storage Box"),
    ("apple", "6 Piece Newborn Baby Bedding Gift Set Apple"),
    ("onion", "Veeba Sweet Onion Sauce 350g"),
    ("milk", "Amul Milk Cake 200 g"),
    ("eggs", "Keya Any Time Eggs Spice Mix"),
])
def test_guards_reject_what_the_daily_scrape_actually_matched(item_id, title):
    from engine.ecomm_basket import BASKET_BY_ID
    from scrapers.amazon import passes_match_guards

    item = BASKET_BY_ID[item_id]
    mid_price = sum(item["price_range"]) / 2
    assert not passes_match_guards(title, mid_price, item)


def test_tracked_products_ranks_by_how_often_seen():
    from engine.live_sources import tracked_products

    snaps = [
        {"fetched_at": f"2026-12-{d:02d} 01:00:00", "prices": {"food_and_beverages": items}}
        for d, items in [
            (1, {"sugar::fortune_sugar_1_kg": 99, "sugar::other": 80}),
            (2, {"sugar::fortune_sugar_1_kg": 99}),
            (3, {"sugar::fortune_sugar_1_kg": 99, "tea::tata": 640}),
        ]
    ]
    got = tracked_products(snapshots=snaps)
    assert got["sugar"] == ["fortune_sugar_1_kg", "other"]
    assert got["tea"] == ["tata"]


def test_tracked_products_forgets_listings_not_seen_recently():
    from engine.live_sources import tracked_products

    snaps = [
        {"fetched_at": "2026-06-01 01:00:00", "prices": {"food_and_beverages": {"sugar::old": 70}}},
        {"fetched_at": "2026-12-01 01:00:00", "prices": {"food_and_beverages": {"sugar::new": 99}}},
    ]
    assert tracked_products(days=90, snapshots=snaps) == {"sugar": ["new"]}
