"""The M3U editor's file handling: parse, rewrite, refuse, and never mangle."""

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from package_view import downloads
from library import playlist_files as pf


KEPT: list = []


@pytest.fixture
def library(tmp_path, monkeypatch):
    """A music folder with a Playlists folder, two tracks and no database."""
    music = tmp_path / "music"
    playlists = music / "Playlists"
    singles = music / "Singles"
    for d in (playlists / "Rock", singles / "Artist"):
        d.mkdir(parents=True)
    (playlists / "Rock" / "One.flac").write_bytes(b"x")
    (singles / "Artist" / "Two.mp3").write_bytes(b"x")

    monkeypatch.setattr(pf, "_music_dir", lambda user_id: music)
    monkeypatch.setattr(pf, "get_playlists_dir", lambda user_id=None: playlists)
    monkeypatch.setattr(pf, "get_singles_dir", lambda user_id=None: singles)
    monkeypatch.setattr(pf, "watched_m3u_paths", lambda user_id: set())
    monkeypatch.setattr(pf, "set_file_permissions", lambda path: None)
    monkeypatch.setattr(pf, "_invalidate_routing_list", lambda user_id: None)
    monkeypatch.setattr(pf.library_index, "describe_files", lambda paths: {})
    monkeypatch.setattr(pf.library_index, "playlist_paths", lambda root: [])
    # Playlists outside the playlist folders stay read-only unless a test says otherwise.
    monkeypatch.setattr(pf, "_edit_anywhere", lambda user_id: False)
    monkeypatch.setattr(downloads, "get_setting", lambda key, default="", user_id=None: str(music))

    def vet(raw, user_id=None):
        p = Path(raw)
        return p if p.is_file() and pf._inside(p, music) else None
    monkeypatch.setattr(pf, "authoritative_audio_file", vet)
    # No database here; tests/test_playlist_snapshots.py keeps versions for real.
    KEPT.clear()
    monkeypatch.setattr(pf.playlist_snapshots, "keep_outgoing",
                        lambda *args, **kwargs: KEPT.append((args, kwargs)) or False)
    return music


def write(path: Path, text: str) -> Path:
    path.write_bytes(text.encode("utf-8"))
    return path


def test_parse_keeps_extinf_with_its_entry_and_header_apart():
    raw = b"#EXTM3U\n#PLAYLIST:Mix\n#EXTINF:200,A - One\nRock/One.flac\n\nTwo.mp3\n# trailing note\n"
    header, entries, trailer = pf.parse_m3u(raw)
    assert header == ["#EXTM3U", "#PLAYLIST:Mix"]
    assert entries == [
        {"meta": ["#EXTINF:200,A - One"], "line": "Rock/One.flac"},
        {"meta": [], "line": "Two.mp3"},
    ]
    assert trailer == ["# trailing note"]


def test_round_trip_preserves_bytes_it_cannot_decode():
    raw = b"#EXTM3U\nCaf\xe9/Track.mp3\n"
    header, entries, trailer = pf.parse_m3u(raw)
    assert pf.serialise_m3u(header, entries, trailer) == raw


def test_resolve_entry_states(library):
    m3u_dir = library / "Playlists"
    assert pf.resolve_entry("Rock/One.flac", m3u_dir, library)[1] == "ok"
    assert pf.resolve_entry("Rock/Gone.flac", m3u_dir, library)[1] == "missing"
    # Navidrome's idea of the library, not ours to call missing.
    assert pf.resolve_entry("/navidrome/music/X.flac", m3u_dir, library)[1] == "external"
    assert pf.resolve_entry("https://example.com/stream", m3u_dir, library)[1] == "external"


