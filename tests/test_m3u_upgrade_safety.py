"""Playlists survive upgrades and each other (code review P4, P5, P7).

P4: an upgrade only repoints the playlist lines that really resolve to the file
it replaced, leaves every other byte alone, and only looks where playlists live.
P5: whole-file M3U writes are atomic, and appends and rebuilds of one file take
turns. P7: a format-changing upgrade will not flatten a sibling that is already
there, and quarantine names cannot collide.
"""

import os
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from package_view import downloads
from downloads import m3u as m3u_mod
from library import playlist_files as pf
from library import upgrades

# The real-audio harness for perform_upgrade lives with its own tests.
from test_perform_upgrade import upgrade  # noqa: F401  (a pytest fixture)


# ---------------------------------------------------------------------------
# P4: _fix_m3u_references
# ---------------------------------------------------------------------------

@pytest.fixture
def wp_conn(monkeypatch):
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE watched_playlists (id TEXT, user_id TEXT, custom_subdir TEXT)")
    conn.execute("CREATE TABLE bulk_imports (id TEXT, user_id TEXT, custom_subdir TEXT)")

    @contextmanager
    def fake_db_conn():
        yield conn

    monkeypatch.setattr(upgrades, "db_conn", fake_db_conn)
    return conn


@pytest.fixture
def library(tmp_path, monkeypatch, wp_conn):
    music = tmp_path / "music"
    singles = music / "Singles"
    playlists = music / "Playlists"
    for d in (singles / "Artist", singles / "Other", playlists, music / "Elsewhere"):
        d.mkdir(parents=True)

    monkeypatch.setattr(upgrades, "get_setting", lambda key, default="", user_id=None: str(music))
    monkeypatch.setattr(upgrades, "get_playlists_dir", lambda user_id=None: playlists)
    monkeypatch.setattr(upgrades, "get_singles_dir", lambda user_id=None: singles)
    monkeypatch.setattr(pf, "set_file_permissions", lambda path: None)
    monkeypatch.setattr(m3u_mod, "set_file_permissions", lambda path: None)
    monkeypatch.setattr("core.settings.get_setting", lambda key, default="", user_id=None: str(music))
    return music


def _swap_files(music):
    """Home.mp3 has just been upgraded to Home.flac; its namesakes have not."""
    old = music / "Singles" / "Artist" / "Home.mp3"
    new = music / "Singles" / "Artist" / "Home.flac"
    new.write_bytes(b"x")
    (music / "Singles" / "Other" / "Home.mp3").write_bytes(b"x")
    (music / "Singles" / "Artist" / "The Home.mp3").write_bytes(b"x")
    return old, new


def test_only_lines_that_resolve_to_the_upgraded_file_change(library):
    old, new = _swap_files(library)
    m3u = library / "Playlists" / "Mix.m3u"
    m3u.write_bytes(
        b"#EXTM3U\n#EXTINF:1,Home.mp3\n../Singles/Artist/Home.mp3\n"
        b"../Singles/Other/Home.mp3\n../Singles/Artist/The Home.mp3\n"
    )
    upgrades._fix_m3u_references(None, old, new)
    assert m3u.read_bytes() == (
        b"#EXTM3U\n#EXTINF:1,Home.mp3\n../Singles/Artist/Home.flac\n"
        b"../Singles/Other/Home.mp3\n../Singles/Artist/The Home.mp3\n"
    )


def test_replacement_preview_counts_the_same_entries_without_writing(library):
    old, new = _swap_files(library)
    playlist = library / "Playlists" / "Mix.m3u"
    original = f"#EXTM3U\n../Singles/Artist/Home.mp3\nfile://{old}\n../Singles/Other/Home.mp3\n"
    playlist.write_text(original)
    (library / "Playlists" / "Unrelated.m3u").write_text("../Singles/Other/Home.mp3\n")

    assert upgrades.playlists_referencing_track(None, old) == [
        {"path": "Playlists/Mix.m3u", "name": "Mix", "entries": 2},
    ]
    assert playlist.read_text() == original
    upgrades._fix_m3u_references(None, old, new)
    assert playlist.read_text().count("Home.flac") == 2
    assert upgrades.playlists_referencing_track(None, old) == []


def test_entry_style_survives_and_untouched_bytes_go_back_exactly(library):
    old, new = _swap_files(library)
    m3u = library / "Playlists" / "Mix.m3u"
    absolute = str(old).encode()
    raw = (
        b"\xef\xbb\xbf#EXTM3U\r\n../Singles/Artist/Caf\xe9.mp3\r\n"   # BOM, CRLF, a Latin-1 name
        + absolute + b"\r\n\r\n..\\Singles\\Artist\\Home.mp3\r\n"
    )
    m3u.write_bytes(raw)
    upgrades._fix_m3u_references(None, old, new)
    expected = raw.replace(absolute, str(new).encode()).replace(b"Artist\\Home.mp3", b"Artist\\Home.flac")
    assert m3u.read_bytes() == expected


