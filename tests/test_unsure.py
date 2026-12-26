"""Unsure jobs (GitLab #109): the library might already have the track.

An import that finds something close but not certain asks rather than guesses.
These cover answering it either way, the answer not being given twice or by the
wrong person, and the rest of the app leaving an open question alone meanwhile.

Real schema on a throwaway database; nothing is searched or downloaded.
"""

import os
import queue
import sqlite3
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import db
from core.models import ResolveUnsureRequest
from ingest import bulk_import
from routes import rescue


# An admin's Queue holds their own jobs (and legacy ones), so alice answers for alice.
ADMIN = SimpleNamespace(state=SimpleNamespace(user_id="alice", is_admin=True))


@pytest.fixture
def fresh_db(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "unsure.db")
    monkeypatch.setattr(db, "_DB_POOL_SIZE", 4)
    monkeypatch.setattr(db, "_db_pool", queue.LifoQueue(maxsize=4))
    monkeypatch.setattr(db, "_db_pool_created", 0)
    monkeypatch.setattr(db, "_db_pool_lock", threading.Lock())
    db.init_db()


class _Pool:
    def __init__(self):
        self.submitted = []

    def submit(self, fn, *args, **kwargs):
        self.submitted.append((fn, args, kwargs))


@pytest.fixture
def unsure(fresh_db, tmp_path, monkeypatch):
    """One finished playlist import with one Unsure track, asked about the real way."""
    from ingest.acquisition import ensure_acquisition_target

    live = tmp_path / "R.E.M." / "Drive (Live).flac"
    live.parent.mkdir()
    live.write_bytes(b"audio")
    with db.db_conn() as conn:
        conn.execute(
            """INSERT INTO bulk_imports (id, status, total_tracks, create_playlist, playlist_name, user_id)
               VALUES ('imp', 'completed', 1, 1, 'Mix', 'alice')"""
        )
        target = ensure_acquisition_target(
            owner_type="bulk_import", owner_key="imp:1", mode="automatic",
            artist="R.E.M.", title="Drive", user_id="alice", conn=conn,
        )
        conn.execute(
            """INSERT INTO bulk_import_tracks (import_id, line_num, artist, song, status, acquisition_target_id)
               VALUES ('imp', 1, 'R.E.M.', 'Drive', 'pending', ?)""",
            (target,),
        )
        conn.commit()
    monkeypatch.setattr(bulk_import, "find_owned_copy", lambda *a, **k: None)
    monkeypatch.setattr(bulk_import, "check_near_miss", lambda *a, **k: {
        "path": live, "artist": "R.E.M.", "title": "Drive (Live)", "album": "Unplugged",
    })
    bulk_import._ask_the_library_first(
        "imp", user_id="alice", for_playlist=False, create_playlist=True,
        convert_audio=True, watch_playlist_id=None,
    )
    with db.db_conn() as conn:
        job_id = conn.execute("SELECT id FROM jobs WHERE status = 'unsure'").fetchone()[0]

    marked, rebuilt = [], []
    monkeypatch.setattr(rescue, "_mark_watched_track_downloaded",
                        lambda job_id, resolved_path=None, skip_mismatch=False: marked.append((job_id, resolved_path, skip_mismatch)))
    monkeypatch.setattr(rescue, "create_bulk_playlist", lambda *a: rebuilt.append(a))
    monkeypatch.setattr(rescue, "spawn_daemon_thread", lambda fn, *a, **k: fn(*a, **k))
    pool = _Pool()
    monkeypatch.setattr(rescue, "_get_download_pool", lambda: pool)
    return SimpleNamespace(job_id=job_id, live=live, marked=marked, rebuilt=rebuilt, pool=pool, target=target)


def _row(table, where="1 = 1"):
    with db.db_conn() as conn:
        conn.row_factory = sqlite3.Row
        return dict(conn.execute(f"SELECT * FROM {table} WHERE {where}").fetchone())


