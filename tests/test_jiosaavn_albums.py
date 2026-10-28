"""An album JioSaavn lists itself, for the music MusicBrainz has never heard of.

*Aashiqui 2* is under neither of its composers on MusicBrainz (Reddit,
2026-10-26), so the album link on a JioSaavn result opens JioSaavn's own
tracklist, and the download takes every track off that album.
"""

import dataclasses
import json
import os
import queue
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import db
from core.models import AlbumDownloadRequest
from ingest import albums
from ingest import bulk_import
from sources import jiosaavn
from sources.base import Source
from tests.test_jiosaavn import REAL_ENCRYPTED, _song

ALBUM = {
    "id": "1139549", "title": "Aashiqui 2", "year": "2013", "image": "https://c.saavncdn.com/430/Aashiqui-2-150x150.jpg",
    "more_info": {"artistMap": {"primary_artists": [{"name": "Jeet Gannguli"}, {"name": " Mithoon"}]}},
    "list": [
        {**_song("Tum Hi Ho", ("Arijit Singh",), "262", song_id="aRZbUYD7"), "year": "2013"},
        {**_song("Sunn Raha Hai (Male)", ("Ankit Tiwari",), "390", song_id="f8mUyKki"), "year": "2013"},
        {**_song("Tum Hi Ho", ("Arijit Singh",), "262", song_id="dupe0001"), "year": "2013"},
        {**_song("No Stream", ("Nobody",), "100", encrypted="", song_id="nostream"), "year": "2013"},
    ],
}


for _song_in_album in ALBUM["list"]:
    _song_in_album["more_info"].update({"album": "Aashiqui 2", "album_id": "1139549"})


@pytest.fixture(autouse=True)
def jiosaavn_album(monkeypatch):
    jiosaavn._album_details.cache_clear()
    monkeypatch.setattr(jiosaavn, "_api", lambda call, **params: ALBUM if call == "content.getAlbumDetails" else {})
    yield
    jiosaavn._album_details.cache_clear()


def test_the_tracklist_is_the_albums_own_in_its_own_order():
    album = jiosaavn.album_of("1139549")

    assert (album["title"], album["year"], album["artist"]) == ("Aashiqui 2", "2013", "Jeet Gannguli, Mithoon")
    assert [(t["title"], t["artist"], t["seconds"]) for t in album["tracks"]][:2] == [
        ("Tum Hi Ho", "Arijit Singh", 262), ("Sunn Raha Hai (Male)", "Ankit Tiwari", 390)]
    assert "500x500" in album["thumbnail"]


@pytest.mark.parametrize("album_id", ["", "../etc", "abc", "12 34"])
def test_only_a_plain_album_number_is_asked_for(album_id):
    assert jiosaavn.album_of(album_id) is None


def test_an_album_it_cannot_read_is_none(monkeypatch):
    def boom(call, **params):
        raise OSError("JioSaavn is having a day")
    monkeypatch.setattr(jiosaavn, "_api", boom)

    assert jiosaavn.album_of("1139549") is None
    assert jiosaavn.album_picks("1139549", ["Tum Hi Ho"]) == {}


def test_each_title_is_pinned_to_the_albums_own_copy_of_it():
    picks = jiosaavn.album_picks("1139549", ["Sunn Raha Hai (Male)", "Tum Hi Ho", "Tum Hi Ho", "No Stream", "Not There"])

    # A title twice on one album is handed out in album order; no stream or no
    # such song is left for the ordinary search.
    assert sorted(picks) == [0, 1, 2]
    assert [picks[i]["video_id"] for i in (0, 1, 2)] == ["js_f8mUyKki", "js_aRZbUYD7", "js_dupe0001"]
    assert picks[0]["source"] == "jiosaavn" and picks[0]["album_id"] == "1139549"
    assert picks[0]["source_url"].endswith("_320.mp4")


def test_it_is_registered_as_a_source_that_lists_albums():
    assert jiosaavn.SOURCE.album_of is jiosaavn.album_of and jiosaavn.SOURCE.album_picks is jiosaavn.album_picks


def test_a_source_lists_albums_and_picks_from_them_or_neither():
    with pytest.raises(ValueError, match="pair"):
        dataclasses.replace(jiosaavn.SOURCE, album_picks=None)


def test_a_search_result_names_its_album():
    song = _song()
    song["more_info"]["album_id"] = "1139549"
    song["more_info"]["album"] = "Aashiqui 2"
    result = jiosaavn._result_of(song, "Tum Hi Ho", "Arijit Singh", 262, "https://aac.saavncdn.com/x_320.mp4", 320, 0, [])

    assert (result["album"], result["album_id"]) == ("Aashiqui 2", "1139549")


# ---------------------------------------------------------------------------
# Queueing it
# ---------------------------------------------------------------------------

@pytest.fixture
def fresh_db(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "albums.db")
    monkeypatch.setattr(db, "_DB_POOL_SIZE", 4)
    monkeypatch.setattr(db, "_db_pool", queue.LifoQueue(maxsize=4))
    monkeypatch.setattr(db, "_db_pool_created", 0)
    monkeypatch.setattr(db, "_db_pool_lock", threading.Lock())
    db.init_db()