def test_an_accented_entry_in_a_latin1_m3u_is_repointed_in_latin1(library):
    old = library / "Singles" / "Artist" / "Café.mp3"
    new = library / "Singles" / "Artist" / "Café.flac"
    new.write_bytes(b"x")
    m3u = library / "Playlists" / "Mix.m3u"
    m3u.write_bytes(b"#EXTM3U\n../Singles/Artist/Caf\xe9.mp3\n")
    upgrades._fix_m3u_references(None, old, new)
    assert m3u.read_bytes() == b"#EXTM3U\n../Singles/Artist/Caf\xe9.flac\n"


def test_a_file_url_entry_is_repointed_and_requoted(library):
    old, new = _swap_files(library)
    m3u = library / "Playlists" / "Mix.m3u"
    m3u.write_bytes(f"#EXTM3U\nfile://{old}\n".encode())
    upgrades._fix_m3u_references(None, old, new)
    assert m3u.read_text() == f"#EXTM3U\nfile://{new}\n"


def test_an_m3u_with_nothing_to_change_is_not_rewritten(library):
    old, new = _swap_files(library)
    m3u = library / "Playlists" / "Mix.m3u"
    m3u.write_bytes(b"#EXTM3U\n../Singles/Other/Home.mp3\n")
    before = m3u.stat().st_mtime_ns
    upgrades._fix_m3u_references(None, old, new)
    assert m3u.stat().st_mtime_ns == before


def test_playlist_singles_album_and_custom_folders_are_all_checked(library, wp_conn):
    old, new = _swap_files(library)
    custom = library / "Mixes" / "Gym"
    custom.mkdir(parents=True)
    wp_conn.execute("INSERT INTO watched_playlists VALUES ('p1', NULL, 'Mixes/Gym')")
    nested = library / "Playlists" / "Rock"
    nested.mkdir()
    places = {
        library / "Playlists" / "a.m3u": "../Singles/Artist/Home.mp3",
        nested / "b.m3u": "../../Singles/Artist/Home.mp3",
        library / "Singles" / "c.m3u": "Artist/Home.mp3",
        old.parent / "d.m3u": "Home.mp3",
        custom / "e.m3u": "../../Singles/Artist/Home.mp3",
    }
    for path, line in places.items():
        path.write_text(f"#EXTM3U\n{line}\n")
    upgrades._fix_m3u_references(None, old, new)
    for path, line in places.items():
        assert path.read_text() == f"#EXTM3U\n{line[:-3]}flac\n", path


def test_a_bulk_imports_custom_folder_is_checked_for_its_own_user_only(library, wp_conn):
    old, new = _swap_files(library)
    mine = library / "Imports" / "Mine"
    shared = library / "Imports" / "Shared"
    theirs = library / "Imports" / "Theirs"
    for d in (mine, shared, theirs):
        d.mkdir(parents=True)
    wp_conn.execute("INSERT INTO bulk_imports VALUES ('b1', 'me', 'Imports/Mine')")
    wp_conn.execute("INSERT INTO bulk_imports VALUES ('b2', NULL, 'Imports/Shared')")
    wp_conn.execute("INSERT INTO bulk_imports VALUES ('b3', 'someone-else', 'Imports/Theirs')")
    line = "../../Singles/Artist/Home.mp3"
    for folder in (mine, shared, theirs):
        (folder / "Import.m3u").write_text(f"#EXTM3U\n{line}\n")
    upgrades._fix_m3u_references("me", old, new)
    assert (mine / "Import.m3u").read_text() == "#EXTM3U\n../../Singles/Artist/Home.flac\n"
    assert (shared / "Import.m3u").read_text() == "#EXTM3U\n../../Singles/Artist/Home.flac\n"
    assert (theirs / "Import.m3u").read_text() == f"#EXTM3U\n{line}\n"


def test_the_rest_of_the_library_is_not_walked(library):
    old, new = _swap_files(library)
    stray = library / "Elsewhere" / "stray.m3u"
    stray.write_text("#EXTM3U\n../Singles/Artist/Home.mp3\n")
    upgrades._fix_m3u_references(None, old, new)
    assert stray.read_text() == "#EXTM3U\n../Singles/Artist/Home.mp3\n"


def test_an_unchanged_filename_is_a_no_op(library, monkeypatch):
    monkeypatch.setattr(upgrades, "_m3u_files_to_check",
                        lambda *a: pytest.fail("should not look for playlists"))
    p = library / "Singles" / "Artist" / "Home.mp3"
    upgrades._fix_m3u_references(None, p, p)


# ---------------------------------------------------------------------------
# P5: atomic, serialised M3U writes
# ---------------------------------------------------------------------------

@pytest.fixture
def writer(tmp_path, monkeypatch):
    music = tmp_path / "music"
    singles = music / "Singles"
    singles.mkdir(parents=True)
    monkeypatch.setattr(m3u_mod, "set_file_permissions", lambda path: None)
    monkeypatch.setattr(downloads, "get_setting", lambda key, default="", user_id=None: str(music))
    monkeypatch.setattr(m3u_mod, "_watched_playlist_m3u_disabled", lambda name, uid: False)
    monkeypatch.setattr(m3u_mod, "get_playlists_dir", lambda user_id=None: None)
    monkeypatch.setattr(m3u_mod, "get_singles_dir", lambda user_id=None: singles)
    return singles


