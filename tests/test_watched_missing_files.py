"""The card and the Missing panel agree about files that have gone walkabout.

With re-downloading of missing files switched off, a watched track downloaded
once whose file has since vanished is left alone, and the card says so ("N
downloaded tracks can no longer be found on disk"). The Missing panel only
listed tracks that had never downloaded, though, so it answered "No missing
tracks" straight underneath, and there was nowhere to relink them from.

Now the refresh flags those tracks (file_missing_at), the panel lists them, the
card counts the same rows, and relinking one clears its flag on the spot. The
M3U rebuild skips hunting for flagged tracks, and a relink rebuilds the M3U in
the background instead of making the click wait for it.

Real schema via db.init_db() against a throwaway database; no server, no network.
"""

import os
import queue
import sqlite3
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import db


UPSTREAM = [("Blur", "Song 2"), ("Pulp", "Common People")]
ADMIN = SimpleNamespace(state=SimpleNamespace(user_id=None, is_admin=True))


@pytest.fixture
def fresh_db(monkeypatch, tmp_path):
    """A real MusicGrabber schema on a throwaway file, with a cold pool."""
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "missing-files.db")
    monkeypatch.setattr(db, "_db_pool", queue.LifoQueue(maxsize=db._DB_POOL_SIZE))
    monkeypatch.setattr(db, "_db_pool_created", 0)
    monkeypatch.setattr(db, "_db_pool_lock", threading.Lock())
    monkeypatch.delenv("REDOWNLOAD_MISSING_FILES", raising=False)
    db.init_db()
    from core import settings
    settings.set_setting("redownload_missing_files", "false")
    return db.db_conn


def _hash(artist, title):
    from ingest import watched_playlists as wp
    return wp.hash_track(artist, title)


def _seed(db_conn, sync_mode="append", make_m3u=0):
    with db_conn() as conn:
        conn.execute(
            """INSERT INTO watched_playlists (id, url, name, platform, sync_mode, make_m3u)
               VALUES ('pl1', 'https://example.test/pl', 'Britpop Chart', 'spotify', ?, ?)""",
            (sync_mode, make_m3u),
        )
        for artist, title in UPSTREAM:
            conn.execute(
                """INSERT INTO watched_playlist_tracks
                   (playlist_id, track_hash, artist, title, downloaded_at, resolved_path)
                   VALUES ('pl1', ?, ?, ?, '2026-01-01 00:00:00', ?)""",
                (_hash(artist, title), artist, title, f"/music/Singles/{artist} - {title}.flac"),
            )
        # Never downloaded at all: the panel's original customer.
        conn.execute(
            """INSERT INTO watched_playlist_tracks (playlist_id, track_hash, artist, title)
               VALUES ('pl1', ?, 'Elastica', 'Connection')""",
            (_hash("Elastica", "Connection"),),
        )
        conn.commit()


def _refresh(monkeypatch, found, upstream=None, warning=None):
    from ingest import watched_playlists as wp

    upstream = list(UPSTREAM if upstream is None else upstream)
    monkeypatch.setattr(wp, "fetch_playlist_tracks", lambda *a, **kw: (
        upstream, "Britpop Chart", warning, [None] * len(upstream), bool(warning),
    ))
    monkeypatch.setattr(wp, "start_bulk_import_for_tracks", lambda *a, **kw: "import01")
    monkeypatch.setattr(wp, "_locate_local_track_file", lambda *a, **kw: (found, None))
    monkeypatch.setattr(wp, "_resolve_unresolved_watched_track",
                        lambda *a, **kw: (found, None, "", ""))
    monkeypatch.setattr(wp, "_heal_unresolved_watched_track", lambda *a, **kw: False)
    monkeypatch.setattr(wp, "_tag_track_comment", lambda *a, **kw: None)
    return wp.refresh_watched_playlist("pl1")


def _flagged(db_conn):
    with db_conn() as conn:
        return sorted(r[0] for r in conn.execute(
            "SELECT title FROM watched_playlist_tracks WHERE file_missing_at IS NOT NULL"
        ).fetchall())


def _card(playlist_id="pl1"):
    from routes import watched_playlists as routes
    return next(p for p in routes.list_watched_playlists(ADMIN)["playlists"] if p["id"] == playlist_id)