def test_same_files_it_as_already_in_the_library_and_into_the_playlist(unsure):
    result = rescue.resolve_unsure_jobs(ResolveUnsureRequest(verdict="same"), ADMIN)

    assert result == {"verdict": "same", "resolved": 1}
    job = _row("jobs")
    assert (job["status"], job["error"]) == ("completed", "Already exists: R.E.M./Drive (Live).flac")
    assert job["final_path"] == str(unsure.live), "the Queue still knows where it is"
    assert _row("bulk_import_tracks")["status"] == "completed"
    assert unsure.marked == [(unsure.job_id, unsure.live, True)]
    assert unsure.rebuilt == [("imp", "Mix", False, "alice")], "the import's M3U had already been written"


def test_different_queues_it_through_the_shared_pool(unsure):
    result = rescue.resolve_unsure_jobs(
        ResolveUnsureRequest(verdict="different", job_ids=[unsure.job_id]), ADMIN
    )

    assert result == {"verdict": "different", "resolved": 1}
    job = _row("jobs")
    assert (job["status"], job["final_path"], job["error"]) == ("queued", None, None)
    assert job["acquisition_cycle"] == 1
    assert _row("bulk_import_tracks")["status"] == "queued"
    (fn, args, _kwargs), = unsure.pool.submitted
    assert fn is rescue._download_it_after_all and args[0]["id"] == unsure.job_id


def test_different_downloads_without_finding_the_copy_it_was_told_is_not_it(unsure, monkeypatch):
    rescue.resolve_unsure_jobs(ResolveUnsureRequest(verdict="different"), ADMIN)
    (fn, args, _kwargs), = unsure.pool.submitted
    candidate = {"source": "monochrome", "video_id": "123", "title": "Drive", "channel": "R.E.M."}
    monkeypatch.setattr(rescue, "_search_rescue_candidates", lambda job, slot_wait: [candidate])
    monkeypatch.setattr(rescue, "save_search_decision", lambda *a, **k: None)
    cycles = []
    def acquire(job_id, picked, artist, title, convert_audio, **kwargs):
        cycles.append((job_id, picked, artist, title, kwargs["skip_dupe_check"]))
        with db.db_conn() as conn:
            conn.execute("UPDATE jobs SET status = 'completed' WHERE id = ?", (job_id,))
            conn.commit()
    monkeypatch.setattr(rescue, "process_acquisition_cycle", acquire)

    fn(*args)

    assert cycles == [(unsure.job_id, candidate, "R.E.M.", "Drive", True)]
    assert unsure.rebuilt == [("imp", "Mix", False, "alice")]


def test_a_download_that_falls_over_fails_the_job_rather_than_leaving_it_queued(unsure, monkeypatch):
    rescue.resolve_unsure_jobs(ResolveUnsureRequest(verdict="different"), ADMIN)
    (fn, args, _kwargs), = unsure.pool.submitted
    def boom(*a, **k):
        raise RuntimeError("every source is having a lie down")
    monkeypatch.setattr(rescue, "_run_rescue_cycle", boom)

    fn(*args)

    assert _row("jobs")["status"] == "failed"
    assert _row("bulk_import_tracks")["status"] == "failed"


def test_a_question_is_answered_once(unsure):
    assert rescue.resolve_unsure_jobs(ResolveUnsureRequest(verdict="same"), ADMIN)["resolved"] == 1
    assert rescue.resolve_unsure_jobs(ResolveUnsureRequest(verdict="different"), ADMIN)["resolved"] == 0
    assert unsure.pool.submitted == []
    assert _row("jobs")["status"] == "completed"


def test_someone_elses_question_is_not_yours_to_answer(unsure):
    bob = SimpleNamespace(state=SimpleNamespace(user_id="bob", is_admin=False))

    assert rescue.resolve_unsure_jobs(ResolveUnsureRequest(verdict="same"), bob)["resolved"] == 0
    assert rescue.resolve_unsure_jobs(
        ResolveUnsureRequest(verdict="different", job_ids=[unsure.job_id]), bob
    )["resolved"] == 0
    assert _row("jobs")["status"] == "unsure"


