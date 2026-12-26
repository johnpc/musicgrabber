"""Stopping a job, and a watched track, that will not take no for an answer.

A Reddit report: one watched-playlist track failed for 17 cycles, each refresh
fetching it again in another format, with no way to cancel it or tell it to go
away. Covers the per-job Cancel, Ignore on the watched track behind it, the
cycle cap on refreshes, and the D.C. versus DC mismatch that started it all.

Real schema on a throwaway database; nothing is searched or downloaded.
"""

import os
import queue
import sys
import threading
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import db
from core.constants import MAX_AUTO_ACQUISITION_CYCLES
from downloads.checks import _watched_track_matches_expected
from downloads.jobs import _update_job
from ingest import job_control
from routes import jobs as job_routes
from routes import watched_playlists as playlist_routes

ALICE = SimpleNamespace(state=SimpleNamespace(user_id="alice", is_admin=False))
BOB = SimpleNamespace(state=SimpleNamespace(user_id="bob", is_admin=False))


@pytest.fixture
def fresh_db(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "cancel_ignore.db")
    monkeypatch.setattr(db, "_DB_POOL_SIZE", 4)
    monkeypatch.setattr(db, "_db_pool", queue.LifoQueue(maxsize=4))
    monkeypatch.setattr(db, "_db_pool_created", 0)
    monkeypatch.setattr(db, "_db_pool_lock", threading.Lock())
    db.init_db()
    return db


def _hash(artist, title):
    from core.utils import hash_track
    return hash_track(artist, title)


def _seed_watched(job_status="failed", cycles=1, title="Japan", link_job=True):
    """One watched playlist, one track, its acquisition target and latest job."""
    track_hash = _hash("Fontaines DC", title)
    with db.db_conn() as conn:
        conn.execute(
            """INSERT OR IGNORE INTO watched_playlists (id, url, name, platform, make_m3u, user_id)
               VALUES ('pl1', 'https://example.test/pl', 'Mix', 'spotify', 0, 'alice')"""
        )
        conn.execute(
            """INSERT INTO acquisition_targets
               (id, user_id, owner_type, owner_key, artist, title, cycle_count, status)
               VALUES (?, 'alice', 'watched_playlist', ?, 'Fontaines DC', ?, ?, 'processing')""",
            (f"t-{title}", f"pl1:{track_hash}", title, cycles),
        )
        conn.execute(
            """INSERT INTO jobs (id, artist, title, status, user_id, acquisition_target_id, acquisition_cycle)
               VALUES (?, 'Fontaines DC', ?, ?, 'alice', ?, ?)""",
            (f"j-{title}", title, job_status, f"t-{title}", cycles),
        )
        conn.execute(
            """INSERT INTO acquisition_attempts (target_id, cycle_number, job_id, sequence, source)
               VALUES (?, ?, ?, 1, 'youtube')""",
            (f"t-{title}", cycles, f"j-{title}"),
        )
        conn.execute(
            """INSERT INTO watched_playlist_tracks (playlist_id, track_hash, artist, title, job_id)
               VALUES ('pl1', ?, 'Fontaines DC', ?, ?)""",
            (track_hash, title, f"j-{title}" if link_job else None),
        )
        conn.commit()
    return track_hash


def _one(sql, params=()):
    with db.db_conn() as conn:
        return conn.execute(sql, params).fetchone()


def _refresh(monkeypatch, titles):
    """Run a real refresh against a fake upstream; return what it queued."""
    from ingest import watched_playlists as wp

    queued = []
    monkeypatch.setattr(wp, "fetch_playlist_tracks",
                        lambda *a, **kw: ([("Fontaines DC", t) for t in titles], "Mix", None))
    monkeypatch.setattr(wp, "start_bulk_import_for_tracks",
                        lambda tracks, *a, **kw: queued.extend(tracks) or "import01")
    monkeypatch.setattr(wp, "_resolve_unresolved_watched_track", lambda *a, **kw: (False, None, "", ""))
    monkeypatch.setattr(wp, "_tag_track_comment", lambda *a, **kw: None)
    wp.refresh_watched_playlist("pl1")
    return [title for _, title in queued]


