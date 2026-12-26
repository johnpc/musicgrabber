"""A watched playlist refresh must not sit on SQLite's write lock while it looks things up.

The diff phase walks the disk, asks Navidrome and Lidarr, and rewrites tags. It
used to do all of that inside one write transaction, opened by the first position
UPDATE, so a big playlist pinned the only writer and everything else (login
included) queued behind it. These tests try to take the write lock from inside
every lookup the refresh makes; if the refresh is holding it, they cannot.

Real schema via db.init_db() against a throwaway database; no server, no network.
"""

import os
import queue
import sqlite3
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import db


# Upstream today: A (downloaded, file vanished), B (never downloaded, file turned
# up), D (brand new). C and E are append history that left upstream, unresolved.
UPSTREAM = [("Blur", "Song 2"), ("Pulp", "Common People"), ("Suede", "Animal Nitrate")]
HISTORY = [("Elastica", "Connection"), ("Supergrass", "Alright")]


@pytest.fixture
def fresh_db(monkeypatch, tmp_path):
    """A real MusicGrabber schema on a throwaway file, with a cold pool."""
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "lock.db")
    monkeypatch.setattr(db, "_db_pool", queue.LifoQueue(maxsize=db._DB_POOL_SIZE))
    monkeypatch.setattr(db, "_db_pool_created", 0)
    monkeypatch.setattr(db, "_db_pool_lock", threading.Lock())
    monkeypatch.delenv("REDOWNLOAD_MISSING_FILES", raising=False)
    db.init_db()
    return db.db_conn


def _hash(artist, title):
    from ingest import watched_playlists as wp
    return wp.hash_track(artist, title)


def _seed(db_conn):
    blur, pulp, _ = UPSTREAM
    with db_conn() as conn:
        conn.execute(
            """INSERT INTO watched_playlists (id, url, name, platform, sync_mode, make_m3u)
               VALUES ('pl1', 'https://example.test/pl', 'Britpop Chart', 'spotify', 'append', 0)"""
        )
        # A: downloaded once, and it had wandered off upstream before coming back.
        conn.execute(
            """INSERT INTO watched_playlist_tracks
               (playlist_id, track_hash, artist, title, position, downloaded_at, removed_at, resolved_path)
               VALUES ('pl1', ?, ?, ?, 7, datetime('now'), datetime('now'), '/gone/Song 2.flac')""",
            (_hash(*blur), *blur),
        )
        # B, C, E: tracked, never downloaded, no job.
        for artist, title in [pulp, *HISTORY]:
            conn.execute(
                """INSERT INTO watched_playlist_tracks (playlist_id, track_hash, artist, title)
                   VALUES ('pl1', ?, ?, ?)""",
                (_hash(artist, title), artist, title),
            )
        conn.commit()


_probe_gate = threading.Lock()


def _write_lock_is_free() -> bool:
    """Can a separate connection take the write lock right now, without waiting?

    The refresh runs its lookups on a thread pool, and a probe's own BEGIN IMMEDIATE
    holds the lock for a moment, so two probes at once would see each other and cry
    wolf. One probe at a time; a write transaction the refresh left open still shows.
    """
    with _probe_gate:
        probe = sqlite3.connect(db.DB_PATH, timeout=0, isolation_level=None)
        try:
            probe.execute("BEGIN IMMEDIATE")
            probe.execute("ROLLBACK")
            return True
        except sqlite3.OperationalError:
            return False
        finally:
            probe.close()


def _downloaded_at(title):
    probe = sqlite3.connect(db.DB_PATH, timeout=5)
    try:
        return probe.execute(
            "SELECT downloaded_at FROM watched_playlist_tracks WHERE playlist_id = 'pl1' AND title = ?",
            (title,),
        ).fetchone()[0]
    finally:
        probe.close()