def test_save_reorders_removes_and_adds_without_touching_kept_lines(library):
    m3u = write(library / "Playlists" / "Mix.m3u",
                "#EXTM3U\n#EXTINF:200,A - One\nRock/One.flac\nRock/Gone.flac\n")
    data = pf.read_playlist(None, "Playlists/Mix.m3u")
    assert [e["state"] for e in data["entries"]] == ["ok", "missing"]

    pf.save_playlist(None, "Playlists/Mix.m3u", data["mtime_ns"], [
        {"file": str(library / "Singles" / "Artist" / "Two.mp3")},
        {"index": 0},
    ])
    assert m3u.read_text() == "#EXTM3U\n../Singles/Artist/Two.mp3\n#EXTINF:200,A - One\nRock/One.flac\n"
    assert not list(m3u.parent.glob("*.tmp"))


def test_read_names_each_track_as_the_player_does_and_says_it_can_sync(library):
    write(library / "Playlists" / "Mix.m3u", "#EXTM3U\nRock/One.flac\nRock/Gone.flac\n")
    data = pf.read_playlist(None, "Playlists/Mix.m3u")
    assert data["sync"] is True
    assert [e["rel_path"] for e in data["entries"]] == ["Playlists/Rock/One.flac", None]


def test_save_takes_tracks_by_their_library_path_too(library):
    m3u = write(library / "Playlists" / "Mix.m3u", "#EXTM3U\nRock/One.flac\n")
    data = pf.read_playlist(None, "Playlists/Mix.m3u")
    pf.save_playlist(None, "Playlists/Mix.m3u", data["mtime_ns"], [{"index": 0}, {"file": "Singles/Artist/Two.mp3"}])
    assert m3u.read_text() == "#EXTM3U\nRock/One.flac\n../Singles/Artist/Two.mp3\n"
    with pytest.raises(pf.PlaylistFileError) as err:
        pf.save_playlist(None, "Playlists/Mix.m3u", pf.read_playlist(None, "Playlists/Mix.m3u")["mtime_ns"],
                         [{"file": "../outside/Three.mp3"}])
    assert err.value.status == 400


def test_save_offers_the_outgoing_version_up_before_writing(library):
    write(library / "Playlists" / "Mix.m3u", "#EXTM3U\nRock/One.flac\n")
    data = pf.read_playlist(None, "Playlists/Mix.m3u")
    pf.save_playlist(None, "Playlists/Mix.m3u", data["mtime_ns"], [{"index": 0}], keep_version=True)
    (playlist_id, _user, m3u, new_entries), kwargs = KEPT[-1]
    assert playlist_id is None and m3u.name == "Mix.m3u" and new_entries == ["Rock/One.flac"]
    assert kwargs == {"always": True, "m3u_rel": "Playlists/Mix.m3u"}


def test_save_refuses_when_the_file_changed_since_it_was_read(library):
    write(library / "Playlists" / "Mix.m3u", "#EXTM3U\nRock/One.flac\n")
    data = pf.read_playlist(None, "Playlists/Mix.m3u")
    m3u = library / "Playlists" / "Mix.m3u"
    m3u.write_text("#EXTM3U\nRock/One.flac\nRock/New.flac\n")
    os.utime(m3u, ns=(1, 1))
    with pytest.raises(pf.PlaylistFileError) as err:
        pf.save_playlist(None, "Playlists/Mix.m3u", data["mtime_ns"], [{"index": 0}])
    assert err.value.status == 409


def test_watched_m3u_is_read_only_but_can_be_copied(library, monkeypatch):
    m3u = write(library / "Playlists" / "Daily.m3u", "#EXTM3U\nRock/One.flac\nRock/Gone.flac\n")
    monkeypatch.setattr(pf, "watched_m3u_paths", lambda user_id: {pf._norm(m3u)})
    data = pf.read_playlist(None, "Playlists/Daily.m3u")
    assert data["watched"] is True
    with pytest.raises(pf.PlaylistFileError) as err:
        pf.save_playlist(None, "Playlists/Daily.m3u", data["mtime_ns"], [{"index": 0}])
    assert err.value.status == 403
    with pytest.raises(pf.PlaylistFileError):
        pf.delete_playlist(None, "Playlists/Daily.m3u")

    copy = pf.create_playlist(None, "Daily mine", copy_from="Playlists/Daily.m3u",
                              mtime_ns=data["mtime_ns"], entries=[{"index": 0}])
    assert copy["path"] == "Playlists/Daily mine.m3u"
    assert (library / "Playlists" / "Daily mine.m3u").read_text() == "#EXTM3U\nRock/One.flac\n"


