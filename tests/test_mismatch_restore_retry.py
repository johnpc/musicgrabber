"""Watch Mismatches: listen to the copy, then Restore it or Retry for another.

Replaces Force Download, which spent six months crashing, and which in any case
fetched a different copy and accepted it unheard. These run the real routes
against a real schema in a temp directory, with the downloading stubbed out.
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
from core import settings
from core.utils import hash_track
from routes import jobs as jobs_routes
from routes import stats
from routes import trash as trash_routes


ADMIN = SimpleNamespace(state=SimpleNamespace(user_id="admin", is_admin=True))
ALICE = SimpleNamespace(state=SimpleNamespace(user_id="alice", is_admin=False))


@pytest.fixture
def fresh_db(monkeypatch, tmp_path):
    monkeypatch.setenv("MUSIC_DIR", str(tmp_path / "music"))
    monkeypatch.setattr(constants, "DB_PATH", tmp_path / "mismatch.db")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "mismatch.db")
    monkeypatch.setattr(db, "_DB_POOL_SIZE", 4)
    monkeypatch.setattr(db, "_db_pool", queue.LifoQueue(maxsize=4))
    monkeypatch.setattr(db, "_db_pool_created", 0)
    monkeypatch.setattr(db, "_db_pool_lock", threading.Lock())
    monkeypatch.setattr(settings, "TRASH_ROOT", tmp_path / "trash")
    db.init_db()
    with db.db_conn() as conn:
        conn.execute(
            """INSERT INTO watched_playlists (id, name, url, platform, make_m3u, user_id)
               VALUES ('pl-1', 'Road Trip', 'https://example.test/pl', 'spotify', 0, 'alice')"""
        )
        conn.commit()
    return db


@pytest.fixture
def retries(monkeypatch):
    """Stand in for the ordinary Retry; its own behaviour is tested separately below."""
    calls = []

    def fake_requeue(job_id, user_id):
        calls.append(job_id)
        return {"job_id": job_id, "status": "queued"}

    monkeypatch.setattr(stats, "requeue_job", fake_requeue)
    return calls


def _library_path(tmp_path, name):
    return tmp_path / "music" / "Playlists" / "Road Trip" / f"{name}.flac"


def _seed(database, tmp_path, job_id, title, *, status, where):
    """One watched track, its job, a logged mismatch, and the copy wherever `where` says."""
    path = _library_path(tmp_path, title)
    if where == "library":
        target = path
    elif where == "trash":
        target = settings.get_trash_dir("alice") / path.relative_to(tmp_path / "music")
    else:
        target = None
    if target is not None:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"fLaC not really")
    with database.db_conn() as conn:
        conn.execute(
            """INSERT INTO watched_playlist_tracks (playlist_id, track_hash, artist, title, job_id)
               VALUES ('pl-1', ?, 'The Testers', ?, ?)""",
            (hash_track("The Testers", title), title, job_id),
        )
        if status is not None:
            conn.execute(
                """INSERT INTO jobs (id, artist, title, status, error, final_path, source, video_id, user_id)
                   VALUES (?, 'Testers, The', ?, ?, 'Watched track mismatch: expected this, got that',
                           ?, 'youtube', 'first-try', 'alice')""",
                (job_id, f"{title} (Live)", status, str(path)),
            )
        conn.commit()
    database.log_match_mismatch(
        job_id=job_id, playlist_id="pl-1",
        expected_artist="The Testers", expected_title=title,
        actual_artist="Testers, The", actual_title=f"{title} (Live)",
        exp_normalised="a", got_normalised="b",
    )
    with database.db_conn() as conn:
        mismatch_id = conn.execute(
            "SELECT id FROM watched_match_mismatches WHERE job_id = ?", (job_id,)
        ).fetchone()[0]
    return mismatch_id, path, target


def _row(database, sql, *params):
    with database.db_conn() as conn:
        row = conn.execute(sql, params).fetchone()
    return tuple(row) if row else None


def test_the_list_says_where_each_copy_is(fresh_db, tmp_path):
    _seed(fresh_db, tmp_path, "job-bin", "Binned", status="failed", where="trash")
    _seed(fresh_db, tmp_path, "job-lib", "Kept", status="completed_with_errors", where="library")
    _seed(fresh_db, tmp_path, "job-gone", "Gone", status="failed", where=None)
    _seed(fresh_db, tmp_path, "job-cleared", "Cleared", status=None, where=None)

    listed = {m["job_id"]: m["copy"] for m in stats.get_mismatches(ADMIN)["mismatches"]}

    assert listed == {"job-bin": "trash", "job-lib": "library", "job-gone": None, "job-cleared": None}


def test_restore_brings_a_binned_copy_back_and_finishes_the_track(fresh_db, tmp_path):
    mismatch_id, path, trashed = _seed(fresh_db, tmp_path, "job-1", "Right Song", status="failed", where="trash")

    result = stats.restore_mismatch(mismatch_id, ADMIN)

    assert result["status"] == "restored"
    assert path.exists() and not trashed.exists()
    assert _row(fresh_db, "SELECT status, error, final_path FROM jobs WHERE id = 'job-1'") == (
        "completed", None, str(path))
    downloaded_at, resolved = _row(
        fresh_db, "SELECT downloaded_at, resolved_path FROM watched_playlist_tracks WHERE job_id = 'job-1'")
    assert downloaded_at and resolved == str(path)
    assert _row(fresh_db, "SELECT COUNT(*) FROM watched_match_mismatches") == (0,)


def test_restore_keeps_a_copy_that_never_left_the_library(fresh_db, tmp_path):
    mismatch_id, path, _ = _seed(fresh_db, tmp_path, "job-1", "Old Style", status="completed_with_errors", where="library")

    stats.restore_mismatch(mismatch_id, ADMIN)

    assert path.exists()
    assert _row(fresh_db, "SELECT status FROM jobs WHERE id = 'job-1'") == ("completed",)
    assert _row(fresh_db, "SELECT COUNT(*) FROM watched_match_mismatches") == (0,)


def test_restore_without_a_copy_points_at_retry(fresh_db, tmp_path):
    mismatch_id, _, _ = _seed(fresh_db, tmp_path, "job-1", "Gone", status="failed", where=None)

    with pytest.raises(stats.HTTPException) as refused:
        stats.restore_mismatch(mismatch_id, ADMIN)

    assert refused.value.status_code == 404
    assert "Retry" in refused.value.detail
    assert _row(fresh_db, "SELECT COUNT(*) FROM watched_match_mismatches") == (1,)


def test_retry_bins_a_library_copy_first_and_keeps_the_name_check(fresh_db, tmp_path, retries):
    mismatch_id, path, _ = _seed(fresh_db, tmp_path, "job-1", "Wrong Song", status="completed_with_errors", where="library")

    stats.retry_mismatch(mismatch_id, ADMIN)

    binned = settings.get_trash_dir("alice") / path.relative_to(tmp_path / "music")
    assert not path.exists() and binned.exists(), "otherwise the duplicate check finds it and calls it done"
    assert retries == ["job-1"]
    assert _row(fresh_db, "SELECT COUNT(*) FROM watched_match_mismatches") == (0,)


def test_retry_leaves_a_binned_copy_where_it_is(fresh_db, tmp_path, retries):
    mismatch_id, _, trashed = _seed(fresh_db, tmp_path, "job-1", "Wrong Song", status="failed", where="trash")

    stats.retry_mismatch(mismatch_id, ADMIN)

    assert trashed.exists(), "still in the bin, should anyone change their mind"
    assert retries == ["job-1"]


def test_retry_will_not_touch_a_track_already_on_its_way(fresh_db, tmp_path, retries):
    mismatch_id, path, _ = _seed(fresh_db, tmp_path, "job-1", "Busy", status="completed_with_errors", where="library")
    with fresh_db.db_conn() as conn:
        conn.execute("UPDATE jobs SET status = 'downloading' WHERE id = 'job-1'")
        conn.commit()

    with pytest.raises(stats.HTTPException) as refused:
        stats.retry_mismatch(mismatch_id, ADMIN)

    assert refused.value.status_code == 409
    assert path.exists() and retries == []
    assert _row(fresh_db, "SELECT COUNT(*) FROM watched_match_mismatches") == (1,)


def test_retry_recreates_a_job_cleared_from_the_queue(fresh_db, tmp_path, retries):
    mismatch_id, _, _ = _seed(fresh_db, tmp_path, "job-1", "Right Song", status=None, where=None)

    result = stats.retry_mismatch(mismatch_id, ADMIN)

    new_id = result["job_id"]
    assert retries == [new_id] and new_id != "job-1"
    assert _row(fresh_db, "SELECT artist, title, status, user_id FROM jobs WHERE id = ?", new_id) == (
        "The Testers", "Right Song", "failed", "alice")
    assert _row(fresh_db, "SELECT job_id FROM watched_playlist_tracks WHERE playlist_id = 'pl-1'") == (new_id,)
    assert _row(fresh_db, "SELECT COUNT(*) FROM watched_match_mismatches") == (0,)


def test_an_admin_retry_reaches_someone_elses_track_and_downloads_as_them(fresh_db, tmp_path, monkeypatch):
    """An admin's own Queue only holds their own jobs, so this cannot borrow Retry's front door."""
    mismatch_id, _, _ = _seed(fresh_db, tmp_path, "job-1", "Right Song", status="failed", where="trash")
    spawned = []
    monkeypatch.setattr(jobs_routes, "spawn_daemon_thread", lambda fn, *a, **kw: spawned.append((a, kw)))
    monkeypatch.setattr(jobs_routes, "search_all", lambda *a, **kw: ([{"video_id": "second-go"}], {}))

    stats.retry_mismatch(mismatch_id, ADMIN)

    (args, kwargs), = spawned
    assert args[:2] == ("job-1", "second-go"), "another copy, not the one you turned down"
    assert kwargs["user_id"] == "alice", "her library, format and folders, not the admin's"
    assert _row(fresh_db, "SELECT status FROM jobs WHERE id = 'job-1'") == ("queued",)
    assert _row(fresh_db, "SELECT COUNT(*) FROM watched_match_mismatches") == (0,)


def test_retrying_from_the_queue_settles_the_log_too(fresh_db, tmp_path, monkeypatch):
    _seed(fresh_db, tmp_path, "job-1", "Right Song", status="failed", where="trash")
    monkeypatch.setattr(jobs_routes, "spawn_daemon_thread", lambda *a, **kw: None)
    monkeypatch.setattr(jobs_routes, "search_all", lambda *a, **kw: ([], {}))

    jobs_routes.retry_job("job-1", ALICE)

    assert _row(fresh_db, "SELECT COUNT(*) FROM watched_match_mismatches") == (0,)


def test_restoring_from_the_trash_pill_settles_the_log_too(fresh_db, tmp_path, monkeypatch):
    _, path, trashed = _seed(fresh_db, tmp_path, "job-1", "Right Song", status="failed", where="trash")
    monkeypatch.setattr("metadata.tags.read_artist_title", lambda p: ("Testers, The", "Right Song (Live)"))

    trash_routes.restore_trash_file(ALICE, str(trashed.relative_to(settings.get_trash_dir("alice"))))

    assert path.exists()
    assert _row(fresh_db, "SELECT status FROM jobs WHERE id = 'job-1'") == ("completed",)
    assert _row(fresh_db, "SELECT COUNT(*) FROM watched_match_mismatches") == (0,)


def test_a_single_restored_from_the_bin_is_a_download_you_can_use_again(fresh_db, tmp_path):
    _, path, trashed = _seed(fresh_db, tmp_path, "job-1", "Second Thoughts", status="completed", where="trash")
    with fresh_db.db_conn() as conn:
        conn.execute("UPDATE jobs SET file_deleted = 1, error = NULL WHERE id = 'job-1'")
        conn.commit()

    trash_routes.restore_trash_file(ALICE, path=str(trashed.relative_to(settings.get_trash_dir("alice"))))

    assert path.exists()
    assert _row(fresh_db, "SELECT status, file_deleted FROM jobs WHERE id = 'job-1'") == ("completed", 0)