@pytest.fixture
def refreshed(fresh_db, monkeypatch, tmp_path):
    """Run one refresh with every lookup probing the write lock; report what they saw."""
    from ingest import watched_playlists as wp

    _seed(fresh_db)
    with fresh_db() as conn:
        conn.execute(
            """UPDATE watched_playlists
               SET gone_strikes = 2, auto_paused = 1, pause_reason = 'Unavailable upstream'
               WHERE id = 'pl1'"""
        )
        conn.commit()
    files = {}
    for artist, title in [UPSTREAM[1], *HISTORY]:
        f = tmp_path / f"{artist} - {title}.flac"
        f.write_bytes(b"fLaC")
        files[title] = f

    seen = {"locate": [], "resolve": [], "tag": []}

    def fake_locate(*a, **kw):
        seen["locate"].append(_write_lock_is_free())
        return False, None

    def fake_resolve(playlist, row, fallback_artist="", fallback_title="", lidarr_cache=None):
        seen["resolve"].append(_write_lock_is_free())
        title = row["title"] or fallback_title
        return True, files[title], row["artist"] or fallback_artist, title

    def fake_tag(file_path, artist, title, conn=None):
        seen["tag"].append((title, _downloaded_at(title) is not None))

    queued = []
    monkeypatch.setattr(wp, "fetch_playlist_tracks", lambda *a, **kw: (
        list(UPSTREAM), "Britpop Chart", None, [None] * len(UPSTREAM), False,
    ))
    monkeypatch.setattr(wp, "start_bulk_import_for_tracks",
                        lambda tracks, *a, **kw: queued.extend(tracks) or "import01")
    monkeypatch.setattr(wp, "_locate_local_track_file", fake_locate)
    monkeypatch.setattr(wp, "_resolve_unresolved_watched_track", fake_resolve)
    monkeypatch.setattr(wp, "_tag_track_comment", fake_tag)

    result = wp.refresh_watched_playlist("pl1")
    return result, seen, queued, files


def test_lookups_run_with_the_write_lock_free(refreshed):
    result, seen, _, _ = refreshed
    assert "error" not in result
    assert seen["locate"] == [True], "the vanished-file check ran inside a write transaction"
    # One current heal (B) plus two history rows (C, E) through the reconcile pool.
    assert seen["resolve"] == [True, True, True], "a library lookup ran inside a write transaction"


def test_tags_wait_for_their_rows_to_be_committed(refreshed):
    """A COMMENT tag lists the playlists a track is downloaded on, so the row comes first."""
    _, seen, _, _ = refreshed
    tagged = dict(seen["tag"])
    assert set(tagged) == {"Common People", "Connection", "Alright"}
    assert all(tagged.values()), f"tagged before downloaded_at was committed: {tagged}"


def test_the_diff_still_lands_every_write(refreshed, fresh_db):
    result, _, queued, files = refreshed
    assert result["new_tracks"] == 1
    assert result["missing_tracks"] == 1
    assert result["healed_history_tracks"] == 2
    assert result["removed_tracks"] == 2
    assert sorted(queued) == sorted([UPSTREAM[0], UPSTREAM[2]])

    with fresh_db() as conn:
        conn.row_factory = sqlite3.Row
        refresh_state = conn.execute(
            """SELECT refresh_state, refresh_import_id, gone_strikes, auto_paused, pause_reason
               FROM watched_playlists WHERE id = 'pl1'"""
        ).fetchone()
        rows = {
            r["title"]: r for r in conn.execute(
                "SELECT * FROM watched_playlist_tracks WHERE playlist_id = 'pl1'"
            ).fetchall()
        }

    assert tuple(refresh_state) == ("idle", "import01", 0, 0, None)
    song2, common, animal = (rows[t] for _, t in UPSTREAM)
    # Positions follow upstream order, new track included.
    assert [song2["position"], common["position"], animal["position"]] == [0, 1, 2]
    # A came back upstream and its file is gone: removal cleared, re-queued.
    assert song2["removed_at"] is None
    assert song2["downloaded_at"] is None
    # B healed from disk.
    assert common["downloaded_at"] is not None
    assert common["resolved_path"] == str(files["Common People"])
    # D inserted, waiting for its download.
    assert animal["downloaded_at"] is None
    # History: marked departed, healed, and stamped as checked.
    for _, title in HISTORY:
        assert rows[title]["removed_at"] is not None
        assert rows[title]["downloaded_at"] is not None
        assert rows[title]["library_checked_at"] is not None
        assert rows[title]["resolved_path"] == str(files[title])


def test_a_playlist_deleted_mid_refresh_stops_quietly(fresh_db, monkeypatch):
    """The lookups take as long as they take; unwatching meanwhile is not an error."""
    from ingest import watched_playlists as wp

    _seed(fresh_db)

    def delete_whilst_looking(*a, **kw):
        with fresh_db() as conn:
            conn.execute("DELETE FROM watched_playlists WHERE id = 'pl1'")
            conn.commit()
        return False, None

    monkeypatch.setattr(wp, "fetch_playlist_tracks", lambda *a, **kw: (
        list(UPSTREAM), "Britpop Chart", None, [None] * len(UPSTREAM), False,
    ))
    monkeypatch.setattr(wp, "start_bulk_import_for_tracks", lambda *a, **kw: "import01")
    monkeypatch.setattr(wp, "_locate_local_track_file", delete_whilst_looking)
    monkeypatch.setattr(wp, "_resolve_unresolved_watched_track",
                        lambda *a, **kw: (False, None, "", ""))

    result = wp.refresh_watched_playlist("pl1")

    assert result == {"error": "Playlist not found", "playlist_id": "pl1"}
