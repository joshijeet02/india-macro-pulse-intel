"""
End-to-end checks on what the seeder puts in mpc_decisions.

These pin the facts an analyst would check first: the rate path, the vote
split and who dissented. All of them are stated in the committed corpus; each
one was wrong or blank before the Dec 2026 audit.
"""
import json

import pytest


@pytest.fixture(scope="module")
def seeded(tmp_path_factory):
    db_path = tmp_path_factory.mktemp("seed") / "rbi.db"
    mp = pytest.MonkeyPatch()
    mp.setattr("db.schema.DB_PATH", db_path)
    mp.setattr("db.store.DB_PATH", db_path, raising=False)
    from db.schema import init_db
    from seed.historical_data import seed
    init_db()
    seed()
    from db.store import MPCDecisionStore
    rows = {d["meeting_date"]: d for d in MPCDecisionStore().get_history(limit=500)}
    yield rows
    mp.undo()


@pytest.mark.parametrize("date,rate,bps,vote,stance,dissent", [
    ("2019-08-07", 5.40, -35, (4, 2), "accommodative", ["Chetan Ghate", "Pami Dua"]),
    ("2020-05-22", 4.00, -40, (5, 1), "accommodative", ["Chetan Ghate"]),
    ("2022-09-30", 5.90, 50, (5, 1), "withdrawal_of_accommodation", ["Ashima Goyal"]),
    ("2023-02-08", 6.50, 25, (4, 2), "withdrawal_of_accommodation",
     ["Ashima Goyal", "Jayanth R. Varma"]),
    ("2024-12-06", 6.50, 0, (4, 2), "neutral", ["Nagesh Kumar", "Ram Singh"]),
    ("2025-04-09", 6.00, -25, (6, 0), "accommodative", []),
    ("2025-06-06", 5.50, -50, (5, 1), "neutral", ["Saugata Bhattacharya"]),
])
def test_decision_facts(seeded, date, rate, bps, vote, stance, dissent):
    d = seeded[date]
    assert d["repo_rate"] == pytest.approx(rate)
    assert d["repo_rate_change_bps"] == bps
    assert (d["vote_for"], d["vote_against"]) == vote
    assert d["stance_label"] == stance
    assert json.loads(d["dissenting_members"]) == dissent


def test_every_meeting_has_a_vote_split(seeded):
    """The newest meeting may legitimately lack one until its Minutes are out."""
    missing = [m for m, d in sorted(seeded.items())[:-1] if d["vote_for"] is None]
    assert not missing, f"no vote split for {missing}"


def test_rate_path_is_continuous(seeded):
    """Each meeting's rate equals the previous rate plus the stated change."""
    rows = [seeded[k] for k in sorted(seeded)]
    for prev, cur in zip(rows, rows[1:]):
        expected = prev["repo_rate"] + cur["repo_rate_change_bps"] / 100
        assert cur["repo_rate"] == pytest.approx(expected, abs=0.011), cur["meeting_date"]


def test_projections_populated_for_recent_statements(seeded):
    recent = [d for m, d in seeded.items() if m >= "2022-06"]
    with_cpi = [d for d in recent if d["cpi_projection_curr_value"] is not None]
    assert len(with_cpi) >= len(recent) - 1


def test_member_rows_join_to_a_decision(seeded):
    from db.store import MemberViewStore
    orphans = {
        r["meeting_date"] for r in MemberViewStore().heatmap_data()
    } - set(seeded)
    assert not orphans, f"Minutes attached to no meeting: {sorted(orphans)}"


def test_needs_seed_tracks_the_fingerprint(seeded, monkeypatch):
    from seed import historical_data as hd
    assert hd.needs_seed() is False
    monkeypatch.setattr(hd, "SEED_VERSION", "something-newer")
    assert hd.needs_seed() is True
