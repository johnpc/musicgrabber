"""Force Download on the Stats tab's Watch Mismatches must actually re-queue the track.

For six months it reset the job, deleted the log entry, then fell over asking a
sqlite3.Row for .get(), so nothing ever downloaded and the evidence was gone.
"""

import os
import queue
import sys
import threading
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import db
from core import constants
from core.utils import hash_track
from routes import stats


@pytest.fixture
def fresh_db(monkeypatch, tmp_path):
    monkeypatch.setenv("MUSIC_DIR", str(tmp_path / "music"))
    monkeypatch.setattr(constants, "DB_PATH", tmp_path / "mismatch-accept.db")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "mismatch-accept.db")
    monkeypatch.setattr(db, "_DB_POOL_SIZE", 4)
    monkeypatch.setattr(db, "_db_pool", queue.LifoQueue(maxsize=4))
    monkeypatch.setattr(db, "_db_pool_created", 0)
    monkeypatch.setattr(db, "_db_pool_lock", threading.Lock())
    db.init_db()
    return db


@pytest.fixture
def spawned(monkeypatch):
    calls = []
    monkeypatch.setattr(stats, "spawn_daemon_thread", lambda fn, *a, **kw: calls.append((fn, a, kw)))
    monkeypatch.setattr(stats, "search_all", lambda *a, **kw: (
        [{"video_id": "first-try", "source_url": None},
         {"video_id": "second-go", "source_url": "https://example.test/second-go"}], {}))
    return calls


ADMIN = SimpleNamespace(state=SimpleNamespace(user_id="admin", is_admin=True))


def _seed(database, with_job=True):
    """A watched playlist routed to the Playlists folder, and one logged mismatch."""
    with database.db_conn() as conn:
        conn.execute(
            """INSERT INTO watched_playlists (id, name, url, platform, use_playlists_dir, user_id)
               VALUES ('pl-1', 'Road Trip', 'https://example.test/pl', 'spotify', 1, 'alice')"""
        )
        conn.execute(
            """INSERT INTO watched_playlist_tracks (playlist_id, track_hash, artist, title, job_id)
               VALUES ('pl-1', ?, 'The Testers', 'Right Song', 'job-1')""",
            (hash_track("The Testers", "Right Song"),),
        )
        if with_job:
            conn.execute(
                """INSERT INTO jobs (id, artist, title, status, source, video_id, user_id)
                   VALUES ('job-1', 'Testers, The', 'Right Song (Remastered)',
                           'completed_with_errors', 'youtube', 'first-try', 'alice')"""
            )
        conn.commit()
    database.log_match_mismatch(
        job_id="job-1", playlist_id="pl-1",
        expected_artist="The Testers", expected_title="Right Song",
        actual_artist="Testers, The", actual_title="Right Song (Remastered)",
        exp_normalised="testers - right song", got_normalised="testers the - right song remastered",
    )
    with database.db_conn() as conn:
        return conn.execute("SELECT id FROM watched_match_mismatches").fetchone()[0]


def test_force_download_requeues_into_the_playlist_folder(fresh_db, spawned):
    mismatch_id = _seed(fresh_db)

    result = stats.accept_mismatch(mismatch_id, ADMIN)

    assert result == {"status": "queued", "job_id": "job-1"}
    assert len(spawned) == 1
    fn, args, kwargs = spawned[0]
    assert fn is stats.process_download
    assert args[:2] == ("job-1", "second-go"), "the copy that already failed is not tried again"
    assert kwargs["playlist_name"] == "Road Trip" and kwargs["use_playlists_dir"] is True
    assert kwargs["user_id"] == "alice", "downloads as the job's owner, not the admin who clicked"
    with fresh_db.db_conn() as conn:
        job = conn.execute("SELECT status, skip_mismatch_check FROM jobs WHERE id = 'job-1'").fetchone()
        left = conn.execute("SELECT COUNT(*) FROM watched_match_mismatches").fetchone()[0]
    assert tuple(job) == ("queued", 1)
    assert left == 0


def test_force_download_recreates_a_job_that_was_cleared_from_the_queue(fresh_db, spawned):
    mismatch_id = _seed(fresh_db, with_job=False)

    result = stats.accept_mismatch(mismatch_id, ADMIN)

    new_id = result["job_id"]
    assert new_id != "job-1"
    assert len(spawned) == 1 and spawned[0][1][0] == new_id
    with fresh_db.db_conn() as conn:
        job = conn.execute(
            "SELECT artist, title, status, skip_mismatch_check FROM jobs WHERE id = ?", (new_id,)
        ).fetchone()
        linked = conn.execute(
            "SELECT job_id FROM watched_playlist_tracks WHERE playlist_id = 'pl-1'"
        ).fetchone()[0]
    assert tuple(job) == ("The Testers", "Right Song", "queued", 1)
    assert linked == new_id


def test_a_failed_hand_off_keeps_the_mismatch_to_try_again(fresh_db, monkeypatch):
    mismatch_id = _seed(fresh_db)
    monkeypatch.setattr(stats, "search_all", lambda *a, **kw: ([], {}))

    def boom(*args, **kwargs):
        raise RuntimeError("no threads today")

    monkeypatch.setattr(stats, "spawn_daemon_thread", boom)

    with pytest.raises(RuntimeError):
        stats.accept_mismatch(mismatch_id, ADMIN)

    with fresh_db.db_conn() as conn:
        left = conn.execute("SELECT COUNT(*) FROM watched_match_mismatches").fetchone()[0]
    assert left == 1
