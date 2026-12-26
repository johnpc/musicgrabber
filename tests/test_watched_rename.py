"""Renaming a watched playlist (GitLab #110): the card and the M3U take the new
name, the folder keeps the source's, and nobody else's playlist file gets flattened."""

import queue
import threading
from types import SimpleNamespace

import pytest

from core import constants, db

pytest.importorskip("fastapi")


@pytest.fixture
def library(monkeypatch, tmp_path):
    """A fresh database through init_db (so migration v29 has to survive v1's
    table rebuild), and a Playlists folder in tmp_path."""
    monkeypatch.setattr(constants, "DB_PATH", tmp_path / "rename.db")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "rename.db")
    monkeypatch.setattr(db, "_DB_POOL_SIZE", 4)
    monkeypatch.setattr(db, "_db_pool", queue.LifoQueue(maxsize=4))
    monkeypatch.setattr(db, "_db_pool_created", 0)
    monkeypatch.setattr(db, "_db_pool_lock", threading.Lock())
    db.init_db()

    from downloads import m3u
    from routes import watched_playlists as routes
    playlists = tmp_path / "Playlists"
    playlists.mkdir()
    monkeypatch.setattr(m3u, "get_playlists_dir", lambda user_id=None: playlists)
    monkeypatch.setattr(m3u, "get_singles_dir", lambda user_id=None: tmp_path / "Singles")
    real_get_setting = m3u.get_setting
    monkeypatch.setattr(m3u, "get_setting", lambda key, default=None, user_id=None:
                        str(tmp_path) if key == "music_dir" else real_get_setting(key, default, user_id=user_id))
    monkeypatch.setattr(m3u, "set_file_permissions", lambda *a, **k: None)
    monkeypatch.setattr(m3u, "_tag_track_comment", lambda *a, **k: None)
    monkeypatch.setattr(routes, "wake_scheduler", lambda: None)
    return SimpleNamespace(dir=playlists, m3u=m3u, routes=routes)


def _watch(playlist_id, name, custom_name=None, make_m3u=1):
    with db.db_conn() as conn:
        conn.execute(
            """INSERT INTO watched_playlists
               (id, url, name, custom_name, platform, make_m3u, use_playlists_dir, user_id)
               VALUES (?, ?, ?, ?, 'spotify', ?, 1, NULL)""",
            (playlist_id, f"https://example.test/{playlist_id}", name, custom_name, make_m3u),
        )
        conn.commit()


def _rename(library, playlist_id, custom_name):
    from core.models import WatchedPlaylistUpdate
    request = SimpleNamespace(state=SimpleNamespace(user_id=None, is_admin=True, user={"role": "admin"}))
    return library.routes.update_watched_playlist(
        playlist_id, WatchedPlaylistUpdate(custom_name=custom_name), request)["playlist"]


def test_rename_carries_the_m3u_over_and_back_again(library):
    _watch("pl", "Weekly Mix")
    old = library.dir / "Weekly Mix.m3u"
    old.write_text("#EXTM3U\nWeekly Mix/Track.mp3\n")

    assert _rename(library, "pl", "  DJ Shadow picks ")["custom_name"] == "DJ Shadow picks"
    new = library.dir / "DJ Shadow picks.m3u"
    assert not old.exists()
    assert new.read_text() == "#EXTM3U\nWeekly Mix/Track.mp3\n", "entries stay relative to the same folder"

    assert _rename(library, "pl", "")["custom_name"] is None
    assert old.exists() and not new.exists()


def test_renaming_to_its_own_name_is_no_rename_at_all(library):
    _watch("pl", "Weekly Mix", custom_name="Old label")
    (library.dir / "Old label.m3u").write_text("#EXTM3U\n")
    assert _rename(library, "pl", "Weekly Mix")["custom_name"] is None
    assert (library.dir / "Weekly Mix.m3u").exists()