def test_an_empty_list_answers_nothing(unsure):
    assert rescue.resolve_unsure_jobs(ResolveUnsureRequest(verdict="same", job_ids=[]), ADMIN)["resolved"] == 0
    assert _row("jobs")["status"] == "unsure"


def test_cancelling_the_import_withdraws_its_questions(unsure):
    with db.db_conn() as conn:
        conn.execute("UPDATE bulk_imports SET status = 'processing' WHERE id = 'imp'")
        conn.commit()

    bulk_import.request_bulk_import_cancellation("imp")

    assert _row("jobs")["status"] == "cancelled"
    assert _row("bulk_import_tracks")["status"] == "cancelled"


def test_a_refresh_leaves_an_open_question_alone(fresh_db, monkeypatch):
    """Queueing the track again would answer for whoever was meant to."""
    from ingest import watched_playlists as wp

    with db.db_conn() as conn:
        conn.execute("INSERT INTO watched_playlists (id, url, name, platform, make_m3u) VALUES ('pl1', 'https://example.test/pl', 'Mix', 'spotify', 0)")
        for job_id, status, title in (("j1", "unsure", "Drive"), ("j2", "failed", "Nightswimming")):
            conn.execute("INSERT INTO jobs (id, artist, title, status) VALUES (?, 'R.E.M.', ?, ?)", (job_id, title, status))
            conn.execute(
                "INSERT INTO watched_playlist_tracks (playlist_id, track_hash, artist, title, job_id) VALUES ('pl1', ?, 'R.E.M.', ?, ?)",
                (wp.hash_track("R.E.M.", title), title, job_id),
            )
        conn.commit()
    queued = []
    monkeypatch.setattr(wp, "fetch_playlist_tracks",
                        lambda *a, **kw: ([("R.E.M.", "Drive"), ("R.E.M.", "Nightswimming")], "Mix", None))
    monkeypatch.setattr(wp, "start_bulk_import_for_tracks", lambda tracks, *a, **kw: queued.extend(tracks) or "import01")
    monkeypatch.setattr(wp, "_resolve_unresolved_watched_track", lambda *a, **kw: (False, None, "", ""))
    monkeypatch.setattr(wp, "_tag_track_comment", lambda *a, **kw: None)

    wp.refresh_watched_playlist("pl1")

    assert queued == [("R.E.M.", "Nightswimming")]


def test_navidromes_word_is_not_enough_for_a_playlist_folder(monkeypatch):
    """It proves the track exists, but an M3U cannot list a path it cannot see."""
    from downloads import finish

    sentinel = Path("R.E.M./Drive.flac")
    monkeypatch.setattr(finish, "check_duplicate", lambda *a, **k: None)
    monkeypatch.setattr(finish, "check_navidrome_duplicate", lambda *a, **k: sentinel)
    monkeypatch.setattr(finish, "check_lidarr_duplicate", lambda *a, **k: pytest.fail("Navidrome had already answered"))

    assert finish.find_owned_copy("R.E.M.", "Drive") == sentinel
    assert finish.find_owned_copy("R.E.M.", "Drive", for_playlist=True) is None


def test_lidarrs_cache_is_shared_across_a_whole_import(monkeypatch):
    from downloads import finish

    caches = []
    monkeypatch.setattr(finish, "check_duplicate", lambda *a, **k: None)
    monkeypatch.setattr(finish, "check_navidrome_duplicate", lambda *a, **k: None)
    monkeypatch.setattr(finish, "check_lidarr_duplicate", lambda a, t, user_id=None, **kw: caches.append(kw.get("cache")))
    cache = {}

    finish.find_owned_copy("R.E.M.", "Drive", lidarr_cache=cache)
    finish.find_owned_copy("R.E.M.", "Drive")

    assert caches[0] is cache and caches[1] is None
