"""A followed artist's album badge with albums as individual tracks (GitLab #105).

The badge counts audio in the album's folder, which proves nothing once beets
has moved the songs elsewhere; with the setting on, the import is the record.
"""

import os
import queue
import sys
import threading
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import db
from routes import watched_artists as route


@pytest.fixture
def fresh_db(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "badges.db")
    monkeypatch.setattr(db, "_DB_POOL_SIZE", 4)
    monkeypatch.setattr(db, "_db_pool", queue.LifoQueue(maxsize=4))
    monkeypatch.setattr(db, "_db_pool_created", 0)
    monkeypatch.setattr(db, "_db_pool_lock", threading.Lock())
    db.init_db()
    # The folder is empty: beets has had every song away.
    monkeypatch.setattr(route, "album_audio_file_count", lambda *a, **k: 0)


def _setting(monkeypatch, on):
    monkeypatch.setattr(route, "get_setting_bool",
                        lambda name, default=False, user_id=None: on if name == "album_tracks_from_library" else default)


def _album(import_id=None, status="queued"):
    with db.db_conn() as conn:
        conn.execute("INSERT INTO watched_artists (id, name, mbid, from_date) "
                     "VALUES ('a1', 'Annie Lennox', 'mbid-annie', '2026-01-01')")
        conn.execute("INSERT INTO watched_artist_albums (artist_id, release_group_mbid, title, status, import_id) "
                     "VALUES ('a1', 'rg-diva', 'Diva', ?, ?)", (status, import_id))
        if import_id:
            # Ten tracks on the album, three of them already owned when it was
            # queued; of the seven queued, one was skipped as already in the
            # library on import and five downloaded.
            conn.execute("INSERT INTO bulk_imports (id, status, total_tracks, album_total_tracks) "
                         "VALUES (?, 'completed', 7, 10)", (import_id,))
            for n in range(7):
                job_id = f"job-{n}" if n < 6 else None
                if job_id:
                    conn.execute("INSERT INTO jobs (id, status) VALUES (?, ?)",
                                 (job_id, "completed" if n < 5 else "failed"))
                conn.execute("INSERT INTO bulk_import_tracks (import_id, line_num, artist, song, status, job_id) "
                             "VALUES (?, ?, 'Annie Lennox', ?, ?, ?)",
                             (import_id, n, f"Song {n}", "skipped" if n == 6 else "queued", job_id))
        conn.commit()


def _badge():
    request = SimpleNamespace(state=SimpleNamespace(user_id=None, is_admin=True))
    return route.get_watched_artist_albums("a1", request)["albums"][0]


def test_the_import_is_the_record_when_albums_are_individual_tracks(fresh_db, monkeypatch):
    _setting(monkeypatch, True)
    _album(import_id="imp")

    badge = _badge()

    # 3 owned before + 1 skipped + 5 downloaded = 9 of 10; one failed.
    assert badge["display_status"] == "incomplete"
    assert badge["status_detail"] == "9/10 tracks on disk"
    assert "import_owned_count" not in badge and "import_track_count" not in badge


def test_an_album_with_nothing_to_fetch_is_complete(fresh_db, monkeypatch):
    _setting(monkeypatch, True)
    _album(import_id=None)

    badge = _badge()

    assert badge["display_status"] == "complete"
    assert badge["status_detail"] == "Already in your library"


def test_with_the_setting_off_the_folder_still_decides(fresh_db, monkeypatch):
    _setting(monkeypatch, False)
    _album(import_id="imp")

    assert _badge()["display_status"] == "failed"
