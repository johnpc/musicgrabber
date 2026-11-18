"""Watched playlist membership accounting.

A 50-track chart that churns weekly used to report hundreds of "tracks", because
every row ever seen was counted. These tests pin down the fix: departures are
recorded whatever the sync mode, so "what is in this playlist now" is answerable,
while append mode still keeps its history.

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


UPSTREAM_NOW = [("Blur", "Song 2"), ("Pulp", "Common People"), ("Oasis", "Live Forever")]
DEPARTED = [("Chumbawamba", "Tubthumping"), ("Aqua", "Barbie Girl")]


@pytest.fixture
def fresh_db(monkeypatch, tmp_path):
    """A real MusicGrabber schema on a throwaway file, with a cold pool."""
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "counts.db")
    monkeypatch.setattr(db, "_db_pool", queue.LifoQueue(maxsize=db._DB_POOL_SIZE))
    monkeypatch.setattr(db, "_db_pool_created", 0)
    monkeypatch.setattr(db, "_db_pool_lock", threading.Lock())
    db.init_db()
    return db.db_conn


def _seed(db_conn, sync_mode):
    """One playlist whose upstream has moved on, leaving two tracks behind."""
    from ingest import watched_playlists as wp

    with db_conn() as conn:
        conn.execute(
            """INSERT INTO watched_playlists (id, url, name, platform, sync_mode, make_m3u)
               VALUES ('pl1', 'https://example.test/pl', 'Britpop Chart', 'spotify', ?, 0)""",
            (sync_mode,),
        )
        for artist, title in UPSTREAM_NOW + DEPARTED:
            conn.execute(
                """INSERT INTO watched_playlist_tracks
                   (playlist_id, track_hash, artist, title, downloaded_at)
                   VALUES ('pl1', ?, ?, ?, datetime('now'))""",
                (wp.hash_track(artist, title), artist, title),
            )
        conn.commit()


def _counts(db_conn):
    """The figures the playlist card asks for, as app.py computes them."""
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        return dict(conn.execute("""
            SELECT
                (SELECT COUNT(*) FROM watched_playlist_tracks
                  WHERE playlist_id = 'pl1' AND removed_at IS NULL) AS tracked,
                (SELECT COUNT(*) FROM watched_playlist_tracks
                  WHERE playlist_id = 'pl1' AND removed_at IS NULL
                    AND downloaded_at IS NOT NULL) AS downloaded,
                (SELECT COUNT(*) FROM watched_playlist_tracks
                  WHERE playlist_id = 'pl1' AND removed_at IS NOT NULL) AS departed
        """).fetchall()[0])


def _refresh(monkeypatch, upstream, warning=None, partial=None):
    """Run one refresh with the upstream fetch and downloading stubbed out."""
    from ingest import watched_playlists as wp

    from platforms.base import PlaylistRead

    partial = bool(warning) if partial is None else partial
    monkeypatch.setattr(wp, "fetch_playlist_tracks", lambda *a, **kw: PlaylistRead(
        list(upstream), "Britpop Chart", warning, [None] * len(upstream), partial=partial,
    ))
    monkeypatch.setattr(wp, "start_bulk_import_for_tracks", lambda *a, **kw: "import01")
    monkeypatch.setattr(wp, "_locate_local_track_file", lambda *a, **kw: (True, None))
    monkeypatch.setattr(wp, "_resolve_unresolved_watched_track", lambda *a, **kw: (False, None, "", ""))
    monkeypatch.setattr(wp, "_tag_track_comment", lambda *a, **kw: None)
    return wp.refresh_watched_playlist("pl1")


@pytest.mark.parametrize("sync_mode", ["mirror", "append"])
def test_departures_are_recorded_in_both_sync_modes(fresh_db, monkeypatch, sync_mode):
    """The count of live rows must equal the upstream playlist, not its whole history."""
    _seed(fresh_db, sync_mode)
    assert _counts(fresh_db) == {"tracked": 5, "downloaded": 5, "departed": 0}

    _refresh(monkeypatch, UPSTREAM_NOW)

    counts = _counts(fresh_db)
    assert counts["tracked"] == len(UPSTREAM_NOW), "card must show the playlist, not its archive"
    assert counts["departed"] == len(DEPARTED)
    assert counts["downloaded"] <= counts["tracked"], "158 downloaded of 150 tracks is nobody's idea of maths"


@pytest.mark.parametrize("sync_mode", ["mirror", "append"])
def test_last_track_count_agrees_with_the_live_rows(fresh_db, monkeypatch, sync_mode):
    _seed(fresh_db, sync_mode)
    _refresh(monkeypatch, UPSTREAM_NOW)

    with fresh_db() as conn:
        upstream = conn.execute(
            "SELECT last_track_count FROM watched_playlists WHERE id = 'pl1'"
        ).fetchall()[0][0]
    assert upstream == _counts(fresh_db)["tracked"] == len(UPSTREAM_NOW)


def test_a_returning_track_loses_its_departure_mark(fresh_db, monkeypatch):
    """Charts recycle. A track that comes back counts as present again, both modes."""
    _seed(fresh_db, "append")
    _refresh(monkeypatch, UPSTREAM_NOW)
    assert _counts(fresh_db)["departed"] == len(DEPARTED)

    _refresh(monkeypatch, UPSTREAM_NOW + DEPARTED[:1])

    counts = _counts(fresh_db)
    assert counts["tracked"] == len(UPSTREAM_NOW) + 1
    assert counts["departed"] == len(DEPARTED) - 1


@pytest.mark.parametrize("sync_mode", ["mirror", "append"])
def test_a_warned_refresh_keeps_tracks_until_a_complete_read(fresh_db, monkeypatch, sync_mode):
    """An embed's missing tail must not become a row of upstream departures."""
    _seed(fresh_db, sync_mode)
    new_track = ("Elastica", "Connection")

    result = _refresh(monkeypatch, UPSTREAM_NOW + [new_track], warning="Only part of the playlist was read.")

    assert result["removed_tracks"] == 0
    assert result["new_tracks"] == result["queued"] == 1
    assert "Existing tracks have been kept" in result["warning"]
    assert _counts(fresh_db) == {"tracked": 6, "downloaded": 5, "departed": 0}
    with fresh_db() as conn:
        assert conn.execute("SELECT last_track_count FROM watched_playlists WHERE id = 'pl1'").fetchone()[0] == 6

    # Once the full list confirms the departures, both modes can record them.
    result = _refresh(monkeypatch, UPSTREAM_NOW + [new_track])

    assert not result.get("warning")
    assert result["removed_tracks"] == len(DEPARTED)
    assert _counts(fresh_db)["departed"] == len(DEPARTED)


