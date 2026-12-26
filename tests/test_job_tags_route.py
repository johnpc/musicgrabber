"""GET /api/jobs/{id}/tags: what the Queue's tag editor opens with.

It reads the file's own tags, so the file has to be found first, and found only
by a path MusicGrabber recorded that still vets. Who asks matters too: one
account must not read tags off another's download.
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
from routes import jobs

TAGS = {"album": "Lost Souls", "album_artist": "Knife Party", "year": "2012", "track_number": 3, "track_total": 11}


@pytest.fixture
def fresh_db(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "tags.db")
    monkeypatch.setattr(db, "_DB_POOL_SIZE", 4)
    monkeypatch.setattr(db, "_db_pool", queue.LifoQueue(maxsize=4))
    monkeypatch.setattr(db, "_db_pool_created", 0)
    monkeypatch.setattr(db, "_db_pool_lock", threading.Lock())
    db.init_db()


@pytest.fixture
def library(monkeypatch, tmp_path):
    """Vetting stands in for 'a real file inside the music root': anything under tmp_path that exists."""
    monkeypatch.setattr(jobs, "authoritative_audio_file",
                        lambda raw, user_id=None: tmp_path / raw if raw and (tmp_path / raw).is_file() else None)
    asked = []
    monkeypatch.setattr(jobs, "read_editable_tags", lambda path: (asked.append(path.name) or TAGS))
    (tmp_path / "Ghost Train.mp3").write_bytes(b"x")
    (tmp_path / "Elsewhere.mp3").write_bytes(b"x")
    return asked


def _request(user_id=None, role="admin"):
    return SimpleNamespace(state=SimpleNamespace(user_id=user_id, is_admin=role == "admin", user={"role": role}))


def _add_job(job_id, *, final_path="Ghost Train.mp3", file_deleted=0, user_id=None):
    with db.db_conn() as conn:
        conn.execute(
            "INSERT INTO jobs (id, video_id, artist, title, status, final_path, file_deleted, user_id) "
            "VALUES (?, 'video', 'Knife Party', 'Ghost Train', 'completed', ?, ?, ?)",
            (job_id, final_path, file_deleted, user_id),
        )
        conn.commit()


def test_the_tags_come_from_the_recorded_file(fresh_db, library):
    _add_job("job1")

    assert jobs.get_job_tags("job1", _request()) == TAGS
    assert library == ["Ghost Train.mp3"]


def test_an_unknown_job_is_a_404(fresh_db, library):
    with pytest.raises(HTTPException) as caught:
        jobs.get_job_tags("nope", _request())

    assert caught.value.status_code == 404 and caught.value.detail == "Job not found"


def test_one_account_cannot_read_anothers_tags(fresh_db, library):
    _add_job("theirs", user_id="alice")

    with pytest.raises(HTTPException) as caught:
        jobs.get_job_tags("theirs", _request(user_id="bob", role="user"))

    assert caught.value.status_code == 404 and library == []
    assert jobs.get_job_tags("theirs", _request(user_id="alice", role="user")) == TAGS


def test_a_deleted_file_is_not_read_even_if_something_is_still_there(fresh_db, library):
    _add_job("gone", file_deleted=1)

    with pytest.raises(HTTPException) as caught:
        jobs.get_job_tags("gone", _request())

    assert caught.value.status_code == 404 and "no longer where it left it" in caught.value.detail
    assert library == []


def test_a_path_that_no_longer_vets_is_a_404_not_a_name_lookup(fresh_db, library):
    _add_job("moved", final_path="Missing.mp3")

    with pytest.raises(HTTPException) as caught:
        jobs.get_job_tags("moved", _request())

    assert caught.value.status_code == 404 and library == []


def test_a_watched_artists_copy_is_used_when_the_jobs_own_path_has_gone(fresh_db, library):
    _add_job("moved", final_path="Missing.mp3")
    with db.db_conn() as conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute(
            "INSERT INTO watched_artist_tracks (artist_id, track_hash, job_id, resolved_path) VALUES ('a', 'h', 'moved', 'Elsewhere.mp3')")
        conn.commit()

    assert jobs.get_job_tags("moved", _request()) == TAGS
    assert library == ["Elsewhere.mp3"]
