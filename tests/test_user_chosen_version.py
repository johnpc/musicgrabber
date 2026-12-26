"""A version picked by hand is not second-guessed by the watched title check.

Choose version used to queue the chosen copy, download it, and then bin it for
not matching the playlist's spelling of the title, which is exactly what the
human had just looked at and decided not to care about.
"""

import os
import queue
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import constants, db
from core.utils import hash_track
from downloads.checks import _watched_track_matches_expected
from downloads.watched import _mark_watched_track_downloaded


EXPECTED = ("Travis Scott, Grand Theft Auto VI", "Burn This Shit Down (from GTAVI: The Album)")


@pytest.fixture
def fresh_db(monkeypatch, tmp_path):
    monkeypatch.setenv("MUSIC_DIR", str(tmp_path / "music"))
    monkeypatch.setattr(constants, "DB_PATH", tmp_path / "chosen.db")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "chosen.db")
    monkeypatch.setattr(db, "_DB_POOL_SIZE", 4)
    monkeypatch.setattr(db, "_db_pool", queue.LifoQueue(maxsize=4))
    monkeypatch.setattr(db, "_db_pool_created", 0)
    monkeypatch.setattr(db, "_db_pool_lock", threading.Lock())
    db.init_db()
    with db.db_conn() as conn:
        conn.execute(
            """INSERT INTO watched_playlists (id, name, url, platform, make_m3u, user_id)
               VALUES ('pl-1', 'Road Trip', 'https://example.test/pl', 'spotify', 0, 'alice')"""
        )
        conn.commit()
    return db


def _seed(database, *, user_chosen, artist, title="Happy Xmas (War Is Over)"):
    with database.db_conn() as conn:
        conn.execute(
            """INSERT INTO watched_playlist_tracks (playlist_id, track_hash, artist, title, job_id)
               VALUES ('pl-1', ?, 'John Lennon, Yoko Ono', 'Happy Xmas (War Is Over) - Remastered 2010', 'job-1')""",
            (hash_track("John Lennon, Yoko Ono", "Happy Xmas (War Is Over) - Remastered 2010"),),
        )
        conn.execute(
            """INSERT INTO jobs (id, artist, title, status, user_id, user_chosen)
               VALUES ('job-1', ?, ?, 'completed', 'alice', ?)""",
            (artist, title, user_chosen),
        )
        conn.commit()


def _state(database):
    with database.db_conn() as conn:
        job = conn.execute("SELECT status FROM jobs WHERE id = 'job-1'").fetchone()[0]
        done = conn.execute("SELECT downloaded_at FROM watched_playlist_tracks").fetchone()[0]
    return job, done


DIFFERENT_CREDIT = "John & Yoko & The Plastic Ono Band & The Harlem Community Choir"


def test_an_automatic_pick_with_a_different_credit_is_still_refused(fresh_db):
    _seed(fresh_db, user_chosen=0, artist=DIFFERENT_CREDIT)

    assert _mark_watched_track_downloaded("job-1") is False
    job, done = _state(fresh_db)
    assert job == "completed_with_errors" and done is None


def test_a_hand_picked_version_is_accepted_as_it_is(fresh_db):
    _seed(fresh_db, user_chosen=1, artist=DIFFERENT_CREDIT)

    assert _mark_watched_track_downloaded("job-1") is True
    job, done = _state(fresh_db)
    assert job == "completed" and done


def test_a_colon_inside_brackets_does_not_eat_the_closing_bracket():
    """The colon rule ran first and left "(from gtavi" stuck on the title."""
    assert _watched_track_matches_expected(*EXPECTED, "Travis Scott", "Burn This Shit Down")
    # The colon form outside brackets still goes, as it always did.
    assert _watched_track_matches_expected(
        "Ghost", "This Land: Theme from Borderlands 4", "Ghost", "This Land (Theme from Borderlands 4)"
    )


def test_choose_version_flags_its_job_and_retry_does_not(fresh_db):
    from routes import rescue
    with fresh_db.db_conn() as conn:
        conn.execute(
            """INSERT INTO acquisition_targets (id, user_id, owner_type, owner_key, artist, title)
               VALUES ('t-1', 'alice', 'watched_playlist', 'pl-1:x', 'Travis Scott', 'Burn This Shit Down')"""
        )
        conn.execute(
            """INSERT INTO jobs (id, artist, title, status, source, user_id, acquisition_target_id)
               VALUES ('first-try', 'Travis Scott', 'Burn This Shit Down', 'failed', 'youtube', 'alice', 't-1')"""
        )
        conn.commit()
    job, destination = rescue._rescue_context("first-try", "alice", False)

    retried, _ = rescue._create_rescue_job(job, destination)
    with fresh_db.db_conn() as conn:
        conn.execute("UPDATE jobs SET status = 'failed' WHERE id = ?", (retried,))
        conn.commit()
    chosen, _ = rescue._create_rescue_job(job, destination, {"source": "youtube", "video_id": "abc"})

    with fresh_db.db_conn() as conn:
        flags = dict(conn.execute("SELECT id, user_chosen FROM jobs WHERE id IN (?, ?)", (retried, chosen)))
    assert flags == {retried: 0, chosen: 1}