@pytest.fixture
def queued(monkeypatch, tmp_path, fresh_db):
    album_dir = tmp_path / "Albums" / "Jeet Gannguli, Mithoon" / "Aashiqui 2 (2013)"
    def status(artist, title, tracks, **k):
        tracks = [dict(t) for t in tracks]  # the real thing shares these dicts between its lists too
        return {"album_dir": album_dir, "tracks": tracks, "existing_tracks": [],
                "missing_tracks": tracks, "m3u_files": []}
    monkeypatch.setattr(albums, "album_track_status", status)
    monkeypatch.setattr(Source, "enabled", lambda self, user_id=None: True)
    calls = []
    import ingest.bulk_import

    def start(**kwargs):
        calls.append(kwargs)
        return "import-1"
    monkeypatch.setattr(ingest.bulk_import, "start_bulk_import_for_tracks", start)
    return album_dir, calls


def test_the_album_is_queued_without_a_musicbrainz_release(queued):
    album_dir, calls = queued

    result = albums.queue_album_download(
        "Jeet Gannguli, Mithoon", "Aashiqui 2", "", source_id="jiosaavn", source_album_id="1139549")

    assert result["import_id"] == "import-1" and result["track_count"] == 4
    (call,) = calls
    assert call["album_release_mbid"] is None
    assert call["priority_source"] == "jiosaavn"
    assert call["album_year"] == "2013" and call["album_title"] == "Aashiqui 2"
    assert [title for _artist, title in call["tracks"]][:2] == ["Tum Hi Ho", "Sunn Raha Hai (Male)"]
    # Each track's singers, as the search for it goes by them.
    assert call["tracks"][1][0] == "Ankit Tiwari"
    assert [p["track_number"] for p in call["track_positions"]] == [1, 2, 3, 4]
    # The sidecar is how the worker finds the album again, even after a restart.
    info = json.loads((album_dir / ".albuminfo").read_text())
    assert (info["source"], info["source_album_id"], info["release_mbid"]) == ("jiosaavn", "1139549", None)


def test_a_source_that_does_not_list_albums_is_a_404_not_a_crash(queued):
    with pytest.raises(albums.AlbumTracklistUnavailable):
        albums.queue_album_download("A", "B", "", source_id="youtube", source_album_id="1")


def test_the_request_takes_a_source_album_and_refuses_a_nasty_one():
    ok = AlbumDownloadRequest(artist="A", album_title="B", source_id="jiosaavn", source_album_id="1139549")
    assert ok.release_mbid == ""
    for bad in ("../../etc", "a/b", "x" * 80):
        with pytest.raises(ValueError):
            AlbumDownloadRequest(artist="A", album_title="B", source_id="jiosaavn", source_album_id=bad)


# ---------------------------------------------------------------------------
# The import takes every track off that album
# ---------------------------------------------------------------------------

def _import_with_tracks(titles):
    with db.db_conn() as conn:
        conn.execute("INSERT INTO bulk_imports (id, status, total_tracks) VALUES ('imp', 'pending', ?)", (len(titles),))
        for line, title in enumerate(titles, 1):
            conn.execute("INSERT INTO bulk_import_tracks (import_id, line_num, artist, song, status) VALUES ('imp', ?, 'A', ?, 'pending')",
                         (line, title))
        conn.commit()
        return [r[0] for r in conn.execute("SELECT id FROM bulk_import_tracks WHERE import_id = 'imp' ORDER BY line_num")]


def test_the_import_pins_each_track_to_the_sources_own_copy(fresh_db, tmp_path, monkeypatch):
    monkeypatch.setattr(Source, "enabled", lambda self, user_id=None: True)
    (tmp_path / ".albuminfo").write_text(json.dumps({"source": "jiosaavn", "source_album_id": "1139549"}))
    ids = _import_with_tracks(["Tum Hi Ho", "Sunn Raha Hai (Male)"])

    picks = bulk_import._source_album_picks("imp", str(tmp_path), None)

    assert {track_id: pick["video_id"] for track_id, pick in picks.items()} == {
        ids[0]: "js_aRZbUYD7", ids[1]: "js_f8mUyKki"}


def test_an_album_from_musicbrainz_is_nobodys_own(tmp_path):
    (tmp_path / ".albuminfo").write_text(json.dumps({"release_mbid": "x", "year": "2013"}))
    assert bulk_import._source_album_of(str(tmp_path)) is None
    assert bulk_import._source_album_of(str(tmp_path / "missing")) is None
    assert bulk_import._source_album_of(None) is None


def test_a_source_the_user_switched_off_or_excluded_picks_nothing(fresh_db, tmp_path, monkeypatch):
    (tmp_path / ".albuminfo").write_text(json.dumps({"source": "jiosaavn", "source_album_id": "1139549"}))
    _import_with_tracks(["Tum Hi Ho"])

    monkeypatch.setattr(Source, "enabled", lambda self, user_id=None: False)
    assert bulk_import._source_album_picks("imp", str(tmp_path), None) == {}

    monkeypatch.setattr(Source, "enabled", lambda self, user_id=None: True)
    assert bulk_import._source_album_picks("imp", str(tmp_path), ["youtube"]) == {}