def test_a_partial_read_does_not_revive_previously_departed_tracks(fresh_db, monkeypatch):
    _seed(fresh_db, "mirror")
    _refresh(monkeypatch, UPSTREAM_NOW)

    _refresh(monkeypatch, UPSTREAM_NOW[:1], warning="Partial playlist.")

    assert _counts(fresh_db) == {"tracked": 3, "downloaded": 3, "departed": 2}


def test_a_name_only_warning_still_records_confirmed_departures(fresh_db, monkeypatch):
    """A complete Qobuz read can warn only because the playlist name is missing."""
    _seed(fresh_db, "mirror")

    result = _refresh(monkeypatch, UPSTREAM_NOW, warning="Playlist name unavailable.", partial=False)

    assert result["removed_tracks"] == len(DEPARTED)
    assert result["warning"] == "Playlist name unavailable."
    assert _counts(fresh_db)["departed"] == len(DEPARTED)


def test_a_partial_flag_without_a_warning_still_protects_tracks(fresh_db, monkeypatch):
    _seed(fresh_db, "mirror")

    result = _refresh(monkeypatch, UPSTREAM_NOW, partial=True)

    assert result["removed_tracks"] == 0
    assert "Only part of the playlist could be read" in result["warning"]
    assert _counts(fresh_db)["tracked"] == 5


def test_fifty_track_fallback_keeps_the_whole_mirror_m3u(fresh_db, monkeypatch, tmp_path):
    """Reproduce the actual failure: tracks 51 onwards vanished from the M3U."""
    from downloads import m3u
    from ingest import watched_playlists as wp

    tracks = [("Test Artist", f"Song {i:02}") for i in range(55)]
    _seed(fresh_db, "mirror")
    with fresh_db() as conn:
        conn.execute("DELETE FROM watched_playlist_tracks WHERE playlist_id = 'pl1'")
        conn.execute("UPDATE watched_playlists SET make_m3u = 1 WHERE id = 'pl1'")
        for position, (artist, title) in enumerate(tracks):
            audio_file = tmp_path / f"{artist} - {title}.flac"
            audio_file.write_bytes(b"test audio")
            conn.execute(
                """INSERT INTO watched_playlist_tracks
                   (playlist_id, track_hash, artist, title, position, downloaded_at, resolved_path)
                   VALUES ('pl1', ?, ?, ?, ?, datetime('now'), ?)""",
                (wp.hash_track(artist, title), artist, title, position, str(audio_file)),
            )
        conn.commit()
    monkeypatch.setattr(m3u, "get_singles_dir", lambda **kw: tmp_path)
    monkeypatch.setattr(m3u, "_tag_track_comment", lambda *a, **kw: None)

    result = _refresh(monkeypatch, tracks[:50], warning="Tidal embed only shows the first 50 tracks.")

    playlist_file = tmp_path / "Britpop Chart.m3u"
    entries = [line for line in playlist_file.read_text().splitlines() if line and not line.startswith("#")]
    assert result["removed_tracks"] == 0
    assert len(entries) == 55
    assert "Song 54.flac" in entries[-1]

    # A complete read containing the same 50 tracks really does remove the tail.
    result = _refresh(monkeypatch, tracks[:50])
    entries = [line for line in playlist_file.read_text().splitlines() if line and not line.startswith("#")]
    assert result["removed_tracks"] == 5
    assert len(entries) == 50
