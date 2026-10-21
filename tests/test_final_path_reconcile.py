"""Completed Queue rows are reconciled against the exact file delivered."""

import os
import queue
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import db


@pytest.fixture
def fresh_db(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "final-path.db")
    monkeypatch.setattr(db, "_DB_POOL_SIZE", 4)
    monkeypatch.setattr(db, "_db_pool", queue.LifoQueue(maxsize=4))
    monkeypatch.setattr(db, "_db_pool_created", 0)
    monkeypatch.setattr(db, "_db_pool_lock", threading.Lock())
    db.init_db()
    return db


def _add_completed(job_id, *, final_path=None, override_dir=None,
                   title="Ghost Train", album="Lost Souls", track_number=None):
    with db.db_conn() as conn:
        conn.execute(
            """INSERT INTO jobs
               (id, video_id, artist, title, status, completed_at, final_path,
                override_dir, album_name, album_track_title, album_track_number)
               VALUES (?, 'video', 'Knife Party', ?, 'completed',
                       datetime('now'), ?, ?, ?, ?, ?)""",
            (job_id, title, final_path, override_dir, album, title, track_number),
        )
        conn.commit()


def _job(job_id):
    with db.db_conn() as conn:
        return conn.execute(
            "SELECT file_deleted, final_path FROM jobs WHERE id = ?", (job_id,)
        ).fetchone()


def test_existing_exact_final_path_keeps_job_completed(fresh_db, tmp_path):
    delivered = tmp_path / "Albums" / "Knife Party" / "Ghost Train.flac"
    delivered.parent.mkdir(parents=True)
    delivered.write_bytes(b"audio")
    _add_completed("exact", final_path=str(delivered))

    assert db.reconcile_deleted_library_files() == (0, 0)
    assert _job("exact") == (0, str(delivered))


def test_missing_exact_path_is_not_replaced_by_a_lookalike(fresh_db, monkeypatch, tmp_path):
    missing = tmp_path / "Albums" / "Knife Party" / "Ghost Train.flac"
    _add_completed("gone", final_path=str(missing))
    from core import utils
    monkeypatch.setattr(
        utils,
        "check_duplicate",
        lambda *_a, **_k: tmp_path / "Singles" / "Ghost Train.mp3",
    )

    assert db.reconcile_deleted_library_files() == (1, 0)
    assert _job("gone") == (1, str(missing))


def test_legacy_album_job_backfills_safe_album_match(fresh_db, monkeypatch, tmp_path):
    delivered = tmp_path / "Albums" / "Knife Party" / "Lost Souls EP" / "01 Ghost Train.flac"
    delivered.parent.mkdir(parents=True)
    delivered.write_bytes(b"audio")
    _add_completed("legacy", override_dir=str(delivered.parent))
    from ingest import albums
    monkeypatch.setattr(albums, "iter_album_track_matches", lambda *_a, **_k: iter([delivered]))

    assert db.reconcile_deleted_library_files() == (0, 0)
    assert _job("legacy") == (0, str(delivered))


@pytest.fixture
def interludes(monkeypatch, tmp_path):
    """An album folder holding two "Interlude"s, tagged 2 and 5 by file name."""
    from ingest import albums
    import mutagen

    root = tmp_path / "Albums"
    folder = root / "Knife Party" / "Record"
    folder.mkdir(parents=True)
    for name in ("02 - Interlude.flac", "05 - Interlude.flac"):
        (folder / name).write_bytes(b"audio")
    monkeypatch.setattr(albums, "get_albums_dir", lambda user_id=None: root)
    monkeypatch.setattr(
        albums, "get_setting_bool",
        lambda name, default=False, user_id=None: name == "organise_by_artist",
    )
    tagged = {"02 - Interlude.flac": "2", "05 - Interlude.flac": "5"}
    monkeypatch.setattr(
        mutagen, "File",
        lambda path, easy=False: (
            {"tracknumber": [tagged[Path(path).name]]} if Path(path).name in tagged else None
        ),
    )
    return folder


def test_legacy_repeated_title_is_told_apart_by_track_number(fresh_db, interludes):
    _add_completed("fifth", override_dir=str(interludes), title="Interlude",
                   album="Record", track_number=5)

    assert fresh_db.reconcile_deleted_library_files() == (0, 0)
    assert _job("fifth") == (0, str(interludes / "05 - Interlude.flac"))


def test_legacy_repeated_title_without_a_track_number_is_left_alone(fresh_db, interludes):
    _add_completed("which", override_dir=str(interludes), title="Interlude", album="Record")

    # Neither guessed at nor written off as deleted; the row simply waits.
    assert fresh_db.reconcile_deleted_library_files() == (0, 0)
    assert _job("which") == (0, None)