def test_write_m3u_replaces_whole_and_leaves_no_temp_file(writer):
    target = writer / "Mix.m3u"
    target.write_text("old\n")
    m3u_mod.write_m3u(target, ["#EXTM3U", "a.mp3"])
    assert target.read_text() == "#EXTM3U\na.mp3\n"
    assert [p.name for p in writer.iterdir()] == ["Mix.m3u"]


def test_a_failed_rebuild_keeps_the_old_playlist(writer, monkeypatch):
    target = writer / "Mix.m3u"
    target.write_text("#EXTM3U\nprecious.mp3\n")

    def boom(src, dst):
        raise OSError("disk said no")

    monkeypatch.setattr(m3u_mod.os, "replace", boom)
    with pytest.raises(OSError):
        m3u_mod.write_m3u(target, ["#EXTM3U", "new.mp3"])
    assert target.read_text() == "#EXTM3U\nprecious.mp3\n"
    assert [p.name for p in writer.iterdir()] == ["Mix.m3u"]


def test_the_lock_is_per_resolved_path(writer):
    a = m3u_mod.m3u_lock(writer / "Mix.m3u")
    assert a is m3u_mod.m3u_lock(writer / "x" / ".." / "Mix.m3u")
    assert a is not m3u_mod.m3u_lock(writer / "Other.m3u")


def test_an_append_waits_for_a_rebuild_in_progress(writer):
    target = writer / "Mix.m3u"
    track = writer / "Artist" / "One.mp3"
    track.parent.mkdir()
    track.write_bytes(b"x")
    done = threading.Event()

    def append():
        m3u_mod._append_to_physical_m3u(track, "Mix", False)
        done.set()

    with m3u_mod.m3u_lock(target):
        t = threading.Thread(target=append)
        t.start()
        time.sleep(0.2)
        assert not done.is_set()
        assert not target.exists()
    t.join(timeout=5)
    assert done.is_set()
    assert target.read_text() == "#EXTM3U\nArtist/One.mp3\n"


def test_racing_appends_write_one_header_and_no_duplicates(writer):
    tracks = []
    for n in range(4):
        track = writer / "Artist" / f"T{n}.mp3"
        track.parent.mkdir(exist_ok=True)
        track.write_bytes(b"x")
        tracks.append(track)
    gate = threading.Barrier(12)

    def append(track):
        gate.wait()
        m3u_mod._append_to_physical_m3u(track, "Mix", False)

    threads = [threading.Thread(target=append, args=(tracks[i % 4],)) for i in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    lines = (writer / "Mix.m3u").read_text().splitlines()
    assert lines.count("#EXTM3U") == 1
    assert lines[0] == "#EXTM3U"
    assert sorted(lines[1:]) == [f"Artist/T{n}.mp3" for n in range(4)]


def test_the_album_m3u_rebuild_goes_through_the_atomic_writer(writer):
    album = writer / "Artist" / "Album"
    album.mkdir(parents=True)
    (album / "01 One.mp3").write_bytes(b"not really audio")
    result = m3u_mod.rebuild_album_m3u(album, "Album")
    assert result == album / "Album.m3u"
    lines = result.read_text().splitlines()
    assert lines[0] == "#EXTM3U"
    assert lines[-1] == "01 One.mp3"
    assert not [p for p in album.iterdir() if p.name.endswith(".tmp")]


# ---------------------------------------------------------------------------
# P7: format changes will not flatten a sibling; quarantine names are unique
# ---------------------------------------------------------------------------

def test_an_upgrade_will_not_overwrite_a_sibling_in_the_new_format(upgrade):  # noqa: F811
    current = upgrade.library_file()
    sibling = current.with_suffix(".flac")
    sibling.write_bytes(b"a lovely FLAC from Lidarr")
    upgrade.staged_replacement()
    upgrade.candidate()
    original = current.read_bytes()

    result = upgrade.apply()

    assert result["status"] == "error"
    assert "Halcyon.flac" in result["reason"]
    assert current.read_bytes() == original
    assert sibling.read_bytes() == b"a lovely FLAC from Lidarr"
    assert list(upgrade.quarantine.iterdir()) == []
    assert upgrade.quarantine_rows() == []
    assert upgrade.staging_dirs() == []


def test_quarantine_names_never_land_on_an_earlier_arrival(tmp_path, monkeypatch):
    monkeypatch.setattr(upgrades, "_quarantine_dir", lambda: tmp_path)
    first = upgrades._quarantine_path_for("Song.mp3")
    first.write_bytes(b"1")
    second = upgrades._quarantine_path_for("Song.mp3")
    assert second != first
    second.write_bytes(b"2")
    third = upgrades._quarantine_path_for("Song.mp3")
    assert len({first, second, third}) == 3
    assert third.name.endswith("__Song.mp3")