def _missing():
    from routes import watched_playlists as routes
    return routes.get_missing_watched_tracks("pl1", ADMIN)


def test_the_missing_panel_lists_what_the_card_warns_about(fresh_db, monkeypatch):
    """The original bug: a warning on the card, "No missing tracks" underneath it."""
    _seed(fresh_db)

    result = _refresh(monkeypatch, found=False)

    assert result["unresolved_tracks"] == 2
    assert _card()["unresolved_tracks"] == 2
    missing = _missing()
    gone = [t["title"] for t in missing["missing"] if t["file_missing_at"]]
    never = [t["title"] for t in missing["missing"] if not t["file_missing_at"]]
    assert sorted(gone) == ["Common People", "Song 2"]
    assert never == ["Connection"], "the never-downloaded track must still be listed"
    assert missing["count"] == 3


def test_a_refresh_that_finds_them_again_takes_the_warning_away(fresh_db, monkeypatch):
    _seed(fresh_db)
    _refresh(monkeypatch, found=False)
    assert _flagged(fresh_db) == ["Common People", "Song 2"]

    _refresh(monkeypatch, found=True)

    assert _flagged(fresh_db) == []
    assert _card()["unresolved_tracks"] == 0


def test_a_partial_mirror_read_keeps_omitted_missing_file_warnings(fresh_db, monkeypatch):
    _seed(fresh_db, sync_mode="mirror")
    _refresh(monkeypatch, found=False)
    assert _flagged(fresh_db) == ["Common People", "Song 2"]

    result = _refresh(monkeypatch, found=True, upstream=UPSTREAM[:1], warning="Partial playlist.")

    assert result["removed_tracks"] == 0
    assert result["unresolved_tracks"] == 1
    assert _flagged(fresh_db) == ["Common People"]
    assert _card()["unresolved_tracks"] == 1


def test_partial_mirror_read_does_not_count_departed_append_history(fresh_db, monkeypatch):
    _seed(fresh_db, sync_mode="append")
    _refresh(monkeypatch, found=False, upstream=UPSTREAM[:1])
    assert _flagged(fresh_db) == ["Common People", "Song 2"]
    with fresh_db() as conn:
        conn.execute("UPDATE watched_playlists SET sync_mode = 'mirror' WHERE id = 'pl1'")
        conn.commit()

    result = _refresh(monkeypatch, found=True, upstream=UPSTREAM[:1], warning="Partial playlist.")

    assert result["unresolved_tracks"] == 0
    assert _flagged(fresh_db) == []
    assert _card()["unresolved_tracks"] == 0


def test_a_flag_keeps_the_date_it_was_first_missed(fresh_db, monkeypatch):
    _seed(fresh_db)
    _refresh(monkeypatch, found=False)
    with fresh_db() as conn:
        conn.execute("UPDATE watched_playlist_tracks SET file_missing_at = '2026-01-02 00:00:00' WHERE title = 'Song 2'")
        conn.commit()

    _refresh(monkeypatch, found=False)

    with fresh_db() as conn:
        when = conn.execute("SELECT file_missing_at FROM watched_playlist_tracks WHERE title = 'Song 2'").fetchone()[0]
    assert when == "2026-01-02 00:00:00"


def test_nothing_is_flagged_when_missing_files_are_redownloaded(fresh_db, monkeypatch):
    from core import settings
    _seed(fresh_db)
    _refresh(monkeypatch, found=False)
    settings.set_setting("redownload_missing_files", "true")

    _refresh(monkeypatch, found=False)

    assert _flagged(fresh_db) == [], "re-queued tracks are pending, not gone"
    assert _card()["unresolved_tracks"] == 0


def test_departed_append_history_is_listed_too(fresh_db, monkeypatch):
    """Every gone track on the VM had left its chart; append mode keeps them."""
    _seed(fresh_db)

    _refresh(monkeypatch, found=False, upstream=UPSTREAM[:1])

    assert _flagged(fresh_db) == ["Common People", "Song 2"]
    assert _card()["unresolved_tracks"] == 2
    assert len([t for t in _missing()["missing"] if t["file_missing_at"]]) == 2


def test_mirror_mode_does_not_chase_departed_tracks(fresh_db, monkeypatch):
    _seed(fresh_db, sync_mode="mirror")

    _refresh(monkeypatch, found=False, upstream=UPSTREAM[:1])

    assert _flagged(fresh_db) == ["Song 2"]
    assert _card()["unresolved_tracks"] == 1
    assert [t["title"] for t in _missing()["missing"] if t["file_missing_at"]] == ["Song 2"]


