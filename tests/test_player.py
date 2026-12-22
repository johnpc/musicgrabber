"""The Webamp player's routes.

What matters most: the stream serves only files the library index holds for
the asking user, whatever the path says, so it never becomes a polite way to
read anything else on the box. After that: browse, search and playlists hand
Webamp tracks it can actually play, and the page carries the one CSP
relaxation Milkdrop needs and nothing more.

A real temporary library and index, a fake probe, and the app's real
middleware.
"""

import time
import sys
from pathlib import Path

import shutil

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import middleware
from core import utils as core_utils
from library import library_index
from routes import player


ALBUM = "Albums/Fatboy Slim/Better Living"
RIGHT_HERE = f"{ALBUM}/01 - Right Here.flac"
PRAISE_YOU = f"{ALBUM}/02 - Praise You.flac"
SONG_2 = "Singles/Blur/Song 2.flac"


class Probe:
    """Tags without needing genuine audio."""

    def __call__(self, path):
        stem = Path(path).stem
        return {
            "artist": "Blur" if "Blur" in str(path) else "Fatboy Slim",
            "title": stem.split(" - ")[-1], "album": "Better Living",
            "codec": "flac", "bitrate_kbps": 900, "duration": 300.0,
            "source": None, "source_quality": None, "source_codec": None,
            "source_bitrate_kbps": 0, "file_id": "fid-" + stem,
        }


@pytest.fixture
def library(tmp_path, monkeypatch):
    monkeypatch.setattr(library_index, "LIBRARY_INDEX_DB_PATH", tmp_path / "index.db")
    monkeypatch.setattr(library_index, "library_problem", lambda: None)
    library_index.reset_for_tests()

    root = tmp_path / "music"
    for rel in (RIGHT_HERE, PRAISE_YOU, SONG_2):
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"audio:" + rel.encode())
    (root / "notes.txt").write_text("not audio")

    summary = library_index.reconcile(root, probe=Probe())
    assert not summary.get("error"), summary

    music_dir = lambda key, default="", user_id=None: str(root) if key == "music_dir" else default
    monkeypatch.setattr(player, "get_setting", music_dir)
    monkeypatch.setattr(core_utils, "get_setting", music_dir)
    # LRClib stays quiet unless a test asks it something.
    monkeypatch.setattr(player.lyrics_fetch, "fetch_lyrics", lambda artist, title: None)
    monkeypatch.setattr(player, "get_setting_bool", lambda key, default=False: True)
    monkeypatch.setattr(player, "_LRCLIB_MISSES", {})
    yield root
    library_index.reset_for_tests()


