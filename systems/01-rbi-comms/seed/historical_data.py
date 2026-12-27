"""
Real RBI MPC seed data — replaces the synthetic samples in sample_data.py.

Sources: parsed live from RBI's BS_PressReleaseDisplay.aspx pages and committed
as fixtures under tests/fixtures/html/. Each seed entry corresponds to one
real Governor's Statement (or Resolution) with full text, structured stance
extraction, and an mpc_decisions row.

For backfill before Feb 2026, the autonomous workflow (scripts/refresh_rbi.py)
catches new MPCs going forward; older meetings can be added by appending PRIDs
to PRIOR_MPC_PRIDS and re-running the seed.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path
from typing import Optional

from db import schema as _schema
from db.store import ChunkStore, CommunicationStore, MemberViewStore, MPCDecisionStore
from engine.chunker import chunk_document
from engine.minutes_extractor import analyze_minutes, meeting_date_from_title
from engine.mpc_extractor import extract_mpc_decision
from engine.stance_engine import analyze_communication
from scrapers.rbi_resolution import extract_press_release

log = logging.getLogger(__name__)

FIXTURE_DIR = Path(__file__).parent.parent / "tests" / "fixtures" / "html"
UPDATES_PATH = Path(__file__).parent.parent / "data" / "rbi_communications.json"

# Bump when the extractors or the seeding logic change in a way that alters
# what lands in the database. needs_seed() compares this (plus the sidecar's
# size and mtime) with what the database was last built from, so an existing
# local rbi_comms.db is rebuilt instead of serving stale decisions.
SEED_VERSION = "2026-12-27.2"

# Each seed entry:
#   - prid: RBI's internal Press Release ID
#   - fixture: path of locally-committed HTML fixture (so seed works offline)
#   - kind: 'mpc_statement' (Governor's Statement) | 'mpc_minutes' | 'speech'
#   - meeting_key: human-readable label for the MPC cycle
SEED_DOCUMENTS = [
    # Governor's Statements (one per MPC meeting)
    {"prid": 60605, "fixture": "governor_statement_2025_06_06.html",
     "kind": "mpc_statement", "meeting_key": "Jun-2025", "speaker": "Governor"},
    {"prid": 60958, "fixture": "governor_statement_2025_08_06.html",
     "kind": "mpc_statement", "meeting_key": "Aug-2025", "speaker": "Governor"},
    {"prid": 61333, "fixture": "governor_statement_2025_10_01.html",
     "kind": "mpc_statement", "meeting_key": "Oct-2025", "speaker": "Governor"},
    {"prid": 61750, "fixture": "governor_statement_2025_12_05.html",
     "kind": "mpc_statement", "meeting_key": "Dec-2025", "speaker": "Governor"},
    {"prid": 62170, "fixture": "governor_statement_2026_02_06.html",
     "kind": "mpc_statement", "meeting_key": "Feb-2026", "speaker": "Governor"},
    {"prid": 62515, "fixture": "governor_statement_2026_04_08.html",
     "kind": "mpc_statement", "meeting_key": "Apr-2026", "speaker": "Governor"},
    # Minutes (one per MPC meeting, released ~14 days after the statement)
    {"prid": 60686, "fixture": "mpc_minutes_2025_06_20.html",
     "kind": "mpc_minutes", "meeting_key": "Jun-2025"},
    {"prid": 61056, "fixture": "mpc_minutes_2025_08_20.html",
     "kind": "mpc_minutes", "meeting_key": "Aug-2025"},
    {"prid": 61433, "fixture": "mpc_minutes_2025_10_15.html",
     "kind": "mpc_minutes", "meeting_key": "Oct-2025"},
    {"prid": 61856, "fixture": "mpc_minutes_2025_12_19.html",
     "kind": "mpc_minutes", "meeting_key": "Dec-2025"},
    {"prid": 62261, "fixture": "mpc_minutes_2026_02_20.html",
     "kind": "mpc_minutes", "meeting_key": "Feb-2026"},
    {"prid": 62599, "fixture": "mpc_minutes_2026_04_22.html",
     "kind": "mpc_minutes", "meeting_key": "Apr-2026"},
]


def _load_fixture(name: str) -> str:
    path = FIXTURE_DIR / name
    return path.read_text()


def _document_type(kind: str) -> str:
    return {
        "mpc_statement":    "MPC Statement",
        "mpc_minutes":      "MPC Minutes",
        "press_conference": "Press Conference",
        "speech":           "Speech",
    }.get(kind, "Other")


_MONTH_ABBR = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
               "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def _meeting_key(date: str | None) -> str | None:
    """'2026-04-08' → 'Apr-2026'. One label per MPC cycle, shared by the
    Statement and the Minutes of the same meeting."""
    if not date or len(date) < 7:
        return None
    try:
        return f"{_MONTH_ABBR[int(date[5:7]) - 1]}-{date[:4]}"
    except (ValueError, IndexError):
        return None


def _summary(full_text: str, fallback: str = "") -> str:
    """First substantive paragraph. The opening line of a Governor's Statement
    is a greeting ("Good morning and Namaskar."), which made a useless card."""
    for para in full_text.split("\n\n"):
        para = para.strip()
        if len(para) >= 160:
            return para[:300]
    return fallback or full_text[:300]


def _persist(
    *,
    doc_id: str,
    kind: str,
    document_type: str,
    published_at: str,
    title: str,
    url: str,
    summary: str,
    full_text: str,
    speaker: Optional[str] = None,
) -> Optional[dict]:
    """
    Store one document, index it for search and — for a Statement — derive its
    mpc_decisions row. Returns the Minutes record to analyse in the second
    pass, or None for every other kind.

    Stance signals and the decision are derived from the text here rather
    than read from a stored copy: the JSON sidecar keeps what the extractors
    produced on the day a document was ingested, so every later extractor fix
    would otherwise never reach the documents already in the corpus.
    """
    signal = analyze_communication(full_text)
    is_minutes = document_type == "MPC Minutes"
    meeting_date = (
        (meeting_date_from_title(title) if is_minutes else None) or published_at
    )

    CommunicationStore().upsert({
        "doc_id":        doc_id,
        "series_key":    f"mpc:{kind}",
        "meeting_key":   _meeting_key(meeting_date),
        "published_at":  published_at,
        "document_type": document_type,
        "title":         title,
        "speaker":       speaker if speaker is not None else (
            None if is_minutes else "Governor"
        ),
        "url":           url,
        "source":        "RBI",
        "summary":       _summary(full_text, summary),
        "full_text":     full_text,
        **signal.to_record(),
    })

    # Chunk the full text and index for FTS5 retrieval (powers Query mode).
    ChunkStore().insert_chunks(chunk_document(doc_id, full_text, max_chars=1400))

    if document_type == "MPC Statement":
        decision = extract_mpc_decision(full_text, publication_date=published_at)
        if decision.get("repo_rate") is not None:
            MPCDecisionStore().upsert({**decision, "doc_id": doc_id})

    if is_minutes:
        return {
            "doc_id": doc_id, "title": title,
            "published_at": published_at, "full_text": full_text,
        }
    return None


def _seed_one(entry: dict) -> tuple[bool, str]:
    """Parse one fixture and persist it. Returns (success, reason)."""
    html = _load_fixture(entry["fixture"])
    parsed = extract_press_release(html)
    if not parsed:
        return False, f"parse failed for {entry['fixture']}"

    doc_id = f"rbi-pr-{entry['prid']}"
    minutes = _persist(
        doc_id=doc_id,
        kind=entry["kind"],
        document_type=_document_type(entry["kind"]),
        published_at=parsed["publication_date"],
        title=parsed["title"],
        url=f"https://www.rbi.org.in/Scripts/BS_PressReleaseDisplay.aspx?prid={entry['prid']}",
        summary=(parsed["paragraphs"][0][:300] if parsed["paragraphs"] else ""),
        full_text=parsed["full_text"],
        speaker=entry.get("speaker"),
    )
    if minutes:
        _seed_minutes(minutes)
    return True, doc_id


def _seed_from_json_sidecar() -> int:
    """
    Merge any docs from data/rbi_communications.json (written by the
    autonomous refresh workflow) into the store. Returns count seeded.
    """
    if not UPDATES_PATH.exists():
        return 0
    try:
        data = json.loads(UPDATES_PATH.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        log.warning(f"JSON sidecar unreadable: {exc}")
        return 0

    documents = data.get("documents") or []
    count = 0

    # First pass — every document, with Statements writing mpc_decisions.
    # Minutes are analysed in a second pass so each one can be reconciled
    # with the decision row its meeting's Statement has already written.
    minutes_to_process: list[dict] = []
    for d in documents:
        if not all(k in d for k in ("doc_id", "published_at", "title", "full_text", "url")):
            continue
        kind = d.get("kind") or "mpc_statement"
        minutes = _persist(
            doc_id=d["doc_id"],
            kind=kind,
            document_type=d.get("document_type") or _document_type(kind),
            published_at=d["published_at"],
            title=d["title"],
            url=d["url"],
            summary=d.get("summary", ""),
            full_text=d["full_text"],
            speaker=d.get("speaker"),
        )
        if minutes:
            minutes_to_process.append(minutes)
        count += 1

    # Second pass — per-member analysis on every Minutes document. Without
    # this, the historical corpus (Oct 2016 – early 2025 Minutes that live
    # in the JSON sidecar rather than the bundled fixtures) is invisible to
    # the per-member view, the cross-meeting stance heatmap, and the dissent
    # tracker.
    for d in minutes_to_process:
        try:
            _seed_minutes(d)
        except Exception as exc:  # never block boot on one bad document
            log.warning(f"Minutes analysis failed for {d.get('doc_id')}: {exc}")

    return count


def _seed_minutes(minutes_doc: dict) -> None:
    """
    Per-member analysis for one Minutes document, plus reconciliation of the
    meeting's mpc_decisions row with the vote table.

    The vote table in the Minutes is the authoritative record of the rate
    vote. Statements often do not state the split at all ("the MPC voted to
    increase the policy repo rate by 50 basis points"), so once the Minutes
    are in, their count and the names of the dissenters replace whatever the
    Statement yielded. For meetings with no Statement in the corpus (2016 to
    mid-2020, when RBI published a Resolution instead), the decision row is
    built from the Resolution text that the Minutes reproduce.
    """
    decisions_store = MPCDecisionStore()
    meeting_date = _resolve_minutes_meeting_date(minutes_doc, decisions_store)
    analysis = analyze_minutes(minutes_doc["full_text"], meeting_date)
    if not analysis.members:
        return

    MemberViewStore().upsert_many(meeting_date, [
        {
            "member_name":       m.name,
            "honorific":         m.honorific,
            "vote":              m.vote,
            "stance_label":      m.stance_label,
            "stance_score":      m.stance_score,
            "inflation_label":   m.inflation_label,
            "growth_label":      m.growth_label,
            "statement_excerpt": m.statement[:1500],
        }
        for m in analysis.members
    ])

    decision = decisions_store.get(meeting_date)
    if decision is None:
        # Only the Resolution section (everything before the vote table) is
        # the committee's voice; the member statements that follow argue for
        # other stances and would mislead the stance extractor.
        text = minutes_doc["full_text"]
        cut = text.find("Voting on the Resolution")
        derived = extract_mpc_decision(
            text[:cut] if cut > 0 else text, publication_date=meeting_date
        )
        if derived.get("repo_rate") is None:
            return
        decision = {**derived, "doc_id": minutes_doc["doc_id"]}

    votes = [m.vote for m in analysis.members]
    if len(votes) >= 4 and all(v in ("Yes", "No") for v in votes):
        decision["vote_for"] = votes.count("Yes")
        decision["vote_against"] = votes.count("No")
        decision["dissenting_members"] = json.dumps(analysis.dissenting_members)
    decisions_store.upsert(decision)


def _resolve_minutes_meeting_date(
    minutes_doc: dict, decisions_store: "MPCDecisionStore"
) -> str:
    """
    Map a Minutes document to the underlying MPC meeting_date.

    The title states the meeting dates ("Minutes of the Monetary Policy
    Committee Meeting, September 28 to 30, 2022"), and the final day is the
    decision date the Statement is published on — so the title gives an exact
    join key. Matching on calendar month instead (the previous approach) left
    the Sep 2022 Minutes, published on 14 October, attached to no meeting.

    Falls back to a Statement in the Minutes' publication month, then to the
    publication date itself, when the title carries no date.
    """
    from_title = meeting_date_from_title(minutes_doc.get("title") or "")
    if from_title:
        return from_title
    pub = minutes_doc.get("published_at") or ""
    year_month = pub[:7]
    if not year_month:
        return pub or ""
    for row in decisions_store.get_history(limit=200):
        md = row.get("meeting_date") or ""
        if md.startswith(year_month):
            return md
    return pub


# ─── Boot-time freshness ─────────────────────────────────────────────────────

def _fingerprint() -> str:
    """What the database should have been built from."""
    try:
        st = UPDATES_PATH.stat()
        sidecar = f"{st.st_size}:{st.st_mtime_ns}"
    except OSError:
        sidecar = "absent"
    return f"{SEED_VERSION}|{sidecar}"


def needs_seed() -> bool:
    """
    True when the database is empty or was built from an older sidecar or an
    older version of the extractors. Cheap enough to call on every rerun.
    """
    try:
        conn = sqlite3.connect(_schema.DB_PATH)
        try:
            row = conn.execute(
                "SELECT value FROM seed_meta WHERE key = 'fingerprint'"
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return True
    return row is None or row[0] != _fingerprint()


def _reset_derived_tables() -> None:
    """mpc_decisions and mpc_member_views are derived entirely from document
    text, so a re-seed rebuilds them from scratch. That drops rows keyed on a
    meeting date that an earlier version of the seeder got wrong."""
    conn = sqlite3.connect(_schema.DB_PATH)
    try:
        conn.execute("DELETE FROM mpc_member_views")
        conn.execute("DELETE FROM mpc_decisions")
        conn.commit()
    finally:
        conn.close()


def _record_fingerprint() -> None:
    conn = sqlite3.connect(_schema.DB_PATH)
    try:
        conn.execute(
            "INSERT INTO seed_meta (key, value) VALUES ('fingerprint', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (_fingerprint(),),
        )
        conn.commit()
    finally:
        conn.close()


def seed() -> None:
    """
    Idempotent boot-time seeder. Order: bundled fixtures first (frozen
    historical baseline), then JSON sidecar (autonomous additions). Sidecar
    entries with the same doc_id override fixture entries.
    """
    _reset_derived_tables()
    log.info("Seeding RBI communications from fixtures...")
    for entry in SEED_DOCUMENTS:
        ok, info = _seed_one(entry)
        marker = "✓" if ok else "✗"
        log.info(f"  {marker} {entry['meeting_key']} ({entry['kind']}): {info}")

    json_count = _seed_from_json_sidecar()
    if json_count:
        log.info(f"Merged {json_count} record(s) from JSON sidecar")
    _record_fingerprint()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    seed()