def test_downloading_or_relinking_clears_the_flag_without_being_told(fresh_db, monkeypatch):
    """Migration v30's trigger: whoever marks the track downloaded again wins."""
    _seed(fresh_db)
    _refresh(monkeypatch, found=False)

    with fresh_db() as conn:
        # Unrelated writes leave it alone...
        conn.execute("UPDATE watched_playlist_tracks SET position = 7 WHERE title = 'Song 2'")
        conn.commit()
        assert _flagged(fresh_db) == ["Common People", "Song 2"]
        # ...a fresh download (or a heal, or a relink) does not.
        conn.execute(
            "UPDATE watched_playlist_tracks SET downloaded_at = datetime('now'), resolved_path = '/music/new.flac' "
            "WHERE title = 'Song 2'"
        )
        conn.commit()
    assert _flagged(fresh_db) == ["Common People"]


def test_relinking_from_the_library_answers_at_once(fresh_db, monkeypatch, tmp_path):
    from routes import watched_playlists as routes

    _seed(fresh_db, make_m3u=1)
    _refresh(monkeypatch, found=False)
    audio = tmp_path / "Pulp - Common People.flac"
    audio.write_bytes(b"not really audio")
    background = []
    monkeypatch.setattr(routes, "authoritative_audio_file", lambda path, user_id=None: Path(path))
    monkeypatch.setattr(routes, "rebuild_watched_playlist_m3u",
                        lambda *a, **kw: pytest.fail("the click must not wait for a rebuild"))
    monkeypatch.setattr(routes, "rebuild_watched_playlist_m3u_soon",
                        lambda *a, **kw: background.append(a))

    for artist, title in UPSTREAM:
        routes.match_watched_track_to_library_file(
            "pl1", _hash(artist, title), SimpleNamespace(path=str(audio)), ADMIN,
        )

    assert background == [("pl1", "Britpop Chart")] * 2
    assert _flagged(fresh_db) == []
    assert _card()["unresolved_tracks"] == 0, "the warning goes once the last one is relinked"
    assert [t["title"] for t in _missing()["missing"]] == ["Connection"]


def test_the_rebuild_does_not_hunt_again_for_flagged_tracks(fresh_db, monkeypatch, tmp_path):
    """Two gone tracks cost 11 s of a 12 s rebuild on the VM, every time."""
    from downloads import m3u

    _seed(fresh_db, make_m3u=1)
    _refresh(monkeypatch, found=False)
    present = tmp_path / "Elastica - Connection.flac"
    present.write_bytes(b"not really audio")
    with fresh_db() as conn:
        conn.execute(
            "UPDATE watched_playlist_tracks SET downloaded_at = datetime('now'), resolved_path = ? WHERE title = 'Connection'",
            (str(present),),
        )
        conn.commit()

    def no_hunting(*a, **kw):
        raise AssertionError("looked again for a track the refresh could not find")

    monkeypatch.setattr(m3u, "check_duplicate", no_hunting)
    monkeypatch.setattr(m3u, "check_navidrome_duplicate", no_hunting)
    monkeypatch.setattr(m3u, "check_lidarr_duplicate", no_hunting)
    monkeypatch.setattr(m3u, "get_singles_dir", lambda user_id=None: tmp_path)
    monkeypatch.setattr(m3u, "_tag_track_comment", lambda *a, **kw: None)

    written = m3u.rebuild_watched_playlist_m3u("pl1", "Britpop Chart")

    entries = [line for line in written.read_text().splitlines() if not line.startswith("#")]
    assert len(entries) == 1 and entries[0].endswith("Elastica - Connection.flac")