@pytest.fixture
def client(monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    import app

    # Single-user mode with no API key: open, so these test the routes, not the login.
    monkeypatch.setattr(middleware, "_check_users_exist", lambda: False)
    monkeypatch.setattr(middleware, "get_setting", lambda key, default="": default)
    monkeypatch.setattr(middleware, "_check_rate_limit", lambda ip: (True, 1))
    return TestClient(app.app, raise_server_exceptions=False)


@pytest.fixture
def peon_client(client, monkeypatch):
    from core import auth

    monkeypatch.setattr(middleware, "_check_users_exist", lambda: True)
    monkeypatch.setattr(auth, "get_session_user", lambda token: {
        "id": "playlist-listener", "role": "peon",
    } if token == "peon-session" else None)
    client.headers["Authorization"] = "Bearer peon-session"
    return client


# --- the stream ---------------------------------------------------------------

def test_an_indexed_file_streams_with_range_requests(library, client):
    r = client.get("/api/player/stream", params={"path": RIGHT_HERE}, headers={"Range": "bytes=0-5"})
    assert r.status_code == 206
    assert r.content == b"audio:"
    assert r.headers["content-type"] == "audio/flac"
    assert r.headers["cache-control"] == "private, no-store"


def test_a_file_on_disk_the_index_does_not_hold_is_not_served(library, client):
    sneaky = library / "Singles" / "Blur" / "Not Indexed.flac"
    sneaky.write_bytes(b"shh")
    r = client.get("/api/player/stream", params={"path": "Singles/Blur/Not Indexed.flac"})
    assert r.status_code == 404


@pytest.mark.parametrize("path", [
    "", "../index.db", f"{ALBUM}/../../../index.db", "./" + SONG_2,
    "/etc/passwd", "Singles//Blur/Song 2.flac", "notes.txt", "Singles/Blur/Song 2.flac\x00.txt",
])
def test_nothing_but_an_indexed_path_gets_through(library, client, path):
    r = client.get("/api/player/stream", params={"path": path})
    assert r.status_code in (400, 404), f"{path!r} answered {r.status_code}"


def test_an_indexed_file_since_deleted_is_a_404_not_a_500(library, client):
    (library / SONG_2).unlink()
    assert client.get("/api/player/stream", params={"path": SONG_2}).status_code == 404


def test_an_indexed_file_swapped_for_a_symlink_is_not_followed(library, client, tmp_path):
    secret = tmp_path / "secret.flac"
    secret.write_bytes(b"not yours")
    (library / SONG_2).unlink()
    (library / SONG_2).symlink_to(secret)
    assert client.get("/api/player/stream", params={"path": SONG_2}).status_code == 404


def test_the_stream_and_art_take_the_playback_cookie_and_nothing_else_does():
    assert middleware._is_audio_stream_path("/api/player/stream") is True
    assert middleware._is_audio_stream_path("/api/player/art") is True
    for path in ("/api/player/browse", "/api/player/search", "/api/player/playlist",
                 "/api/player/playlists", "/api/player/stream/x", "/player"):
        assert middleware._is_audio_stream_path(path) is False, path


# --- cover art ------------------------------------------------------------------

def test_a_folder_cover_stands_in_when_nothing_is_embedded(library, client):
    assert client.get("/api/player/art", params={"path": RIGHT_HERE}).status_code == 404
    (library / ALBUM / "Cover.JPG").write_bytes(b"\xff\xd8\xff jpeg")
    r = client.get("/api/player/art", params={"path": RIGHT_HERE})
    assert r.status_code == 200
    assert r.content == b"\xff\xd8\xff jpeg"
    assert set(r.headers["vary"].split(", ")) == {"Cookie", "Authorization", "X-API-Key"}


def test_art_is_held_to_the_same_index_rule_as_the_stream(library, client):
    assert client.get("/api/player/art", params={"path": "../index.db"}).status_code == 400
    assert client.get("/api/player/art", params={"path": "notes.txt"}).status_code == 404


# --- browsing and searching -----------------------------------------------------

def test_the_top_of_the_library_is_folders_with_counts(library, client):
    data = client.get("/api/player/browse").json()
    assert data["index_ready"] is True
    assert data["folders"] == [
        {"name": "Albums", "path": "Albums", "tracks": 2},
        {"name": "Singles", "path": "Singles", "tracks": 1},
    ]
    assert data["tracks"] == []


def test_an_album_folder_lists_its_tracks_in_order(library, client):
    data = client.get("/api/player/browse", params={"folder": ALBUM}).json()
    assert data["folders"] == []
    assert [t["path"] for t in data["tracks"]] == [RIGHT_HERE, PRAISE_YOU]
    assert data["tracks"][1]["title"] == "Praise You"
    assert data["tracks"][1]["duration"] == 300.0


def test_play_folder_takes_everything_below_it(library, client):
    data = client.get("/api/player/browse", params={"folder": "Albums", "all": "1"}).json()
    assert [t["path"] for t in data["tracks"]] == [RIGHT_HERE, PRAISE_YOU]
    assert data["truncated"] is False


def test_play_folder_stops_short_of_a_whole_library_and_says_so(library, client, monkeypatch):
    monkeypatch.setattr(player, "FOLDER_TRACK_LIMIT", 2)
    data = client.get("/api/player/browse", params={"all": "1"}).json()
    assert len(data["tracks"]) == 2
    assert data["truncated"] is True


def test_the_folder_limit_is_the_native_queues_ceiling():
    """Play folder must hand over exactly what the queue will keep, or a few hundred tracks go missing quietly."""
    import re
    queue = (Path(__file__).resolve().parents[1] / "static" / "js" / "player-queue.mjs").read_text()
    ceiling = int(re.search(r"export const MAX_QUEUE = (\d+);", queue).group(1))
    assert player.FOLDER_TRACK_LIMIT == ceiling == 500


def test_a_folder_path_cannot_climb_out(library, client):
    assert client.get("/api/player/browse", params={"folder": "Albums/../.."}).status_code == 400


# --- albums -------------------------------------------------------------------

# path: (artist, album, disc, track)
ALBUM_TAGS = {
    "Albums/Blur/Parklife/02 - Parklife.flac": ("Blur", "Parklife", None, 2),
    "Albums/Blur/Parklife/01 - Girls & Boys.flac": ("Blur", "Parklife", None, 1),
    "Albums/Blur/Parklife/03 - End of a Century.flac": ("Blur feat. Phil Daniels", "Parklife", None, 3),
    "Albums/Various/Greatest Hits/01 - One.flac": ("Ash", "Greatest Hits", None, 1),
    "Albums/Various/Greatest Hits/02 - Two.flac": ("Suede", "Greatest Hits", None, 2),
    "Albums/Queen/Greatest Hits/01 - Bohemian Rhapsody.flac": ("Queen", "Greatest Hits", None, 1),
    # Discs in folders of their own, untagged for disc: still one album, CD 1 first.
    "Albums/Pink Floyd/The Wall/CD 2/01 - Hey You.flac": ("Pink Floyd", "The Wall", None, 1),
    "Albums/Pink Floyd/The Wall/CD 1/01 - In the Flesh.flac": ("Pink Floyd", "The Wall", None, 1),
    "Singles/Blur/Song 2.flac": ("Blur", "", None, None),
}


class AlbumProbe:
    def __call__(self, path):
        rel = str(path).split("/music/", 1)[1]
        artist, album, disc, track = ALBUM_TAGS[rel]
        return {
            "artist": artist, "title": Path(rel).stem.split(" - ")[-1], "album": album,
            "codec": "flac", "bitrate_kbps": 900, "duration": 200.0,
            "source": None, "source_quality": None, "source_codec": None,
            "source_bitrate_kbps": 0, "file_id": "fid-" + rel,
            "track_no": track, "disc_no": disc,
        }


@pytest.fixture
def album_library(library):
    """The same index as `library`, holding a few albums worth telling apart instead."""
    shutil.rmtree(library)
    for rel in ALBUM_TAGS:
        path = library / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        # Padded past any size the `library` fixture's files have. Written within one
        # clock tick of those being deleted, an equal size means an equal (size, mtime)
        # fingerprint, which the index rightly takes for a rename, tags and all.
        path.write_bytes(b"audio:" + rel.encode() + b"\0" * 1024)
    summary = library_index.reconcile(library, probe=AlbumProbe())
    assert not summary.get("error"), summary
    return library


def test_albums_are_one_folder_and_one_name_with_counts_and_a_cover(album_library, client):
    data = client.get("/api/player/albums").json()
    assert data["index_ready"] is True
    listed = [(a["name"], a["artist"], a["folder"], a["tracks"]) for a in data["albums"]]
    assert listed == [
        ("Greatest Hits", "Queen", "Albums/Queen/Greatest Hits", 1),
        ("Greatest Hits", "Various Artists", "Albums/Various/Greatest Hits", 2),
        ("Parklife", "Blur", "Albums/Blur/Parklife", 3),
        ("The Wall", "Pink Floyd", "Albums/Pink Floyd/The Wall", 2),
    ], "same-named albums stay apart, a guest spot does not make Various, untagged loose tracks are on no album"
    parklife = data["albums"][2]
    assert parklife["cover"] == "Albums/Blur/Parklife/01 - Girls & Boys.flac"
    assert parklife["duration"] == 600.0
    assert parklife["artist_key"] and data["albums"][1]["artist_key"] is None


def test_an_album_plays_in_track_order_and_a_disc_folder_set_in_disc_order(album_library, client):
    parklife = client.get("/api/player/album", params={"folder": "Albums/Blur/Parklife", "album": "parklife"}).json()
    assert [t["title"] for t in parklife["tracks"]] == ["Girls & Boys", "Parklife", "End of a Century"]
    assert parklife["truncated"] is False
    wall = client.get("/api/player/album", params={"folder": "Albums/Pink Floyd/The Wall", "album": "The Wall"}).json()
    assert [t["title"] for t in wall["tracks"]] == ["In the Flesh", "Hey You"]


def test_an_album_that_is_not_there_is_a_404_and_a_bad_folder_a_400(album_library, client):
    assert client.get("/api/player/album", params={"folder": "Albums/Blur/Parklife", "album": "Leisure"}).status_code == 404
    assert client.get("/api/player/album", params={"folder": "Albums/Queen/Greatest Hits", "album": "Parklife"}).status_code == 404
    assert client.get("/api/player/album", params={"folder": "Albums/../..", "album": "Parklife"}).status_code == 400
    assert client.get("/api/player/album", params={"folder": "Albums/Blur/Parklife"}).status_code == 400


@pytest.fixture
def first_scans(monkeypatch):
    """The roots the player asked to have scanned, without a real scan thread
    outliving the test and its temporary index."""
    asked = []
    monkeypatch.setattr(library_index, "start_first_scan", lambda root: asked.append(str(root)) or True)
    return asked


def test_an_unindexed_root_says_so_rather_than_claiming_to_be_empty(library, client, monkeypatch, tmp_path, first_scans):
    elsewhere = tmp_path / "elsewhere"
    monkeypatch.setattr(player, "get_setting", lambda key, default="", user_id=None: str(elsewhere))
    for path, params in (("/api/player/browse", {}), ("/api/player/search", {"q": "praise"}),
                         ("/api/player/artists", {}), ("/api/player/artist", {"key": "blur"}),
                         ("/api/player/albums", {}), ("/api/player/album", {"album": "Parklife"})):
        data = client.get(path, params=params).json()
        assert data["index_ready"] is False, path
        assert data["index_state"] == "waiting", path
        assert data["index_files"] == 0, path
    assert first_scans and set(first_scans) == {str(elsewhere)}, "someone is waiting, so the first scan is asked for"


def test_a_scan_in_progress_is_building_with_a_count(library, client, monkeypatch, tmp_path, first_scans):
    elsewhere = tmp_path / "elsewhere"
    monkeypatch.setattr(player, "get_setting", lambda key, default="", user_id=None: str(elsewhere))
    monkeypatch.setattr(library_index, "reconcile_in_progress", lambda root: str(root) == str(elsewhere))
    data = client.get("/api/player/browse").json()
    assert (data["index_ready"], data["index_state"]) == (False, "building")
    assert first_scans == [], "already scanning"


def test_a_failed_scan_says_failed_not_building(library, client, monkeypatch, tmp_path, first_scans):
    elsewhere = tmp_path / "elsewhere"
    monkeypatch.setattr(player, "get_setting", lambda key, default="", user_id=None: str(elsewhere))
    library_index._record_failure(str(elsewhere), "root is not a directory")
    data = client.get("/api/player/artists").json()
    assert (data["index_ready"], data["index_state"]) == (False, "failed")
    assert data["artists"] == []
    assert first_scans == [], "a failed root waits for the daily pass, not a scan per request"


def test_a_published_index_that_cannot_answer_is_unavailable_not_building(library, client, monkeypatch, first_scans):
    """The likeliest way the old message stuck: a lookup failed, and was reported as a build."""
    monkeypatch.setattr(library_index, "tracks_under", lambda root, folder="": None)
    data = client.get("/api/player/browse").json()
    assert data["index_ready"] is False
    assert data["index_state"] == "unavailable"
    assert data["index_files"] == 3, "the rows are there; the read failed"
    assert first_scans == []


def test_player_search_reads_the_track_in_one_lookup(library, client, monkeypatch):
    monkeypatch.setattr(library_index, "tracks_by_path", lambda *_: pytest.fail("a second lookup"))
    data = client.get("/api/player/search", params={"q": "praise"}).json()
    assert [t["path"] for t in data["tracks"]] == [PRAISE_YOU]
    assert data["tracks"][0]["bitrate_kbps"] == 900


def test_search_finds_tracks_with_paths_webamp_can_stream(library, client):
    data = client.get("/api/player/search", params={"q": "praise"}).json()
    assert [t["path"] for t in data["tracks"]] == [PRAISE_YOU]


# --- saved copies: revs and the saved-check -------------------------------------

def _revs(tracks):
    return {track["path"]: track["rev"] for track in tracks}


def test_every_player_track_carries_the_same_rev_whichever_way_it_was_found(library, client):
    import re
    folder = _revs(client.get("/api/player/browse", params={"all": 1}).json()["tracks"])
    assert set(folder) == {RIGHT_HERE, PRAISE_YOU, SONG_2}
    assert all(re.fullmatch(r"[0-9a-f]{12}", rev) for rev in folder.values()), folder

    assert _revs(client.get("/api/player/search", params={"q": "praise"}).json()["tracks"]) == {PRAISE_YOU: folder[PRAISE_YOU]}
    blur = next(a["key"] for a in client.get("/api/player/artists").json()["artists"] if a["name"] == "Blur")
    assert _revs(client.get("/api/player/artist", params={"key": blur}).json()["tracks"]) == {SONG_2: folder[SONG_2]}
    assert library_index.tracks_by_path(library, [RIGHT_HERE])[RIGHT_HERE]["rev"] == folder[RIGHT_HERE]


def test_a_rev_changes_with_the_file_and_not_otherwise(library):
    import os
    before = library_index.tracks_by_path(library, [SONG_2])[SONG_2]["rev"]
    library_index.reconcile(library, probe=Probe())
    assert library_index.tracks_by_path(library, [SONG_2])[SONG_2]["rev"] == before, "a rescan alone is no change"

    path = library / SONG_2
    path.write_bytes(b"retagged audio, and a little longer for it")
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    library_index.reconcile(library, probe=Probe())
    after = library_index.tracks_by_path(library, [SONG_2])[SONG_2]["rev"]
    assert after and after != before


def test_a_row_waiting_to_have_its_tags_read_again_has_no_rev(library):
    with library_index.index_conn() as conn:
        conn.execute("UPDATE library_files SET mtime_ns = -1 WHERE relative_path = ?", (SONG_2,))
        conn.commit()
    assert library_index.tracks_by_path(library, [SONG_2])[SONG_2]["rev"] == ""
    assert library_index.track_rev(10, -1) == "" and library_index.track_rev(None, 5) == ""
    assert library_index.track_rev(10, 5) == library_index.track_rev(10, 5)
    assert library_index.track_rev(10, 5) != library_index.track_rev(11, 5) != library_index.track_rev(10, 6)


def test_saved_check_returns_what_is_still_in_the_library_with_its_rev(library, client):
    revs = _revs(client.get("/api/player/browse", params={"all": 1}).json()["tracks"])
    response = client.post("/api/player/saved-check", json={
        "paths": [SONG_2, "Singles/Gone/Away.flac", "../outside.flac", "", SONG_2, PRAISE_YOU],
    })
    assert response.status_code == 200
    data = response.json()
    assert data["index_ready"] is True
    # The vanished and the malformed are simply absent; the duplicate is answered once.
    assert [(t["path"], t["rev"]) for t in data["tracks"]] == [(SONG_2, revs[SONG_2]), (PRAISE_YOU, revs[PRAISE_YOU])]
    assert data["tracks"][0]["artist"] == "Blur", "the whole fresh track, ready to be saved again"


def test_saved_check_never_reads_an_unscanned_root_as_everything_gone(library, client, monkeypatch, tmp_path, first_scans):
    elsewhere = tmp_path / "elsewhere"
    monkeypatch.setattr(player, "get_setting", lambda key, default="", user_id=None: str(elsewhere))
    data = client.post("/api/player/saved-check", json={"paths": [SONG_2]}).json()
    assert (data["index_ready"], data["index_state"], data["tracks"]) == (False, "waiting", [])


def test_saved_check_never_reads_a_failed_lookup_as_everything_gone(library, client, monkeypatch):
    def broken(row):
        raise RuntimeError("disk on fire")
    monkeypatch.setattr(library_index, "_player_track", broken)
    assert library_index.published_tracks_by_path(library, [SONG_2]) is None
    assert library_index.tracks_by_path(library, [SONG_2]) == {}, "the old callers keep their empty dict"
    data = client.post("/api/player/saved-check", json={"paths": [SONG_2]}).json()
    assert (data["index_ready"], data["index_state"], data["tracks"]) == (False, "unavailable", [])


def test_saved_check_limits_paths_per_request(library, client):
    from core.constants import SAVED_CHECK_LIMIT
    paths = [f"Singles/x{i}.flac" for i in range(SAVED_CHECK_LIMIT + 1)]
    assert client.post("/api/player/saved-check", json={"paths": paths}).status_code == 422
    assert client.post("/api/player/saved-check", json={"paths": paths[:SAVED_CHECK_LIMIT]}).status_code == 200


def test_saved_check_needs_a_login_when_the_library_does(library, client, monkeypatch):
    monkeypatch.setattr(middleware, "_check_users_exist", lambda: True)
    assert client.post("/api/player/saved-check", json={"paths": [SONG_2]}).status_code == 401
    assert middleware._is_audio_stream_path("/api/player/saved-check") is False, "no playback cookie for this one"


# --- playlists ------------------------------------------------------------------

def test_a_playlist_plays_what_the_index_holds_and_counts_the_rest(library, client, monkeypatch):
    def fake_read(user_id, rel):
        assert rel == "Playlists/Mix.m3u"
        return {"name": "Mix", "path": rel, "entries": [
            {"state": "ok", "path": str(library / SONG_2)},
            {"state": "missing", "path": str(library / "Singles/Gone.flac")},
            {"state": "external", "path": None},
            {"state": "ok", "path": "/somewhere/else/entirely.flac"},
            {"state": "ok", "path": str(library / RIGHT_HERE)},
        ]}

    monkeypatch.setattr(player.playlist_files, "read_playlist", fake_read)
    data = client.get("/api/player/playlist", params={"path": "Playlists/Mix.m3u"}).json()
    assert [t["path"] for t in data["tracks"]] == [SONG_2, RIGHT_HERE]
    assert data["skipped"] == 3


def test_peons_can_see_and_play_playlists(library, peon_client, monkeypatch):
    playlists_dir = library / "Playlists"
    playlists_dir.mkdir()
    mix = playlists_dir / "Mix.m3u"
    mix.write_text(f"#EXTM3U\n../{SONG_2}\n", encoding="utf-8")
    playlist_path = mix.relative_to(library).as_posix()

    files = player.playlist_files
    monkeypatch.setattr(files, "_music_dir", lambda user_id: library)
    monkeypatch.setattr(files, "get_playlists_dir", lambda user_id: playlists_dir)
    monkeypatch.setattr(files, "get_singles_dir", lambda user_id: library / "Singles")

    def watched_paths(user_id):
        assert user_id == "playlist-listener"
        return {str(mix)}

    monkeypatch.setattr(files, "watched_m3u_paths", watched_paths)
    listed = peon_client.get("/api/player/playlists")
    assert listed.status_code == 200
    assert [(p["path"], p["watched"]) for p in listed.json()["playlists"]] == [(playlist_path, True)]
    played = peon_client.get("/api/player/playlist", params={"path": playlist_path})
    assert played.status_code == 200
    assert [t["path"] for t in played.json()["tracks"]] == [SONG_2]
    streamed = peon_client.get("/api/player/stream", params={"path": SONG_2}, headers={"Range": "bytes=0-5"})
    assert streamed.status_code == 206
    assert streamed.content == b"audio:"


def test_peons_still_cannot_save_playlists_or_open_the_editor(library, peon_client, monkeypatch):
    def must_not_write(*args, **kwargs):
        raise AssertionError("a peon reached the playlist writer")

    monkeypatch.setattr(player.playlist_files, "create_playlist", must_not_write)
    monkeypatch.setattr(player.playlist_files, "append_to_playlist", must_not_write)
    assert peon_client.post("/api/player/playlist-add", json={"path": "Playlists/Mix.m3u", "track": SONG_2}).status_code == 403
    assert peon_client.post("/api/player/queue-playlist", json={"name": "Friday", "paths": [SONG_2]}).status_code == 403
    assert peon_client.get("/api/m3u").status_code == 403


def test_the_playlist_list_says_which_ones_are_watched(library, client, monkeypatch):
    monkeypatch.setattr(player.playlist_files, "list_playlists", lambda user_id: [
        {"path": "Playlists/Mix.m3u", "name": "Mix", "folder": "Playlists", "entries": 0,
         "missing": 0, "watched": False, "editable": True, "mtime_ns": "1"},
        {"path": "Playlists/Daily.m3u", "name": "Daily", "folder": "Playlists", "entries": 4,
         "missing": 1, "watched": True, "editable": True, "mtime_ns": "2"},
        {"path": "Albums/A/A.m3u", "name": "A", "folder": "Albums/A", "entries": 3,
         "missing": 0, "watched": False, "editable": False, "mtime_ns": "3"},
    ])
    listed = client.get("/api/player/playlists").json()["playlists"]
    assert [(p["name"], p["watched"], p["editable"]) for p in listed] == [
        ("Mix", False, True), ("Daily", True, True), ("A", False, False),
    ]
    assert "mtime_ns" not in listed[0]


# --- the page -------------------------------------------------------------------

@pytest.mark.parametrize("path", ["/player", "/player2"])
def test_the_page_policy_allows_webassembly_and_player_assets(client, path):
    page = client.get(path)
    assert page.status_code == 200
    assert 'type="module"' in page.text and "__ROOT_PATH__" not in page.text
    csp = page.headers["content-security-policy"]
    # The one inline script allowed is the import map, by the hash of exactly
    # what was sent: not 'unsafe-inline', and nothing a page edit could widen.
    import base64, hashlib, re
    inline = re.findall(r'<script type="importmap">(.*?)</script>', page.text, re.S)
    assert len(inline) == 1 and "?v=" in inline[0] and "__CACHE_BUST__" not in inline[0]
    allowed = f" 'sha256-{base64.b64encode(hashlib.sha256(inline[0].encode()).digest()).decode()}'"
    assert f"script-src 'self'{allowed} 'wasm-unsafe-eval';" in csp
    # The native player can draw saved artwork from a blob URL.
    app_furniture = "; worker-src 'self'; manifest-src 'self'"
    assert csp.endswith(app_furniture)
    remaining = csp.replace(allowed, "").replace(" 'wasm-unsafe-eval'", "").removesuffix(app_furniture)
    if path == "/player2":
        assert "img-src 'self' https: data: blob:;" in remaining
        remaining = remaining.replace("img-src 'self' https: data: blob:;", "img-src 'self' https: data:;")
    assert remaining == middleware.CONTENT_SECURITY_POLICY
    assert "unsafe-eval'" not in csp.replace("'wasm-unsafe-eval'", "") and "unsafe-inline" not in csp.split("script-src")[1].split(";")[0]


def test_the_main_page_keeps_the_strict_policy(client):
    csp = client.get("/").headers["content-security-policy"]
    assert "wasm-unsafe-eval" not in csp
    assert "worker-src" not in csp and "manifest-src" not in csp


# --- the installable app ----------------------------------------------------------

def _precache(body: str) -> list[str]:
    import json
    import re
    return json.loads(re.search(r"const PRECACHE = (\[.*?\]);", body, re.S).group(1))


def test_the_manifest_installs_the_native_player_at_its_root_path(client, monkeypatch):
    from routes import common
    monkeypatch.setattr(common, "ROOT_PATH", "/mg")
    response = client.get("/player2.webmanifest")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/manifest+json")
    manifest = response.json()
    assert manifest["start_url"] == manifest["scope"] == manifest["id"] == "/mg/player2"
    assert manifest["display"] == "standalone"
    purposes = {icon["purpose"] for icon in manifest["icons"]}
    assert purposes == {"any", "maskable"}
    for icon in manifest["icons"]:
        assert icon["src"].startswith("/mg/static/icons/")
        assert (Path(__file__).resolve().parents[1] / icon["src"].removeprefix("/mg/")).is_file(), icon["src"]


def test_the_worker_carries_this_builds_shell_and_nothing_missing(client):
    from routes.basic import _static_cache_bust
    response = client.get("/player2-sw.js")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/javascript")
    assert response.headers["cache-control"] == "no-cache"
    body = response.text
    assert "__ROOT_PATH__" not in body and "__CACHE_BUST__" not in body and "__PRECACHE__" not in body
    assert _static_cache_bust() in body
    assert "self.skipWaiting(" not in body, "a new build waits for the next launch"
    shell = _precache(body)
    assert shell[0] == "/player2"
    root = Path(__file__).resolve().parents[1]
    for url in shell[1:]:
        assert url.startswith("/static/"), url
        assert (root / url.split("?")[0].lstrip("/")).is_file(), f"{url} is not on disk"
    files = {url.split("?")[0] for url in shell}
    for needed in ("/static/js/player2.js", "/static/js/player-store.mjs", "/static/js/player-saved.mjs",
                   "/static/js/player-app.js", "/static/js/player-signin.js", "/static/js/player-saved-view.js",
                   "/static/js/player-lyrics.mjs",
                   "/static/style.css", "/static/player2.css", "/static/theme.js", "/static/player2-silence.ogg",
                   "/static/vendor/fontawesome/css/all.min.css", "/static/vendor/fontawesome/webfonts/fa-solid-900.woff2",
                   "/static/icons/apple-touch-icon.png"):
        assert needed in files, f"{needed} is missing from the offline shell"
    assert any(url.startswith("/static/fonts/") for url in files), "the app's own fonts come from style.css"
    # The optional reading fonts too, or a player opened offline drops the one you chose.
    for font in ("atkinson-hyperlegible-next-wght-latin.woff2", "atkinson-hyperlegible-next-wght-latin-ext.woff2",
                 "opendyslexic-400-latin.woff2", "opendyslexic-700-latin.woff2"):
        assert f"/static/fonts/{font}" in files, f"{font} is missing from the offline shell"
    # Unused Font Awesome faces are named by the stylesheet but not shipped, so not precached.
    assert "/static/vendor/fontawesome/webfonts/fa-brands-400.woff2" not in files
    assert not any("butterchurn" in url for url in files), "Milkdrop is cached on first use, not at install"


def test_an_html_only_change_gives_the_player_a_new_worker(client, monkeypatch):
    original = client.get("/player2-sw.js").text
    render = player.page_shell

    def changed(*args, **kwargs):
        page = render(*args, **kwargs)
        page.body += b"<!-- new page -->"
        return page

    monkeypatch.setattr(player, "page_shell", changed)
    updated = client.get("/player2-sw.js").text
    assert _precache(updated) == _precache(original)
    assert updated != original


@pytest.mark.parametrize("path", ["/player2.webmanifest", "/player2-sw.js"])
def test_the_app_furniture_is_public_even_when_the_library_requires_a_login(client, monkeypatch, path):
    monkeypatch.setattr(middleware, "_check_users_exist", lambda: True)
    response = client.get(path)
    assert response.status_code == 200
    assert response.headers["x-content-type-options"] == "nosniff"


def test_the_native_page_is_installable_and_brings_its_own_icons(client):
    page = client.get("/player2").text
    assert '<link rel="manifest" href="/player2.webmanifest">' in page
    assert 'rel="apple-touch-icon"' in page
    assert "cdnjs.cloudflare.com" not in page, "the installed app must have its icons with no signal"
    assert "/static/vendor/fontawesome/css/all.min.css?v=" in page


@pytest.mark.parametrize("path", ["/player", "/player2"])
def test_player_shell_is_public_even_when_the_library_requires_a_login(client, monkeypatch, path):
    monkeypatch.setattr(middleware, "_check_users_exist", lambda: True)
    assert client.get(path).status_code == 200
    assert client.get("/api/player/browse").status_code == 401


# --- album order ----------------------------------------------------------------

class NumberedProbe(Probe):
    """Track numbers that disagree with the filenames, as tags sometimes do."""
    numbers = {"01 - Right Here": (2, 1), "02 - Praise You": (1, 1)}

    def __call__(self, path):
        info = super().__call__(path)
        info["track_no"], info["disc_no"] = self.numbers.get(Path(path).stem, (None, None))
        return info


def test_an_album_folder_plays_in_track_order_not_filename_order(library, client):
    library_index.reconcile(library, probe=NumberedProbe())
    for rel in (RIGHT_HERE, PRAISE_YOU):
        (library / rel).write_bytes(b"changed:" + rel.encode())
    library_index.reconcile(library, probe=NumberedProbe())

    tracks = client.get("/api/player/browse", params={"folder": ALBUM}).json()["tracks"]
    assert [t["path"] for t in tracks] == [PRAISE_YOU, RIGHT_HERE]


def test_a_folder_that_is_not_one_album_keeps_filename_order():
    rows = [
        {"relative_path": "Singles/B.flac", "album": "Two", "track_no": 1, "disc_no": None},
        {"relative_path": "Singles/A.flac", "album": "One", "track_no": 9, "disc_no": None},
        {"relative_path": "Album/02.flac", "album": "LP", "track_no": 1, "disc_no": 2},
        {"relative_path": "Album/01.flac", "album": "LP", "track_no": 1, "disc_no": 1},
        {"relative_path": "Album/00.flac", "album": "LP", "track_no": 2, "disc_no": 1},
        {"relative_path": "Mixed/02.flac", "album": "LP", "track_no": 1, "disc_no": None},
        {"relative_path": "Mixed/01.flac", "album": "LP", "track_no": None, "disc_no": None},
    ]
    assert [r["relative_path"] for r in library_index._in_album_order(rows)] == [
        "Album/01.flac", "Album/00.flac", "Album/02.flac",
        "Mixed/01.flac", "Mixed/02.flac", "Singles/A.flac", "Singles/B.flac",
    ]


def test_an_older_index_gains_track_numbers_without_losing_its_rows(library):
    with library_index.index_conn() as conn:
        conn.executescript(
            "ALTER TABLE library_files DROP COLUMN track_no;"
            "ALTER TABLE library_files DROP COLUMN disc_no;"
            "PRAGMA user_version = 3;"
        )
        conn.commit()
    library_index.reset_for_tests()
    assert library_index.init_index()

    assert library_index.file_count(library) == 3
    summary = library_index.reconcile(library, probe=NumberedProbe())
    assert summary["probed"] == 3  # every file read again, for its numbers
    tracks = library_index.tracks_under(library, ALBUM)
    assert [t["path"] for t in tracks] == [PRAISE_YOU, RIGHT_HERE]


def test_files_dated_to_the_epoch_are_read_again_too(library):
    """Version 4 marked rows stale with mtime 0, which a file really dated 0 matched."""
    import os
    for path in library.rglob("*.flac"):
        os.utime(path, ns=(0, 0))
    with library_index.index_conn() as conn:
        conn.executescript("UPDATE library_files SET mtime_ns = 0; PRAGMA user_version = 4;")
        conn.commit()
    library_index.reset_for_tests()
    assert library_index.init_index()

    assert library_index.file_count(library) == 3
    assert library_index.reconcile(library, probe=NumberedProbe())["probed"] == 3
    # And having been read, they are left alone like any other file.
    assert library_index.reconcile(library, probe=NumberedProbe())["probed"] == 0


# --- play history ---------------------------------------------------------------

@pytest.fixture
def plays(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import contextmanager
    from library import play_history

    db = tmp_path / "plays.db"
    with sqlite3.connect(db) as conn:
        conn.execute("""CREATE TABLE plays (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, relative_path TEXT NOT NULL,
            artist TEXT NOT NULL DEFAULT '', title TEXT NOT NULL DEFAULT '',
            album TEXT NOT NULL DEFAULT '', duration REAL NOT NULL DEFAULT 0,
            listened_seconds REAL NOT NULL DEFAULT 0, player TEXT NOT NULL DEFAULT 'native',
            played_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")

    @contextmanager
    def conn():
        connection = sqlite3.connect(db)
        try:
            yield connection
        finally:
            connection.close()

    monkeypatch.setattr(play_history, "db_conn", conn)
    # Scrobbling reads real settings; these plays go nowhere but this table.
    from library import scrobbles
    monkeypatch.setattr(scrobbles, "connected_services", lambda user_id: [])
    return conn


def _age_plays(plays, seconds=60):
    """Push every recorded play into the past, out of the double-report window."""
    with plays() as conn:
        conn.execute("UPDATE plays SET played_at = datetime(played_at, ?)", (f"-{seconds} seconds",))
        conn.commit()


def test_listen_stats_follow_tags_across_a_rename_and_keep_older_plays(plays):
    from datetime import datetime, timedelta, timezone
    from library import play_history

    now = datetime.now(timezone.utc).replace(microsecond=0)
    recent = now - timedelta(days=2)
    older = now - timedelta(days=91)

    def record(user_id, path, artist, title, when):
        track = {"path": path, "artist": artist, "title": title, "duration": 300.0}
        assert play_history.record(user_id, track, 150, played_at=when.timestamp())

    record("alice", "old.flac", "The Artist", "Song", older)
    record("alice", "nested/moved.flac", "the artist", "SONG", recent)
    record("alice", "first.flac", "The Artist", "Song", recent - timedelta(days=1))
    record("alice", "older.flac", "The Artist", "Older Song", older)
    record("alice", "live.flac", "The Artist", "Song (Live)", recent)
    record("alice", "untagged.flac", "", "", recent)
    record("bob", "bob.flac", "The Artist", "Song", now)

    stats = play_history.listen_stats("alice")
    latest = recent.strftime("%Y-%m-%d %H:%M:%S")
    assert stats == {
        ("the artist", "song"): (2, latest),
        ("the artist", "song live"): (1, latest),
        ("the artist", "older song"): (0, older.strftime("%Y-%m-%d %H:%M:%S")),
        "untagged.flac": (1, latest),
    }
    assert stats[play_history.listen_key("another-move.flac", "The Artist", "Song")] == (2, latest)
    assert stats[play_history.listen_key("untagged.flac")] == (1, latest)
    assert play_history.listen_stats(None) == {}


def test_a_play_counts_at_half_the_track_or_four_minutes():
    from library.play_history import counts_as_played
    assert counts_as_played(200, 100) and not counts_as_played(200, 99)
    assert counts_as_played(3600, 240) and not counts_as_played(3600, 239)
    assert not counts_as_played(30, 30)  # jingles do not count, however loved
    assert not counts_as_played(0, 500)


def test_reporting_a_play_records_it_once(library, client, plays):
    body = {"path": SONG_2, "listened_seconds": 150}
    assert client.post("/api/player/played", json=body).json() == {"recorded": True}
    # A retry straight afterwards is the same listen, not a second one.
    assert client.post("/api/player/played", json=body).json() == {"recorded": False}

    recent = client.get("/api/player/history").json()["plays"]
    assert [(p["path"], p["artist"], p["title"]) for p in recent] == [(SONG_2, "Blur", "Song 2")]
    assert recent[0]["track"]["path"] == SONG_2


def test_a_recorded_play_is_handed_to_scrobbling_once(library, client, plays, monkeypatch):
    from library import scrobbles
    handed = []
    monkeypatch.setattr(scrobbles, "enqueue", lambda user_id, track, listened, file_path=None, played_at=None:
                        handed.append((user_id, track["title"], listened, file_path, played_at)))
    body = {"path": SONG_2, "listened_seconds": 150}
    client.post("/api/player/played", json=body)
    client.post("/api/player/played", json=body)  # the double report is nobody's scrobble
    client.post("/api/player/played", json={"path": RIGHT_HERE, "listened_seconds": 20})  # nor a skip
    assert handed == [(None, "Song 2", 150, library / SONG_2, None)]


def test_a_play_heard_offline_keeps_the_time_it_was_heard(library, client, plays, monkeypatch):
    import time
    from datetime import datetime, timezone
    from library import scrobbles
    handed = []
    monkeypatch.setattr(scrobbles, "enqueue", lambda user_id, track, listened, file_path=None, played_at=None:
                        handed.append(played_at))
    heard = time.time() - 3 * 3600
    body = {"path": SONG_2, "listened_seconds": 150, "played_at": heard}
    assert client.post("/api/player/played", json=body).json() == {"recorded": True}
    # The reply lost on a bad signal, so the phone sends it again: still one play.
    assert client.post("/api/player/played", json=body).json() == {"recorded": False}
    # A different listen of the same track, heard now, is not mistaken for it.
    assert client.post("/api/player/played", json={"path": SONG_2, "listened_seconds": 150}).json() == {"recorded": True}
    with plays() as conn:
        stamps = [row[0] for row in conn.execute("SELECT played_at FROM plays ORDER BY id")]
    assert stamps[0] == datetime.fromtimestamp(heard, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    assert handed == [heard, None]


def test_concurrent_retries_of_an_offline_play_record_it_once(plays):
    import time
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from library import play_history

    heard = time.time() - 3600
    ready = Barrier(2)

    def send():
        ready.wait(timeout=5)
        return play_history.record(None, {"path": SONG_2, "duration": 300.0}, 150, played_at=heard)

    with ThreadPoolExecutor(2) as pool:
        first, second = pool.submit(send), pool.submit(send)
        assert sorted([first.result(), second.result()]) == [False, True]


@pytest.mark.parametrize("offset", [-40 * 86400, 3600])
def test_a_played_at_from_a_confused_clock_counts_as_now(library, client, plays, offset):
    import time
    from datetime import datetime, timezone
    before = datetime.now(timezone.utc).replace(microsecond=0)
    body = {"path": SONG_2, "listened_seconds": 150, "played_at": time.time() + offset}
    assert client.post("/api/player/played", json=body).json() == {"recorded": True}
    with plays() as conn:
        (stamp,) = conn.execute("SELECT played_at FROM plays").fetchone()
    recorded = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    assert abs((recorded - before).total_seconds()) < 5


def test_played_at_is_believed_only_within_its_window():
    now = 1_800_000_000.0
    assert player._played_at(None, now) is None
    assert player._played_at(now - 86400, now) == now - 86400
    assert player._played_at(now + 30, now) == now  # a clock a little fast is pulled back to now
    assert player._played_at(now + 3600, now) is None
    assert player._played_at(now - 31 * 86400, now) is None


def test_a_peons_play_stays_local(library, peon_client, plays, monkeypatch):
    from library import scrobbles

    monkeypatch.setattr(scrobbles, "enqueue", lambda *args: pytest.fail("peons cannot scrobble"))
    response = peon_client.post("/api/player/played", json={"path": SONG_2, "listened_seconds": 150})
    assert response.json() == {"recorded": True}


def test_a_skipped_track_is_not_a_play(library, client, plays):
    assert client.post("/api/player/played", json={"path": SONG_2, "listened_seconds": 20}).json() == {"recorded": False}
    assert client.get("/api/player/history").json()["plays"] == []


def test_only_library_tracks_can_be_reported(library, client, plays):
    assert client.post("/api/player/played", json={"path": "notes.txt", "listened_seconds": 500}).status_code == 404
    assert client.post("/api/player/played", json={"path": "../etc/passwd", "listened_seconds": 500}).status_code == 400


def test_most_played_counts_by_artist_and_title_and_survives_a_missing_file(library, client, plays):
    for rel in (SONG_2, RIGHT_HERE, SONG_2):
        assert client.post("/api/player/played", json={"path": rel, "listened_seconds": 200}).json()["recorded"]
        _age_plays(plays)
    (library / RIGHT_HERE).unlink()
    library_index.remove_file(library / RIGHT_HERE)

    top = client.get("/api/player/most-played").json()["tracks"]
    assert [(t["title"], t["plays"]) for t in top] == [("Song 2", 2), ("Right Here", 1)]
    assert top[0]["track"] and top[1]["track"] is None  # history outlives the file

    artists = client.get("/api/player/top-artists").json()["artists"]
    assert [(a["artist"], a["plays"]) for a in artists] == [("Blur", 2), ("Fatboy Slim", 1)]


def test_history_is_per_account_and_can_be_cleared(library, client, plays):
    from library import play_history
    play_history.record("someone-else", {"path": SONG_2, "artist": "Blur", "title": "Song 2", "duration": 300}, 200)
    assert client.get("/api/player/history").json()["plays"] == []

    client.post("/api/player/played", json={"path": SONG_2, "listened_seconds": 200})
    assert client.delete("/api/player/history").json() == {"deleted": 1}
    assert client.get("/api/player/history").json()["plays"] == []
    assert len(play_history.recent("someone-else")) == 1



def test_a_night_comes_back_in_the_order_it_was_heard(library, client, plays):
    """Turn a night into a playlist: the plays between two times, oldest first."""
    from datetime import datetime, timezone
    from library import play_history
    evening = lambda hour, minute=0: datetime(2026, 11, 28, hour, minute, tzinfo=timezone.utc).timestamp()
    heard = [(SONG_2, evening(17, 50)), (RIGHT_HERE, evening(19, 5)), (SONG_2, evening(21, 30)), (RIGHT_HERE, evening(23, 59))]
    for rel, when in heard:
        assert play_history.record(None, {"path": rel, "title": rel, "duration": 300.0}, 200, played_at=when)
    play_history.record("someone-else", {"path": SONG_2, "duration": 300.0}, 200, played_at=evening(20))

    night = client.get("/api/player/history", params={"since": "2026-11-28T18:00:00Z", "until": "2026-11-28T23:59:00Z"}).json()["plays"]
    assert [(p["path"], p["played_at"]) for p in night] == [(RIGHT_HERE, "2026-11-28 19:05:00"), (SONG_2, "2026-11-28 21:30:00")]
    assert all(p["track"] for p in night)

    # The browser sends local time with its offset; 18:00 in UTC+2 is 16:00 UTC.
    offset = client.get("/api/player/history", params={"since": "2026-11-28T18:00:00+02:00", "until": "2026-11-28T20:00:00+02:00"}).json()["plays"]
    assert [p["path"] for p in offset] == [SONG_2]

    # The ordinary list is untouched: newest first.
    assert [p["path"] for p in client.get("/api/player/history").json()["plays"]][:2] == [RIGHT_HERE, SONG_2]


@pytest.mark.parametrize("params, detail", [
    ({"since": "2026-11-28T18:00:00Z"}, "Give both a start and an end"),
    ({"since": "2026-11-28T18:00:00Z", "until": "2026-11-28T17:00:00Z"}, "The end has to come after the start"),
    ({"since": "2026-11-01T00:00:00Z", "until": "2026-11-28T00:00:00Z"}, "Pick a week or less"),
    ({"since": "teatime", "until": "2026-11-28T00:00:00Z"}, "'since' is not a time this player can read"),
])
def test_a_night_needs_a_sensible_start_and_end(library, client, plays, params, detail):
    response = client.get("/api/player/history", params=params)
    assert response.status_code == 400
    assert response.json()["detail"] == detail

# --- saving the queue -----------------------------------------------------------

def test_the_queue_saves_as_a_playlist_of_what_the_library_holds(library, client, monkeypatch):
    made = {}

    def fake_create(user_id, name, entries=None, **_):
        made.update(name=name, entries=entries)
        return {"path": f"Playlists/{name}.m3u", "name": name, "mtime_ns": "1", "entries": len(entries)}

    monkeypatch.setattr(player.playlist_files, "create_playlist", fake_create)
    data = client.post("/api/player/queue-playlist", json={
        "name": "Friday", "paths": [SONG_2, "Singles/Gone.flac", RIGHT_HERE]}).json()

    assert made["entries"] == [{"file": str(library / SONG_2)}, {"file": str(library / RIGHT_HERE)}]
    assert (data["entries"], data["skipped"]) == (2, 1)
    assert client.post("/api/player/queue-playlist", json={"name": "Empty", "paths": ["Singles/Gone.flac"]}).status_code == 400
    # Older clients can still export a queue larger than the playback limit.
    exported = client.post("/api/player/queue-playlist", json={"name": "Long Friday", "paths": [SONG_2] * 2001})
    assert exported.status_code == 200
    assert (exported.json()["entries"], exported.json()["skipped"]) == (2000, 1)


# --- adding the current track to a playlist -------------------------------------

def test_the_current_track_is_added_to_a_playlist_as_a_library_file(library, client, monkeypatch):
    asked = {}

    def fake_append(user_id, rel, file, mtime_ns=None):
        asked.update(rel=rel, file=file)
        return {"path": rel, "name": "Mix", "mtime_ns": "2", "entries": 3, "added": True}

    monkeypatch.setattr(player.playlist_files, "append_to_playlist", fake_append)
    data = client.post("/api/player/playlist-add", json={"path": "Playlists/Mix.m3u", "track": SONG_2}).json()

    assert asked == {"rel": "Playlists/Mix.m3u", "file": str(library / SONG_2)}
    assert (data["added"], data["entries"]) == (True, 3)


def test_only_indexed_tracks_can_be_added_to_a_playlist(library, client, monkeypatch):
    def never(*_args, **_kwargs):
        raise AssertionError("nothing should reach the playlist")

    monkeypatch.setattr(player.playlist_files, "append_to_playlist", never)
    add = lambda track: client.post("/api/player/playlist-add", json={"path": "Playlists/Mix.m3u", "track": track})
    assert add("Singles/Gone.flac").status_code == 404
    assert add("notes.txt").status_code == 404
    assert add("Singles/../../etc/passwd").status_code == 400


def test_a_playlist_refusal_is_passed_on(library, client, monkeypatch):
    def refuse(*_args, **_kwargs):
        raise player.playlist_files.PlaylistFileError(403, "A watched playlist rebuilds this file")

    monkeypatch.setattr(player.playlist_files, "append_to_playlist", refuse)
    response = client.post("/api/player/playlist-add", json={"path": "Playlists/Daily.m3u", "track": SONG_2})
    assert response.status_code == 403
    assert "watched" in response.json()["detail"]


# --- converted copies -----------------------------------------------------------

@pytest.fixture
def ffmpeg(tmp_path, monkeypatch):
    """A stand-in ffmpeg that writes what it was asked to, and counts the asking."""
    import subprocess
    from library import player_transcode
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        Path(cmd[-1]).write_bytes(b"converted:" + cmd[cmd.index("-c:a") + 1].encode())
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(player_transcode.subprocess, "run", run)
    monkeypatch.setattr(player_transcode, "cache_dir", lambda: tmp_path / "copies")
    return calls


def test_a_lossless_file_is_converted_to_flac_once_and_served_with_ranges(library, client, ffmpeg):
    first = client.get("/api/player/stream", params={"path": SONG_2, "transcode": 1})
    assert first.status_code == 200
    assert first.headers["content-type"] == "audio/flac"
    assert first.content == b"converted:flac"
    part = client.get("/api/player/stream", params={"path": SONG_2, "transcode": 1}, headers={"Range": "bytes=0-8"})
    assert part.status_code == 206 and part.content == b"converted"
    assert len(ffmpeg) == 1  # the second request came from the cache


def test_lossy_originals_become_mp3_and_lossless_ones_stay_lossless():
    from library.player_transcode import target_for
    assert [target_for(c) for c in ("alac", "aiff", "wav")] == ["flac"] * 3
    assert [target_for(c) for c in ("opus", "vorbis", "aac", None)] == ["mp3"] * 4


def test_a_changed_original_gets_a_fresh_copy(library, client, ffmpeg):
    client.get("/api/player/stream", params={"path": SONG_2, "transcode": 1})
    (library / SONG_2).write_bytes(b"an upgraded file, somewhat longer")
    library_index.reconcile(library, probe=Probe())
    client.get("/api/player/stream", params={"path": SONG_2, "transcode": 1})
    assert len(ffmpeg) == 2


def test_only_the_newest_copies_are_kept(library, ffmpeg, monkeypatch):
    from library import player_transcode
    monkeypatch.setattr(player_transcode, "PLAYER_TRANSCODE_CACHE_FILES", 2)
    for rel in (SONG_2, RIGHT_HERE, PRAISE_YOU):
        player_transcode.converted_copy(library / rel, "flac")
    assert len(list(player_transcode.cache_dir().iterdir())) == 2


def test_a_copy_can_be_carried_on_from_the_middle(library, client, ffmpeg):
    """If-Range names the copy already half fetched; a new ETag would mean starting again."""
    ask = {"path": SONG_2, "quality": "medium"}
    etag = client.get("/api/player/stream", params=ask).headers["etag"]
    for _ in range(2):
        time.sleep(0.02)
        part = client.get("/api/player/stream", params=ask, headers={"Range": "bytes=4-8", "If-Range": etag})
        assert part.status_code == 206 and part.headers["etag"] == etag


def test_a_copy_asked_for_again_outlives_a_newer_one(library, ffmpeg, monkeypatch):
    from library import player_transcode
    monkeypatch.setattr(player_transcode, "PLAYER_TRANSCODE_CACHE_FILES", 2)
    old, newer, again, newest = (player_transcode.converted_copy(library / rel, "flac")[0]
                                 for rel in (SONG_2, RIGHT_HERE, SONG_2, PRAISE_YOU) if not time.sleep(0.02))
    assert old == again and old.exists() and newest.exists() and not newer.exists()


def test_conversion_is_held_to_the_same_index_rule_as_the_stream(library, client, ffmpeg):
    assert client.get("/api/player/stream", params={"path": "notes.txt", "transcode": 1}).status_code == 404
    assert ffmpeg == []


def test_a_failed_conversion_says_so_and_leaves_nothing_behind(library, client, monkeypatch, tmp_path):
    import subprocess
    from library import player_transcode
    monkeypatch.setattr(player_transcode, "cache_dir", lambda: tmp_path / "copies")
    monkeypatch.setattr(player_transcode.subprocess, "run",
                        lambda cmd, **k: subprocess.CompletedProcess(cmd, 1, b"", b"Invalid data found\n"))
    reply = client.get("/api/player/stream", params={"path": SONG_2, "transcode": 1})
    assert reply.status_code == 500 and "Invalid data found" in reply.json()["detail"]
    assert list((tmp_path / "copies").iterdir()) == []


# --- smaller copies for a slow connection -----------------------------------------

def test_a_device_on_a_slow_line_gets_a_smaller_opus_copy(library, client, ffmpeg):
    reply = client.get("/api/player/stream", params={"path": SONG_2, "quality": "medium"})
    assert reply.status_code == 200
    assert reply.headers["content-type"] == "audio/ogg"
    assert reply.content == b"converted:libopus"
    assert ffmpeg[0][ffmpeg[0].index("-b:a") + 1] == "160k"


def test_a_browser_without_opus_gets_mp3_at_the_same_bitrate(library, client, ffmpeg):
    reply = client.get("/api/player/stream", params={"path": SONG_2, "quality": "low", "target": "mp3"})
    assert reply.headers["content-type"] == "audio/mpeg"
    assert ffmpeg[0][ffmpeg[0].index("-b:a") + 1] == "96k"


def test_each_quality_has_its_own_copy_and_reuses_it(library, client, ffmpeg):
    for quality in ("medium", "medium", "high"):
        client.get("/api/player/stream", params={"path": SONG_2, "quality": quality})
    assert [cmd[cmd.index("-b:a") + 1] for cmd in ffmpeg] == ["160k", "256k"]
    client.get("/api/player/stream", params={"path": SONG_2, "transcode": 1})
    assert len(ffmpeg) == 3, "a compatibility copy is not a reduced one"


def test_a_lossy_file_already_that_small_goes_as_it_is(library, client, ffmpeg, monkeypatch):
    from routes import player as player_routes
    monkeypatch.setattr(player_routes.library_index, "tracks_by_path",
                        lambda root, rels: {rel: {"codec": "opus", "bitrate_kbps": 128} for rel in rels})
    reply = client.get("/api/player/stream", params={"path": SONG_2, "quality": "high"})
    assert reply.status_code == 200 and ffmpeg == []
    assert reply.content == (library / SONG_2).read_bytes()
    client.get("/api/player/stream", params={"path": SONG_2, "quality": "low"})
    assert len(ffmpeg) == 1, "but 128 kbps is worth shrinking to 96"


def test_quality_and_target_are_checked(library, client, ffmpeg):
    assert client.get("/api/player/stream", params={"path": SONG_2, "quality": "ultra"}).status_code == 400
    assert client.get("/api/player/stream", params={"path": SONG_2, "quality": "low", "target": "wav"}).status_code == 400
    assert client.get("/api/player/stream", params={"path": "notes.txt", "quality": "low"}).status_code == 404
    assert ffmpeg == []


def test_what_is_worth_reducing():
    from library.player_transcode import worth_reducing
    assert worth_reducing("flac", 900, "high") and worth_reducing("alac", 0, "low")
    assert worth_reducing("mp3", 320, "medium") and worth_reducing("aac", 0, "medium")
    assert not worth_reducing("opus", 160, "medium") and not worth_reducing("mp3", 96, "low")


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="needs ffmpeg")
def test_a_real_flac_becomes_a_real_opus_at_48khz(tmp_path, monkeypatch):
    import json
    import subprocess
    from library import player_transcode
    monkeypatch.setattr(player_transcode, "cache_dir", lambda: tmp_path / "copies")
    source = tmp_path / "tone.flac"
    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                    "sine=frequency=440:sample_rate=44100:duration=3", "-ac", "2", str(source)], check=True)
    copy, mime = player_transcode.reduced_copy(source, "low")
    probe = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(copy)],
                                      capture_output=True, check=True).stdout)["streams"][0]
    assert mime == "audio/ogg" and copy.suffix == ".opus"
    assert probe["codec_name"] == "opus" and probe["sample_rate"] == "48000"
    assert copy.stat().st_size < source.stat().st_size


# --- browsing by artist ---------------------------------------------------------

def test_artists_are_listed_with_their_counts(library, client):
    data = client.get("/api/player/artists").json()
    assert data["index_ready"] is True
    assert [(a["name"], a["tracks"], a["albums"]) for a in data["artists"]] == [
        ("Blur", 1, 1), ("Fatboy Slim", 2, 1)]


def test_an_artists_tracks_come_album_by_album_in_track_order(library, client, monkeypatch):
    for rel in (RIGHT_HERE, PRAISE_YOU):
        (library / rel).write_bytes(b"changed:" + rel.encode())
    library_index.reconcile(library, probe=NumberedProbe())
    key = next(a["key"] for a in client.get("/api/player/artists").json()["artists"] if a["name"] == "Fatboy Slim")

    tracks = client.get("/api/player/artist", params={"key": key}).json()["tracks"]
    assert [t["path"] for t in tracks] == [PRAISE_YOU, RIGHT_HERE]
    assert client.get("/api/player/artist", params={"key": "nobody at all"}).json()["tracks"] == []
    assert client.get("/api/player/artist").status_code == 400

    monkeypatch.setattr(player, "FOLDER_TRACK_LIMIT", 1)
    limited = client.get("/api/player/artist", params={"key": key}).json()
    assert limited["truncated"] is True
    assert [t["path"] for t in limited["tracks"]] == [PRAISE_YOU]


# --- a download joining the queue -----------------------------------------------

@pytest.fixture
def jobs(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import contextmanager

    db = tmp_path / "jobs.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, user_id TEXT, status TEXT, final_path TEXT)")

    @contextmanager
    def conn():
        connection = sqlite3.connect(db)
        try:
            yield connection
            connection.commit()
        finally:
            connection.close()

    monkeypatch.setattr(player, "db_conn", conn)

    def add(job_id, status, final_path=None, user_id=None):
        with conn() as c:
            c.execute("INSERT OR REPLACE INTO jobs VALUES (?, ?, ?, ?)", (job_id, user_id, status, final_path))
    return add


def test_a_finished_download_is_handed_to_the_player_as_a_track(library, client, jobs):
    jobs("a", "downloading")
    assert client.get("/api/player/job-track", params={"job_id": "a"}).json() == {"state": "waiting", "track": None}

    jobs("a", "completed", str(library / SONG_2))
    data = client.get("/api/player/job-track", params={"job_id": "a"}).json()
    assert data["state"] == "ready" and data["track"]["path"] == SONG_2


def test_a_download_not_yet_indexed_is_still_waiting_and_a_failed_one_says_so(library, client, jobs):
    jobs("b", "completed", str(library / "Singles/Blur/Not Indexed Yet.flac"))
    assert client.get("/api/player/job-track", params={"job_id": "b"}).json()["state"] == "waiting"
    jobs("c", "failed")
    assert client.get("/api/player/job-track", params={"job_id": "c"}).json()["state"] == "failed"
    jobs("d", "completed", "/somewhere/else/entirely.flac")
    assert client.get("/api/player/job-track", params={"job_id": "d"}).json()["state"] == "failed"
    assert client.get("/api/player/job-track", params={"job_id": "nope"}).status_code == 404


# --- lyric search and the main app's hand-over ----------------------------------

def test_one_track_by_path_for_the_main_apps_hand_over(library, client):
    r = client.get("/api/player/track", params={"path": RIGHT_HERE})
    assert r.status_code == 200 and r.json()["track"]["path"] == RIGHT_HERE

    assert client.get("/api/player/track", params={"path": "Nobody/Never.flac"}).status_code == 404
    assert client.get("/api/player/track", params={"path": "../etc/passwd"}).status_code == 400


def test_player_lyric_search_is_library_only_and_quiet_about_short_queries(library, client, monkeypatch):
    from library import lyrics_index

    asked = []
    hit = {"path": RIGHT_HERE, "title": "Right Here", "lyric_line": "an invented line about trams"}
    monkeypatch.setattr(lyrics_index, "search", lambda root, line, limit=20: asked.append((str(root), line)) or [hit])

    assert client.get("/api/player/lyrics", params={"q": "two words"}).json() == {"index_ready": True, "tracks": []}
    assert not asked, "two words never reach the index"

    data = client.get("/api/player/lyrics", params={"q": "  invented   line about trams "}).json()
    assert data == {"index_ready": True, "tracks": [hit]}
    assert asked == [(str(library), "invented line about trams")]

    monkeypatch.setattr(lyrics_index, "search", lambda root, line, limit=20: None)
    assert client.get("/api/player/lyrics", params={"q": "invented line about trams"}).json() == {"index_ready": False, "tracks": []}


def test_track_lyrics_keep_sorted_timings_after_the_lrc_offset(library, client):
    (library / SONG_2).with_suffix(".lrc").write_text(
        "\ufeff[ar:An artist]\n[00:05.625] [00:01.50]<00:01.50>First line\n"
        "[00:03]\n[00:00:10]Opening line\n[OFFSET: +250]\n", encoding="utf-8",
    )
    response = client.get("/api/player/track/lyrics", params={"path": SONG_2})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    assert response.json() == {"lyrics": {
        "source": "sidecar", "text": "First line\nOpening line",
        "lines": [
            {"time": 0, "text": "Opening line"}, {"time": 1.25, "text": "First line"},
            {"time": 2.75, "text": ""}, {"time": 5.375, "text": "First line"},
        ],
    }}


def test_track_lyrics_prefer_timing_then_the_sidecar(library, client):
    endpoint = "/api/player/track/lyrics"
    params = {"path": SONG_2}
    assert client.get(endpoint, params=params).json() == {"lyrics": None}

    def embed(text):
        with library_index.index_conn() as conn:
            conn.execute("UPDATE library_files SET embedded_lyrics = ? WHERE relative_path = ?", (text, SONG_2))
            conn.commit()

    sidecar = (library / SONG_2).with_suffix(".lrc")
    sidecar.write_text("Plain sidecar\n\nAnother verse", encoding="utf-8")
    embed("[offset:-200]\n[00:01.25]Timed tag")
    assert client.get(endpoint, params=params).json()["lyrics"] == {
        "source": "embedded", "text": "Timed tag", "lines": [{"time": 1.45, "text": "Timed tag"}],
    }
    sidecar.write_text("[00:01.25]Timed sidecar", encoding="utf-8")
    assert client.get(endpoint, params=params).json()["lyrics"]["source"] == "sidecar"

    sidecar.write_text("Plain sidecar\n\nAnother verse", encoding="utf-8")
    embed("Plain tag")
    assert client.get(endpoint, params=params).json()["lyrics"] == {
        "source": "sidecar", "text": "Plain sidecar\n\nAnother verse", "lines": [],
    }
    sidecar.unlink()
    assert client.get(endpoint, params=params).json()["lyrics"] == {
        "source": "embedded", "text": "Plain tag", "lines": [],
    }


def test_track_lyrics_follow_the_library_boundary(library, peon_client, tmp_path, monkeypatch):
    endpoint = "/api/player/track/lyrics"
    params = {"path": SONG_2}
    sidecar = (library / SONG_2).with_suffix(".lrc")
    secret = tmp_path / "secret.lrc"
    secret.write_text("Outside this library", encoding="utf-8")
    sidecar.symlink_to(secret)
    assert peon_client.get(endpoint, params=params).json() == {"lyrics": None}

    sidecar.unlink()
    sidecar.write_text("Local lyrics", encoding="utf-8")
    assert peon_client.get(endpoint, params=params).json()["lyrics"]["text"] == "Local lyrics"
    assert peon_client.get(endpoint, params={"path": "../secret.lrc"}).status_code == 400
    assert peon_client.get(endpoint, params={"path": "Unindexed.flac"}).status_code == 404

    peon_client.headers.pop("Authorization")
    assert peon_client.get(endpoint, params=params).status_code == 401
    peon_client.headers["Authorization"] = "Bearer peon-session"
    monkeypatch.setattr(player, "get_setting", lambda key, default, user_id: str(tmp_path / "other"))
    assert peon_client.get(endpoint, params=params).status_code == 404


def test_track_lyrics_fetch_and_keep_what_the_library_lacks(library, client, monkeypatch):
    endpoint = "/api/player/track/lyrics"
    params = {"path": SONG_2}
    sidecar = (library / SONG_2).with_suffix(".lrc")
    asked = []
    found = {"text": None}
    monkeypatch.setattr(player.lyrics_fetch, "fetch_lyrics",
                        lambda artist, title: asked.append((artist, title)) or found["text"])

    # Nothing on LRClib: asked once, then left alone for a while.
    assert client.get(endpoint, params=params).json() == {"lyrics": None}
    assert client.get(endpoint, params=params).json() == {"lyrics": None}
    assert len(asked) == 1 and all(asked[0])
    assert not sidecar.exists()

    player._LRCLIB_MISSES.clear()
    found["text"] = "[00:02.00]Woo hoo"
    assert client.get(endpoint, params=params).json()["lyrics"] == {
        "source": "lrclib", "text": "Woo hoo", "lines": [{"time": 2, "text": "Woo hoo"}],
    }
    assert sidecar.read_text(encoding="utf-8") == "[00:02.00]Woo hoo"
    assert client.get(endpoint, params=params).json()["lyrics"]["source"] == "sidecar"
    assert len(asked) == 2


def test_track_lyrics_never_fetch_over_an_existing_sidecar_or_when_off(library, client, monkeypatch, tmp_path):
    endpoint = "/api/player/track/lyrics"
    params = {"path": SONG_2}
    asked = []
    monkeypatch.setattr(player.lyrics_fetch, "fetch_lyrics", lambda artist, title: asked.append(1) or "Fetched")

    sidecar = (library / SONG_2).with_suffix(".lrc")
    secret = tmp_path / "secret.lrc"
    secret.write_text("", encoding="utf-8")
    sidecar.symlink_to(secret)
    assert client.get(endpoint, params=params).json() == {"lyrics": None}
    assert secret.read_text(encoding="utf-8") == ""

    sidecar.unlink()
    sidecar.write_text("", encoding="utf-8")
    assert client.get(endpoint, params=params).json() == {"lyrics": None}

    sidecar.unlink()
    monkeypatch.setattr(player, "get_setting_bool", lambda key, default=False: key != "enable_lyrics")
    assert client.get(endpoint, params=params).json() == {"lyrics": None}
    assert asked == [] and not sidecar.exists()


def test_track_lyrics_bound_the_sidecar_and_expanded_cues(library, client):
    from library.lyrics_index import MAX_LRC_BYTES

    sidecar = (library / SONG_2).with_suffix(".lrc")
    params = {"path": SONG_2}
    sidecar.write_bytes(b"x" * (MAX_LRC_BYTES + 1))
    assert client.get("/api/player/track/lyrics", params=params).json() == {"lyrics": None}

    text = "a lovely long line " * 1000 + "and a coda"
    sidecar.write_text("[00:01.23]" * 500 + text, encoding="utf-8")
    assert client.get("/api/player/track/lyrics", params=params).json()["lyrics"] == {
        "source": "sidecar", "text": text, "lines": [],
    }


# --- carry on where you left off ----------------------------------------------

@pytest.fixture
def places(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import contextmanager
    from library import resume

    db = tmp_path / "resume.db"
    with sqlite3.connect(db) as conn:
        conn.execute("""CREATE TABLE player_resume (
            user_key TEXT PRIMARY KEY, device_id TEXT NOT NULL DEFAULT '', device TEXT NOT NULL DEFAULT '',
            path TEXT NOT NULL, position_ms INTEGER NOT NULL DEFAULT 0, queue TEXT NOT NULL DEFAULT '[]',
            queue_index INTEGER NOT NULL DEFAULT 0, updated_at REAL NOT NULL)""")

    @contextmanager
    def conn():
        connection = sqlite3.connect(db)
        try:
            yield connection
        finally:
            connection.close()

    monkeypatch.setattr(resume, "db_conn", conn)
    return conn


def _place(**overrides):
    body = {"device_id": "phone-1", "device": "Pixel", "path": PRAISE_YOU, "position_ms": 61_000,
            "queue": [RIGHT_HERE, PRAISE_YOU, SONG_2], "index": 1}
    return {**body, **overrides}


def test_nothing_saved_means_nothing_to_carry_on_from(library, client, places):
    assert client.get("/api/player/resume").json() == {"resume": None}


def test_a_saved_place_comes_back_with_its_queue(library, client, places):
    assert client.put("/api/player/resume", json=_place()).json() == {"saved": True}
    place = client.get("/api/player/resume").json()["resume"]
    assert place["device"] == "Pixel" and place["device_id"] == "phone-1"
    assert place["track"]["path"] == PRAISE_YOU and place["position_ms"] == 61_000
    assert [t["path"] for t in place["queue"]] == [RIGHT_HERE, PRAISE_YOU, SONG_2]
    assert place["index"] == 1 and place["updated_at"]


def test_a_position_update_keeps_the_queue(library, client, places):
    client.put("/api/player/resume", json=_place())
    client.put("/api/player/resume", json=_place(device_id="web-1", device="Web player", position_ms=90_000, queue=None, index=0))
    place = client.get("/api/player/resume").json()["resume"]
    assert place["device"] == "Web player" and place["position_ms"] == 90_000
    assert [t["path"] for t in place["queue"]] == [RIGHT_HERE, PRAISE_YOU, SONG_2] and place["index"] == 1


def test_tracks_that_have_gone_drop_out_and_the_index_follows(library, client, places):
    client.put("/api/player/resume", json=_place(queue=["Gone/Away.flac", RIGHT_HERE, PRAISE_YOU], index=2))
    place = client.get("/api/player/resume").json()["resume"]
    assert [t["path"] for t in place["queue"]] == [RIGHT_HERE, PRAISE_YOU] and place["index"] == 1


def test_a_place_on_a_track_that_has_gone_is_no_place(library, client, places):
    client.put("/api/player/resume", json=_place(path="Gone/Away.flac", queue=["Gone/Away.flac"], index=0))
    assert client.get("/api/player/resume").json() == {"resume": None}


def test_a_queue_that_lost_the_track_plays_it_alone(library, client, places):
    client.put("/api/player/resume", json=_place(queue=[RIGHT_HERE, SONG_2], index=1))
    place = client.get("/api/player/resume").json()["resume"]
    assert [t["path"] for t in place["queue"]] == [PRAISE_YOU] and place["index"] == 0


@pytest.mark.parametrize("bad", [{"path": "../outside.flac"}, {"queue": ["ok.flac", "../../etc/passwd"]}, {"device_id": ""}])
def test_resume_refuses_paths_that_climb_and_nameless_devices(library, client, places, bad):
    assert client.put("/api/player/resume", json=_place(**bad)).status_code in (400, 422)