def test_rename_refuses_to_flatten_a_playlist_made_by_hand(library):
    from fastapi import HTTPException
    _watch("pl", "Weekly Mix")
    (library.dir / "Weekly Mix.m3u").write_text("#EXTM3U\nWeekly Mix/Track.mp3\n")
    mine = library.dir / "Road Trip.m3u"
    mine.write_text("#EXTM3U\nmy/own/choice.flac\n")

    with pytest.raises(HTTPException) as refused:
        _rename(library, "pl", "Road Trip")

    assert refused.value.status_code == 409
    assert mine.read_text() == "#EXTM3U\nmy/own/choice.flac\n"
    assert (library.dir / "Weekly Mix.m3u").exists()
    with db.db_conn() as conn:
        assert conn.execute("SELECT custom_name FROM watched_playlists WHERE id = 'pl'").fetchone()[0] is None


def test_a_name_with_nothing_filename_safe_left_is_refused(library):
    from fastapi import HTTPException
    _watch("pl", "Weekly Mix")
    with pytest.raises(HTTPException) as refused:
        _rename(library, "pl", '???//"')
    assert refused.value.status_code == 400


def test_an_m3u_shared_with_a_same_named_playlist_stays_for_that_one(library, monkeypatch):
    _watch("a", "Chill")
    _watch("b", "Chill")
    shared = library.dir / "Chill.m3u"
    shared.write_text("#EXTM3U\nChill/Track.mp3\n")
    rebuilt = []
    monkeypatch.setattr(library.routes, "rebuild_watched_playlist_m3u",
                        lambda playlist_id, *a, **k: rebuilt.append(playlist_id))

    _rename(library, "a", "Chill (Saturday)")

    assert shared.read_text() == "#EXTM3U\nChill/Track.mp3\n"
    assert rebuilt == ["a"], "the renamed one is written afresh rather than stealing the file"


def test_with_m3u_off_a_rename_touches_no_files(library):
    _watch("pl", "Weekly Mix", make_m3u=0)
    leftover = library.dir / "Weekly Mix.m3u"
    leftover.write_text("#EXTM3U\n")
    _rename(library, "pl", "Somebody else's file name")
    assert leftover.exists()
    assert not (library.dir / "Somebody else's file name.m3u").exists()


def test_downloads_land_in_the_source_folder_and_the_renamed_m3u(library):
    _watch("pl", "Weekly Mix", custom_name="DJ Shadow picks")
    track = library.dir / "Weekly Mix" / "Artist - Song.mp3"
    track.parent.mkdir()
    track.write_bytes(b"not really audio")
    with db.db_conn() as conn:
        conn.execute(
            """INSERT INTO watched_playlist_tracks
               (playlist_id, track_hash, artist, title, downloaded_at, resolved_path, position)
               VALUES ('pl', 'h', 'Artist', 'Song', datetime('now'), ?, 0)""",
            (str(track),),
        )
        conn.commit()

    # A job carries the source's name, which is what its folder is called.
    library.m3u._append_to_physical_m3u(track, "Weekly Mix", use_playlists_dir=True)
    assert not (library.dir / "Weekly Mix.m3u").exists()
    assert (library.dir / "DJ Shadow picks.m3u").read_text().splitlines()[1:] == ["Weekly Mix/Artist - Song.mp3"]

    (library.dir / "DJ Shadow picks.m3u").unlink()
    written = library.m3u.rebuild_watched_playlist_m3u("pl", "Weekly Mix", use_playlists_dir=True)
    assert written == library.dir / "DJ Shadow picks.m3u"
    assert written.read_text().splitlines()[1:] == ["Weekly Mix/Artist - Song.mp3"]
    assert not (library.dir / "Weekly Mix.m3u").exists()


def test_the_comment_tag_uses_the_name_it_goes_by(library):
    _watch("pl", "Weekly Mix", custom_name="DJ Shadow picks")
    with db.db_conn() as conn:
        conn.execute(
            """INSERT INTO watched_playlist_tracks
               (playlist_id, track_hash, artist, title, downloaded_at)
               VALUES ('pl', 'h', 'Artist', 'Song', datetime('now'))""")
        conn.commit()
        assert library.m3u._all_playlist_names_for_track(conn, "Artist", "Song") == ["DJ Shadow picks"]