def test_create_empty_and_refuse_duplicate_names(library):
    made = pf.create_playlist(None, "Road Trip")
    assert (library / made["path"]).read_text() == "#EXTM3U\n"
    with pytest.raises(pf.PlaylistFileError) as err:
        pf.create_playlist(None, "Road Trip")
    assert err.value.status == 409


@pytest.mark.parametrize("rel", [
    "Playlists/../../outside.m3u",
    "Singles/Artist/Deep.m3u",
    "Playlists/Rock/One.flac",
    "../music2/Playlists/Mix.m3u",
])
def test_resolve_m3u_rejects_paths_outside_playlist_folders(library, rel):
    with pytest.raises(pf.PlaylistFileError):
        pf.resolve_m3u(None, rel, must_exist=False)


def test_new_entries_must_be_library_audio(library, tmp_path):
    write(library / "Playlists" / "Mix.m3u", "#EXTM3U\n")
    data = pf.read_playlist(None, "Playlists/Mix.m3u")
    stray = tmp_path / "elsewhere.mp3"
    stray.write_bytes(b"x")
    with pytest.raises(pf.PlaylistFileError) as err:
        pf.save_playlist(None, "Playlists/Mix.m3u", data["mtime_ns"], [{"file": str(stray)}])
    assert err.value.status == 400


def test_append_adds_one_track_to_the_end_and_keeps_the_rest(library):
    m3u = write(library / "Playlists" / "Mix.m3u", "#EXTM3U\n#EXTINF:200,A - One\nRock/One.flac\nRock/Gone.flac\n")
    made = pf.append_to_playlist(None, "Playlists/Mix.m3u", str(library / "Singles" / "Artist" / "Two.mp3"))
    assert (made["added"], made["entries"], made["name"]) == (True, 3, "Mix")
    assert m3u.read_text() == "#EXTM3U\n#EXTINF:200,A - One\nRock/One.flac\nRock/Gone.flac\n../Singles/Artist/Two.mp3\n"
    assert made["mtime_ns"] == str(m3u.stat().st_mtime_ns)


def test_append_works_on_an_empty_playlist(library):
    m3u = write(library / "Playlists" / "Empty.m3u", "#EXTM3U\n")
    assert pf.append_to_playlist(None, "Playlists/Empty.m3u", str(library / "Playlists" / "Rock" / "One.flac"))["added"]
    assert m3u.read_text() == "#EXTM3U\nRock/One.flac\n"


def test_append_leaves_a_track_that_is_already_there_alone(library):
    m3u = write(library / "Playlists" / "Mix.m3u", "#EXTM3U\nRock/One.flac\n")
    os.utime(m3u, ns=(1, 1))
    made = pf.append_to_playlist(None, "Playlists/Mix.m3u", str(library / "Playlists" / "Rock" / "One.flac"))
    assert (made["added"], made["entries"], made["mtime_ns"]) == (False, 1, "1")
    assert m3u.read_text() == "#EXTM3U\nRock/One.flac\n"
    assert m3u.stat().st_mtime_ns == 1


