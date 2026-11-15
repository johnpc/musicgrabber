"""The Webamp player's routes.

What matters most: the stream serves only files the library index holds for
the asking user, whatever the path says, so it never becomes a polite way to
read anything else on the box. After that: browse, search and playlists hand
Webamp tracks it can actually play, and the page carries the one CSP
relaxation Milkdrop needs and nothing more.

A real temporary library and index, a fake probe, and the app's real
middleware in open single-user mode.
"""

import sys
from pathlib import Path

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


# --- the stream ---------------------------------------------------------------

def test_an_indexed_file_streams_with_range_requests(library, client):
    r = client.get("/api/player/stream", params={"path": RIGHT_HERE}, headers={"Range": "bytes=0-5"})
    assert r.status_code == 206
    assert r.content == b"audio:"
    assert r.headers["content-type"] == "audio/flac"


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


def test_a_folder_path_cannot_climb_out(library, client):
    assert client.get("/api/player/browse", params={"folder": "Albums/../.."}).status_code == 400


def test_an_unindexed_root_says_so_rather_than_claiming_to_be_empty(library, client, monkeypatch, tmp_path):
    monkeypatch.setattr(player, "get_setting", lambda key, default="", user_id=None: str(tmp_path / "elsewhere"))
    assert client.get("/api/player/browse").json()["index_ready"] is False
    assert client.get("/api/player/search", params={"q": "praise"}).json()["index_ready"] is False


def test_search_finds_tracks_with_paths_webamp_can_stream(library, client):
    data = client.get("/api/player/search", params={"q": "praise"}).json()
    assert [t["path"] for t in data["tracks"]] == [PRAISE_YOU]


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


def test_peons_get_no_playlists(library, client, monkeypatch):
    from routes import common
    monkeypatch.setattr(common, "_is_peon", lambda request: True)
    assert client.get("/api/player/playlists").status_code == 403
    assert client.get("/api/player/playlist", params={"path": "Playlists/Mix.m3u"}).status_code == 403


# --- the page -------------------------------------------------------------------

@pytest.mark.parametrize("path", ["/player", "/player2"])
def test_the_page_relaxes_the_csp_for_webassembly_and_nothing_else(client, path):
    page = client.get(path)
    assert page.status_code == 200
    assert 'type="module"' in page.text and "__ROOT_PATH__" not in page.text
    csp = page.headers["content-security-policy"]
    assert "script-src 'self' 'wasm-unsafe-eval';" in csp
    assert csp.replace(" 'wasm-unsafe-eval'", "") == middleware.CONTENT_SECURITY_POLICY
    assert "unsafe-eval'" not in csp.replace("'wasm-unsafe-eval'", "")


def test_the_main_page_keeps_the_strict_policy(client):
    assert "wasm-unsafe-eval" not in client.get("/").headers["content-security-policy"]


@pytest.mark.parametrize("path", ["/player", "/player2"])
def test_player_shell_is_public_even_when_the_library_requires_a_login(client, monkeypatch, path):
    monkeypatch.setattr(middleware, "_check_users_exist", lambda: True)
    assert client.get(path).status_code == 200
    assert client.get("/api/player/browse").status_code == 401