# The mismatch that kept the loop going

def test_dotted_initials_match_their_undotted_spelling():
    assert _watched_track_matches_expected("Fontaines DC", "Japan", "Fontaines D.C.", "Japan")
    assert _watched_track_matches_expected("REM", "Drive", "R.E.M.", "Drive")


def test_decimal_numbers_are_not_mistaken_for_initials():
    assert not _watched_track_matches_expected("Artist", "Song 1.5", "Artist", "Song 15")


# Cancel

def test_cancel_stops_a_queued_job_and_closes_its_ledger(fresh_db):
    _seed_watched(job_status="queued")

    assert job_routes.cancel_single_job("j-Japan", ALICE) == {"job_id": "j-Japan", "status": "cancelled"}

    assert _one("SELECT status FROM jobs WHERE id = 'j-Japan'")[0] == "cancelled"
    assert _one("SELECT status FROM acquisition_attempts WHERE job_id = 'j-Japan'")[0] == "cancelled"
    assert _one("SELECT status FROM acquisition_targets WHERE id = 't-Japan'")[0] == "cancelled"


def test_a_finished_job_cannot_be_cancelled(fresh_db):
    _seed_watched(job_status="failed")

    with pytest.raises(HTTPException) as err:
        job_routes.cancel_single_job("j-Japan", ALICE)

    assert err.value.status_code == 409


def test_nobody_cancels_somebody_elses_job(fresh_db):
    _seed_watched(job_status="queued")

    with pytest.raises(HTTPException) as err:
        job_routes.cancel_single_job("j-Japan", BOB)

    assert err.value.status_code == 404
    assert _one("SELECT status FROM jobs WHERE id = 'j-Japan'")[0] == "queued"


def test_a_worker_cannot_revive_a_cancelled_job(fresh_db):
    """Failed after cancel would send the acquisition loop on to the next source."""
    _seed_watched(job_status="downloading")
    job_routes.cancel_single_job("j-Japan", ALICE)

    _update_job("j-Japan", status="failed", error="yt-dlp fell over")
    _update_job("j-Japan", status="queued", source="zarz")
    assert _one("SELECT status, error FROM jobs WHERE id = 'j-Japan'") == ("cancelled", "Cancelled by you")

    # Bytes that were already landing may still land, and say so.
    _update_job("j-Japan", status="completed")
    assert _one("SELECT status FROM jobs WHERE id = 'j-Japan'")[0] == "completed"


# Ignore

def test_ignore_from_the_job_card_stops_refreshes_requeueing_it(fresh_db, monkeypatch):
    _seed_watched(job_status="failed")
    assert _refresh(monkeypatch, ["Japan"]) == ["Japan"]

    result = job_routes.ignore_job_track("j-Japan", ALICE)

    assert result["ignored"] is True
    assert _refresh(monkeypatch, ["Japan"]) == []


def test_ignore_still_works_after_clear_queue_unlinked_the_job(fresh_db, monkeypatch):
    """The acquisition target outlives the track's job_id."""
    track_hash = _seed_watched(job_status="failed", link_job=False)

    job_routes.ignore_job_track("j-Japan", ALICE)

    assert _one(
        "SELECT ignored_at IS NOT NULL FROM watched_playlist_tracks WHERE track_hash = ?",
        (track_hash,),
    )[0] == 1


def test_ignoring_a_track_cancels_its_running_job(fresh_db):
    track_hash = _seed_watched(job_status="downloading")

    playlist_routes.ignore_watched_playlist_track("pl1", track_hash, ALICE)

    assert _one("SELECT status FROM jobs WHERE id = 'j-Japan'")[0] == "cancelled"


