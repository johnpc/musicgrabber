"""Playlist snapshots (Karl, room #261, option A in #268/#272).

Just before a watched playlist's M3U is rewritten, what it held is kept, but
only when the rewrite drops or reorders tracks: downloads landing add tracks
and are not worth a version each.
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


@pytest.fixture
def music(monkeypatch, tmp_path):
    """A real schema on a throwaway file, and a music folder with a Singles folder in it."""
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "snapshots.db")
    monkeypatch.setattr(db, "_db_pool", queue.LifoQueue(maxsize=db._DB_POOL_SIZE))
    monkeypatch.setattr(db, "_db_pool_created", 0)
    monkeypatch.setattr(db, "_db_pool_lock", threading.Lock())
    db.init_db()
    from core import settings
    root = tmp_path / "music"
    (root / "Singles").mkdir(parents=True)
    settings.set_setting("music_dir", str(root))
    from downloads import m3u
    monkeypatch.setattr(m3u, "get_singles_dir", lambda user_id=None: root / "Singles")
    monkeypatch.setattr(m3u, "_tag_track_comment", lambda *a, **kw: None)
    monkeypatch.setattr(m3u, "library_problem", lambda: None)
    with db.db_conn() as conn:
        conn.execute(
            """INSERT INTO watched_playlists (id, url, name, platform, sync_mode, make_m3u)
               VALUES ('pl1', 'https://example.test/pl', 'Daily Jams', 'listenbrainz', 'mirror', 1)""")
        conn.commit()
    return root


def _track(root, title, position):
    path = root / "Singles" / f"Artist - {title}.flac"
    path.write_bytes(b"not really audio")
    with db.db_conn() as conn:
        conn.execute(
            """INSERT INTO watched_playlist_tracks
               (playlist_id, track_hash, artist, title, downloaded_at, resolved_path, position)
               VALUES ('pl1', ?, 'Artist', ?, datetime('now'), ?, ?)""",
            (title.lower(), title, str(path), position))
        conn.commit()


def _rebuild():
    from downloads import m3u
    return m3u.rebuild_watched_playlist_m3u("pl1", "Daily Jams", sync_mode="mirror")


def _kept():
    from library import playlist_snapshots
    return [playlist_snapshots.get(None, v["id"])["paths"] for v in playlist_snapshots.versions(None, "Singles/Daily Jams.m3u")]


def test_a_version_is_kept_when_tracks_leave_or_move_but_not_when_they_arrive(music):
    for position, title in enumerate(["One", "Two", "Three"], start=1):
        _track(music, title, position)
    assert _rebuild().name == "Daily Jams.m3u"
    assert _kept() == [], "nothing was there before the first write"

    # A download landing adds a track and takes none away: no version.
    _track(music, "Four", 4)
    _rebuild()
    assert _kept() == []

    # The next issue drops a track: yesterday's list is kept, as library paths.
    with db.db_conn() as conn:
        conn.execute("UPDATE watched_playlist_tracks SET removed_at = datetime('now') WHERE title = 'Two'")
        conn.commit()
    _rebuild()
    yesterday = [f"Singles/Artist - {t}.flac" for t in ("One", "Two", "Three", "Four")]
    assert _kept() == [yesterday]

    # A reorder with nothing removed is a change worth keeping too.
    with db.db_conn() as conn:
        conn.execute("UPDATE watched_playlist_tracks SET position = 0 WHERE title = 'Four'")
        conn.commit()
    _rebuild()
    reordered_from = [f"Singles/Artist - {t}.flac" for t in ("One", "Three", "Four")]
    assert _kept() == [reordered_from, yesterday], "newest first"

    # Rebuilding the same thing again keeps nothing new.
    _rebuild()
    assert len(_kept()) == 2


def test_only_the_newest_versions_are_kept(music, monkeypatch):
    from library import playlist_snapshots
    monkeypatch.setattr(playlist_snapshots, "KEEP", 2)
    for position, title in enumerate(["One", "Two", "Three", "Four"], start=1):
        _track(music, title, position)
    _rebuild()
    for title in ("One", "Two", "Three"):
        with db.db_conn() as conn:
            conn.execute("UPDATE watched_playlist_tracks SET removed_at = datetime('now') WHERE title = ?", (title,))
            conn.commit()
        _rebuild()
    kept = _kept()
    assert len(kept) == 2
    assert kept[0] == ["Singles/Artist - Three.flac", "Singles/Artist - Four.flac"]


def test_a_deleted_watch_takes_its_versions_with_it(music):
    for position, title in enumerate(["One", "Two"], start=1):
        _track(music, title, position)
    _rebuild()
    with db.db_conn() as conn:
        conn.execute("UPDATE watched_playlist_tracks SET removed_at = datetime('now') WHERE title = 'One'")
        conn.commit()
    _rebuild()
    assert len(_kept()) == 1
    with db.db_conn() as conn:
        conn.execute("DELETE FROM watched_playlist_tracks WHERE playlist_id = 'pl1'")
        conn.execute("DELETE FROM watched_playlists WHERE id = 'pl1'")
        conn.commit()
    assert _kept() == []


def test_a_version_that_cannot_be_kept_never_stops_the_rebuild(music, monkeypatch):
    from library import playlist_snapshots
    for position, title in enumerate(["One", "Two"], start=1):
        _track(music, title, position)
    _rebuild()
    with db.db_conn() as conn:
        conn.execute("UPDATE watched_playlist_tracks SET removed_at = datetime('now') WHERE title = 'One'")
        conn.commit()

    def broken():
        raise RuntimeError("database on holiday")

    monkeypatch.setattr(playlist_snapshots, "db_conn", broken)
    written = _rebuild()
    assert "Two" in written.read_text() and "One" not in written.read_text()


def test_the_player_lists_versions_and_plays_one_with_gone_files_counted(music, monkeypatch):
    from routes import player
    for position, title in enumerate(["One", "Two", "Three"], start=1):
        _track(music, title, position)
    _rebuild()
    with db.db_conn() as conn:
        conn.execute("UPDATE watched_playlist_tracks SET removed_at = datetime('now') WHERE title = 'Three'")
        conn.commit()
    _rebuild()

    request = SimpleNamespace(state=SimpleNamespace(user_id=None, user={"role": "admin"}))
    listed = player.playlist_versions(request, path="Singles/Daily Jams.m3u")["versions"]
    assert [(v["name"], v["entries"]) for v in listed] == [("Daily Jams", 3)]

    # "Two" has since left the library: it is counted, not played.
    monkeypatch.setattr(player.library_index, "tracks_by_path", lambda root, rels, **_: {
        rel: {"path": rel} for rel in rels if "Two" not in rel})
    version = player.playlist_version(listed[0]["id"], request)
    assert [t["path"] for t in version["tracks"]] == ["Singles/Artist - One.flac", "Singles/Artist - Three.flac"]
    assert version["skipped"] == 1

    # Another account cannot see it, or open it by number.
    someone = SimpleNamespace(state=SimpleNamespace(user_id="someone-else", user={"role": "admin"}))
    assert player.playlist_versions(someone, path="Singles/Daily Jams.m3u")["versions"] == []
    with pytest.raises(HTTPException) as refused:
        player.playlist_version(listed[0]["id"], someone)
    assert refused.value.status_code == 404


@pytest.fixture
def mixes(music, monkeypatch):
    """An ordinary playlist (no watch behind it) in a Playlists folder, three tracks to hand."""
    from library import playlist_files as pf
    playlists = music / "Playlists"
    playlists.mkdir()
    for title in ("One", "Two", "Three"):
        (music / "Singles" / f"{title}.flac").write_bytes(b"x")
    monkeypatch.setattr(pf, "get_playlists_dir", lambda user_id=None: playlists)
    monkeypatch.setattr(pf, "_invalidate_routing_list", lambda user_id: None)
    monkeypatch.setattr(pf.library_index, "describe_files", lambda paths: {})
    monkeypatch.setattr(pf.library_index, "playlist_paths", lambda root: [])
    (playlists / "Mix.m3u").write_text("#EXTM3U\n../Singles/One.flac\n../Singles/Two.flac\n")
    return pf


def _mix_versions():
    from library import playlist_snapshots
    return [playlist_snapshots.get(None, v["id"])["paths"] for v in playlist_snapshots.versions(None, "Playlists/Mix.m3u")]


def _save(pf, picks, **kwargs):
    return pf.save_playlist(None, "Playlists/Mix.m3u", pf.read_playlist(None, "Playlists/Mix.m3u")["mtime_ns"], picks, **kwargs)


def test_an_edit_that_drops_or_reorders_keeps_the_playlist_it_replaced(mixes):
    _save(mixes, [{"index": 0}, {"index": 1}, {"file": "Singles/Three.flac"}])
    assert _mix_versions() == []  # an addition loses nothing
    _save(mixes, [{"index": 0}, {"index": 1}, {"index": 2}])
    assert _mix_versions() == []  # nor does saving it unchanged
    _save(mixes, [{"index": 2}, {"index": 0}])
    assert _mix_versions() == [["Singles/One.flac", "Singles/Two.flac", "Singles/Three.flac"]]


def test_keep_version_keeps_it_even_for_an_addition(mixes):
    _save(mixes, [{"index": 0}, {"index": 1}, {"file": "Singles/Three.flac"}], keep_version=True)
    assert _mix_versions() == [["Singles/One.flac", "Singles/Two.flac"]]
    from library import playlist_snapshots
    assert playlist_snapshots.counts(None) == {"Playlists/Mix.m3u": 1}


def test_an_older_database_lets_ordinary_playlists_keep_versions_and_loses_none(music):
    with db.db_conn() as conn:
        conn.execute("DROP TABLE watched_playlist_snapshots")
        conn.execute("""CREATE TABLE watched_playlist_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            playlist_id TEXT NOT NULL REFERENCES watched_playlists(id) ON DELETE CASCADE,
            user_id TEXT, m3u_path TEXT NOT NULL, name TEXT NOT NULL, paths TEXT NOT NULL,
            taken_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
        conn.execute("""INSERT INTO watched_playlist_snapshots (id, playlist_id, m3u_path, name, paths)
                        VALUES (7, 'pl1', 'Singles/Daily Jams.m3u', 'Daily Jams', '["Singles/Old.flac"]')""")
        conn.commit()
    db.init_db()
    with db.db_conn() as conn:
        conn.execute("""INSERT INTO watched_playlist_snapshots (playlist_id, m3u_path, name, paths)
                        VALUES (NULL, 'Playlists/Mix.m3u', 'Mix', '[]')""")
        conn.commit()
        rows = conn.execute("SELECT id, playlist_id FROM watched_playlist_snapshots ORDER BY id").fetchall()
        assert [tuple(r) for r in rows][0] == (7, "pl1") and rows[1][1] is None
        conn.execute("DELETE FROM watched_playlists WHERE id = 'pl1'")
        conn.commit()
        # The cascade still holds: a deleted watch takes its versions, not other playlists'.
        assert [r[0] for r in conn.execute("SELECT m3u_path FROM watched_playlist_snapshots")] == ["Playlists/Mix.m3u"]