def test_the_rebuild_writes_nothing_while_the_library_is_missing(fresh_db, monkeypatch, tmp_path):
    """A relink during a NAS outage must not leave an M3U on the host disk under the mount point."""
    from downloads import m3u

    _seed(fresh_db, make_m3u=1)
    present = tmp_path / "Blur - Song 2.flac"
    present.write_bytes(b"not really audio")
    with fresh_db() as conn:
        conn.execute("UPDATE watched_playlist_tracks SET resolved_path = ? WHERE title = 'Song 2'", (str(present),))
        conn.commit()
    monkeypatch.setattr(m3u, "get_singles_dir", lambda user_id=None: tmp_path)
    monkeypatch.setattr(m3u, "_tag_track_comment", lambda *a, **kw: None)

    monkeypatch.setattr(m3u, "library_problem", lambda: {"expected": {}, "found": {}})
    assert m3u.rebuild_watched_playlist_m3u("pl1", "Britpop Chart") is None
    assert not list(tmp_path.rglob("*.m3u"))

    # The same rebuild with the library back does write, so the guard is what held it.
    monkeypatch.setattr(m3u, "library_problem", lambda: None)
    assert m3u.rebuild_watched_playlist_m3u("pl1", "Britpop Chart").exists()


def test_background_rebuilds_fold_into_one_more_pass(monkeypatch):
    """Five quick relinks cost two rebuilds, and never two at once."""
    from downloads import m3u

    started = threading.Event()
    release = threading.Event()
    calls = []
    running = []

    def slow_rebuild(playlist_id, name, **kwargs):
        running.append(1)
        assert len(running) == 1, "two rebuilds of one M3U at once"
        calls.append((playlist_id, name, kwargs))
        started.set()
        release.wait(5)
        running.pop()

    monkeypatch.setattr(m3u, "rebuild_watched_playlist_m3u", slow_rebuild)

    m3u.rebuild_watched_playlist_m3u_soon("pl-soon", "Old Name", sync_mode="append")
    assert started.wait(5)
    for _ in range(4):
        m3u.rebuild_watched_playlist_m3u_soon("pl-soon", "New Name", sync_mode="mirror")
    release.set()

    deadline = time.time() + 5
    while "pl-soon" in m3u._SOON_REBUILDS and time.time() < deadline:
        time.sleep(0.01)
    assert "pl-soon" not in m3u._SOON_REBUILDS
    assert calls == [
        ("pl-soon", "Old Name", {"sync_mode": "append"}),
        ("pl-soon", "New Name", {"sync_mode": "mirror"}),
    ]


def test_upgrading_makes_warning_playlists_due_at_once(fresh_db):
    """The warning counts flags only a refresh sets, so the upgrade that adds
    them makes every enabled playlist with gone files due straight away, rather
    than leaving its card quiet until the next scheduled refresh."""
    with fresh_db() as conn:
        for pid, unresolved, enabled in (("warns", 2, 1), ("fine", 0, 1), ("off", 3, 0)):
            conn.execute(
                """INSERT INTO watched_playlists
                   (id, url, name, platform, last_checked, unresolved_tracks, enabled)
                   VALUES (?, ?, ?, 'spotify', '2026-11-12 09:00:00', ?, ?)""",
                (pid, f"https://example.test/{pid}", pid, unresolved, enabled),
            )
        conn.execute("UPDATE settings SET value = '29' WHERE key = 'db_version'")
        conn.commit()

    db.init_db()

    with fresh_db() as conn:
        checked = dict(conn.execute("SELECT id, last_checked FROM watched_playlists"))
    assert checked == {"warns": None, "fine": "2026-11-12 09:00:00", "off": "2026-11-12 09:00:00"}


def test_a_refresh_holds_no_connection_while_it_fetches(fresh_db, monkeypatch):
    """B10: a Spotify scrape can run for minutes, and eight of them took the whole pool."""
    from ingest import watched_playlists as wp

    _seed(fresh_db)
    seen = []
    monkeypatch.setattr(wp, "fetch_playlist_tracks", lambda *a, **kw: (
        seen.append(db._db_pool_created - db._db_pool.qsize()) or
        (list(UPSTREAM) + [("Elastica", "Waking Up")], "Britpop Chart", None, [None] * 3, False)
    ))
    monkeypatch.setattr(wp, "start_bulk_import_for_tracks", lambda *a, **kw: (
        seen.append(db._db_pool_created - db._db_pool.qsize()) or "import01"
    ))
    monkeypatch.setattr(wp, "_locate_local_track_file", lambda *a, **kw: (True, None))
    monkeypatch.setattr(wp, "_tag_track_comment", lambda *a, **kw: None)

    result = wp.refresh_watched_playlist("pl1")

    assert result["new_tracks"] == 1
    assert seen == [0, 0], seen