def test_unignore_lets_refreshes_have_another_go(fresh_db, monkeypatch):
    track_hash = _seed_watched(job_status="failed")
    playlist_routes.ignore_watched_playlist_track("pl1", track_hash, ALICE)
    assert _refresh(monkeypatch, ["Japan"]) == []

    playlist_routes.unignore_watched_playlist_track("pl1", track_hash, ALICE)

    assert _refresh(monkeypatch, ["Japan"]) == ["Japan"]


def test_ignored_tracks_are_not_missing(fresh_db):
    track_hash = _seed_watched(job_status="failed")
    assert playlist_routes.get_missing_watched_tracks("pl1", ALICE)["count"] == 1

    playlist_routes.ignore_watched_playlist_track("pl1", track_hash, ALICE)

    assert playlist_routes.get_missing_watched_tracks("pl1", ALICE)["count"] == 0
    listing = playlist_routes.get_watched_playlist_tracks("pl1", ALICE)
    assert (listing["ignored"], listing["failed"]) == (1, 0)


def test_only_watched_tracks_can_be_ignored(fresh_db):
    with db.db_conn() as conn:
        conn.execute("INSERT INTO jobs (id, artist, title, status, user_id) VALUES ('solo', 'A', 'B', 'failed', 'alice')")
        conn.commit()

    with pytest.raises(HTTPException) as err:
        job_routes.ignore_job_track("solo", ALICE)

    assert err.value.status_code == 400


def test_the_queue_knows_which_cards_can_offer_ignore(fresh_db):
    _seed_watched(job_status="failed")
    with db.db_conn() as conn:
        conn.row_factory = db.sqlite3.Row
        rows = [dict(conn.execute("SELECT * FROM jobs WHERE id = 'j-Japan'").fetchone())]
        job_routes._attach_acquisition_summaries(conn, rows)

    assert rows[0]["watched_track"] is True
    assert rows[0]["watched_track_ignored"] is False


# The cycle cap

def test_refreshes_give_up_after_the_cycle_cap(fresh_db, monkeypatch):
    _seed_watched(job_status="failed", cycles=MAX_AUTO_ACQUISITION_CYCLES - 1, title="Japan")
    _seed_watched(job_status="failed", cycles=MAX_AUTO_ACQUISITION_CYCLES, title="Starburster")

    assert _refresh(monkeypatch, ["Japan", "Starburster"]) == ["Japan"]
    missing = playlist_routes.get_missing_watched_tracks("pl1", ALICE)["missing"]
    assert {t["title"]: t["gave_up"] for t in missing} == {"Japan": False, "Starburster": True}


def test_a_cleared_queue_does_not_reset_the_cap(fresh_db, monkeypatch):
    """Clear queue NULLs job_id; that used to look like 'never tried'."""
    _seed_watched(job_status="failed", cycles=MAX_AUTO_ACQUISITION_CYCLES, link_job=False)

    assert _refresh(monkeypatch, ["Japan"]) == []


def test_watched_artist_singles_can_be_ignored_and_found_again(fresh_db):
    from routes import watched_artists as artist_routes

    with db.db_conn() as conn:
        conn.execute("INSERT INTO watched_artists (id, name, mbid, from_date, user_id) VALUES ('ar1', 'Fontaines DC', 'mbid', '2000-01-01', 'alice')")
        conn.execute(
            "INSERT INTO watched_artist_tracks (artist_id, track_hash, artist, title) VALUES ('ar1', 'h1', 'Fontaines DC', 'Japan')"
        )
        conn.commit()

    artist_routes.ignore_watched_artist_track("ar1", "h1", ALICE)

    # Still listed, flagged, so the panel can offer Unignore once the Queue is cleared.
    missing = artist_routes.get_missing_artist_tracks("ar1", ALICE)["tracks"]
    assert [bool(t["ignored_at"]) for t in missing] == [True]
    artist_routes.unignore_watched_artist_track("ar1", "h1", ALICE)
    assert _one("SELECT ignored_at FROM watched_artist_tracks WHERE track_hash = 'h1'")[0] is None