def test_append_refuses_watched_playlists_and_strays(library, tmp_path, monkeypatch):
    m3u = write(library / "Playlists" / "Daily.m3u", "#EXTM3U\n")
    stray = tmp_path / "elsewhere.mp3"
    stray.write_bytes(b"x")
    with pytest.raises(pf.PlaylistFileError) as err:
        pf.append_to_playlist(None, "Playlists/Daily.m3u", str(stray))
    assert err.value.status == 400

    monkeypatch.setattr(pf, "watched_m3u_paths", lambda user_id: {pf._norm(m3u)})
    with pytest.raises(pf.PlaylistFileError) as err:
        pf.append_to_playlist(None, "Playlists/Daily.m3u", str(library / "Playlists" / "Rock" / "One.flac"))
    assert err.value.status == 403
    assert m3u.read_text() == "#EXTM3U\n"


def test_append_refuses_when_the_file_changed_since_it_was_read(library):
    m3u = write(library / "Playlists" / "Mix.m3u", "#EXTM3U\n")
    os.utime(m3u, ns=(1, 1))
    with pytest.raises(pf.PlaylistFileError) as err:
        pf.append_to_playlist(None, "Playlists/Mix.m3u", str(library / "Playlists" / "Rock" / "One.flac"), mtime_ns="2")
    assert err.value.status == 409


def test_list_counts_missing_but_not_external(library):
    write(library / "Playlists" / "Mix.m3u",
          "#EXTM3U\nRock/One.flac\nRock/Gone.flac\n/navidrome/X.flac\n")
    write(library / "Singles" / "Loose.m3u", "#EXTM3U\n")
    listed = {p["path"]: p for p in pf.list_playlists(None)}
    assert listed["Playlists/Mix.m3u"]["entries"] == 3
    assert listed["Playlists/Mix.m3u"]["missing"] == 1
    assert "Singles/Loose.m3u" in listed


@pytest.mark.parametrize("folder", ["Playlists", "Singles", "Playlists/Linked"])
@pytest.mark.parametrize("must_exist", [True, False])
def test_m3u_parent_symlinks_are_refused(library, tmp_path, folder, must_exist):
    outside = tmp_path / "outside"
    outside.mkdir()
    target = write(outside / "Mix.m3u", "#EXTM3U\nprivate.flac\n")
    link = library / folder
    if link.exists():
        link.rename(library / (link.name + "-original"))
    link.symlink_to(outside, target_is_directory=True)

    with pytest.raises(pf.PlaylistFileError) as err:
        pf.resolve_m3u(None, f"{folder}/Mix.m3u", must_exist=must_exist)
    assert err.value.status == 400
    assert target.read_text() == "#EXTM3U\nprivate.flac\n"
    assert all(p["path"] != f"{folder}/Mix.m3u" for p in pf.list_playlists(None))


def test_creating_playlist_refuses_a_symlinked_default_folder(library, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (library / "Playlists").rename(library / "original-playlists")
    (library / "Playlists").symlink_to(outside, target_is_directory=True)
    with pytest.raises(pf.PlaylistFileError):
        pf.create_playlist(None, "Escaped")
    assert not list(outside.iterdir())


def test_even_symlinks_back_into_the_library_are_refused(library):
    (library / "Playlists" / "Linked").symlink_to(library / "Playlists" / "Rock")
    write(library / "Playlists" / "Rock" / "Mix.m3u", "#EXTM3U\n")
    with pytest.raises(pf.PlaylistFileError):
        pf.read_playlist(None, "Playlists/Linked/Mix.m3u")


@pytest.fixture
def indexed(library, monkeypatch):
    """Playlists the library index found beyond the playlist folders."""
    found = []
    monkeypatch.setattr(pf.library_index, "playlist_paths", lambda root: list(found))
    return found


def test_playlists_filed_anywhere_are_listed_read_only(library, indexed):
    album = library / "Albums" / "Band" / "Record"
    album.mkdir(parents=True)
    (album / "Song.flac").write_bytes(b"x")
    write(album / "Record.m3u", "#EXTM3U\nSong.flac\n")
    write(library / "Playlists" / "Mine.m3u8", "#EXTM3U\n")
    indexed.append("Albums/Band/Record/Record.m3u")

    listed = {p["path"]: p for p in pf.list_playlists(None)}

    assert listed["Albums/Band/Record/Record.m3u"]["editable"] is False
    assert listed["Albums/Band/Record/Record.m3u"]["missing"] == 0
    assert listed["Playlists/Mine.m3u8"]["editable"] is True
    data = pf.read_playlist(None, "Albums/Band/Record/Record.m3u")
    assert data["editable"] is False and data["entries"][0]["state"] == "ok"


def test_read_only_playlists_refuse_every_write(library, indexed):
    album = library / "Albums" / "Record"
    album.mkdir(parents=True)
    m3u = write(album / "Record.m3u", "#EXTM3U\n")
    indexed.append("Albums/Record/Record.m3u")
    mtime = str(m3u.stat().st_mtime_ns)

    for attempt in (
        lambda: pf.save_playlist(None, "Albums/Record/Record.m3u", mtime, []),
        lambda: pf.append_to_playlist(None, "Albums/Record/Record.m3u", str(library / "Playlists" / "Rock" / "One.flac")),
        lambda: pf.delete_playlist(None, "Albums/Record/Record.m3u"),
    ):
        with pytest.raises(pf.PlaylistFileError) as err:
            attempt()
        assert err.value.status == 400
    assert m3u.read_text() == "#EXTM3U\n"


def test_a_playlist_the_index_never_found_is_not_opened(library, indexed):
    write(library / "Elsewhere.m3u", "#EXTM3U\n")
    with pytest.raises(pf.PlaylistFileError) as err:
        pf.read_playlist(None, "Elsewhere.m3u")
    assert err.value.status == 404
    # Nor one that has gone since the index saw it.
    indexed.append("Gone.m3u")
    with pytest.raises(pf.PlaylistFileError):
        pf.read_playlist(None, "Gone.m3u")
    assert "Gone.m3u" not in {p["path"] for p in pf.list_playlists(None)}


def test_a_copy_of_a_read_only_playlist_lands_in_the_playlist_folder(library, indexed):
    album = library / "Albums" / "Record"
    album.mkdir(parents=True)
    (album / "Song.flac").write_bytes(b"x")
    m3u = write(album / "Record.m3u", "#EXTM3U\n#EXTINF:1,Song\nSong.flac\nhttps://example.com/x\n")
    indexed.append("Albums/Record/Record.m3u")

    copy = pf.create_playlist(None, "Record mine", copy_from="Albums/Record/Record.m3u",
                              mtime_ns=str(m3u.stat().st_mtime_ns))

    assert copy["path"] == "Playlists/Record mine.m3u"
    assert (library / copy["path"]).read_text() == (
        "#EXTM3U\n#EXTINF:1,Song\n../Albums/Record/Song.flac\nhttps://example.com/x\n"
    )


def test_with_edit_anywhere_on_an_outside_playlist_is_yours_to_change(library, indexed, monkeypatch):
    monkeypatch.setattr(pf, "_edit_anywhere", lambda user_id: True)
    album = library / "Albums" / "Record"
    album.mkdir(parents=True)
    m3u = write(album / "Record.m3u", "#EXTM3U\n")
    indexed.append("Albums/Record/Record.m3u")
    assert {p["path"]: p for p in pf.list_playlists(None)}["Albums/Record/Record.m3u"]["editable"] is True

    pf.append_to_playlist(None, "Albums/Record/Record.m3u", str(library / "Playlists" / "Rock" / "One.flac"))
    assert m3u.read_text() == "#EXTM3U\n../../Playlists/Rock/One.flac\n"

    # Still only files the index found: the setting is not a licence to write anywhere.
    write(library / "Elsewhere.m3u", "#EXTM3U\n")
    with pytest.raises(pf.PlaylistFileError) as err:
        pf.save_playlist(None, "Elsewhere.m3u", "0", [])
    assert err.value.status == 404
