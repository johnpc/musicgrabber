"""The album routes for a source's own albums, asked the way the browser asks.

test_jiosaavn_albums.py proves the functions underneath. This is the door in
front of them: what the album page gets back, and what a request with no album
in it, or an album the source has never heard of, gets told.
"""

import os
import sys
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.models import AlbumDownloadRequest
from ingest.albums import AlbumTracklistUnavailable
from routes import albums

ALBUM = {
    "title": "Aashiqui 2", "artist": "Jeet Gannguli, Mithoon", "year": "2013", "thumbnail": "https://c.example/a.jpg",
    "tracks": [{"position": 1, "title": "Tum Hi Ho"}, {"position": 2, "title": "Chahun Main Ya Naa"}],
}


def _request(role="admin"):
    return SimpleNamespace(state=SimpleNamespace(user_id=None, user={"role": role}, is_admin=role == "admin"))


@pytest.fixture
def source_album(monkeypatch):
    asked = []

    def fetch(source_id, album_id):
        asked.append((source_id, album_id))
        if source_id != "jiosaavn" or album_id != "1139549":
            raise AlbumTracklistUnavailable("no such album")
        return ALBUM
    monkeypatch.setattr(albums, "fetch_source_album", fetch)
    return asked


# ---------------------------------------------------------------------------
# GET .../tracks
# ---------------------------------------------------------------------------

def test_the_tracklist_is_the_albums_own(source_album):
    result = albums.albums_source_tracklist("jiosaavn", "1139549")

    assert result == {
        "title": "Aashiqui 2", "artist": "Jeet Gannguli, Mithoon", "year": "2013",
        "thumbnail": "https://c.example/a.jpg", "tracks": ALBUM["tracks"],
    }


def test_stray_spaces_around_the_ids_do_not_matter(source_album):
    albums.albums_source_tracklist(" jiosaavn ", " 1139549 ")

    assert source_album == [("jiosaavn", "1139549")]


def test_an_album_the_source_does_not_know_is_a_404(source_album):
    with pytest.raises(HTTPException) as caught:
        albums.albums_source_tracklist("jiosaavn", "nope")

    assert caught.value.status_code == 404 and "no such album" in caught.value.detail


def test_a_source_that_lists_no_albums_is_a_404(source_album):
    with pytest.raises(HTTPException) as caught:
        albums.albums_source_tracklist("youtube", "1139549")

    assert caught.value.status_code == 404


# ---------------------------------------------------------------------------
# GET .../missing
# ---------------------------------------------------------------------------

@pytest.fixture
def on_disk(monkeypatch, tmp_path):
    seen = []

    def status(artist, title, tracks, **kwargs):
        seen.append((artist, title, kwargs))
        return {
            "album_dir": tmp_path / "Aashiqui 2", "tracks": tracks, "existing_tracks": tracks[:1],
            "missing_tracks": tracks[1:], "m3u_files": [],
        }
    monkeypatch.setattr(albums, "album_track_status", status)
    return seen


def test_missing_says_what_is_on_disk_and_that_musicbrainz_is_not_involved(source_album, on_disk, tmp_path):
    result = albums.albums_source_missing_tracks(
        "jiosaavn", "1139549", artist="Jeet Gannguli, Mithoon", album_title="Aashiqui 2", request=_request())

    assert result["release_mbid"] is None
    assert (result["total_tracks"], result["existing_count"], result["missing_count"]) == (2, 1, 1)
    assert result["album_dir"] == str(tmp_path / "Aashiqui 2")
    assert result["has_existing_m3u"] is False and result["existing_m3u_files"] == []
    assert on_disk[0][2]["year"] == "2013"


@pytest.mark.parametrize("artist,title", [("", "Aashiqui 2"), ("Mithoon", ""), ("  ", "  ")])
def test_missing_wants_both_names(source_album, on_disk, artist, title):
    with pytest.raises(HTTPException) as caught:
        albums.albums_source_missing_tracks("jiosaavn", "1139549", artist=artist, album_title=title, request=_request())

    assert caught.value.status_code == 400
    assert source_album == [], "no point asking the source about a request that cannot be answered"


def test_missing_for_an_unknown_album_is_a_404(source_album, on_disk):
    with pytest.raises(HTTPException) as caught:
        albums.albums_source_missing_tracks("jiosaavn", "nope", artist="A", album_title="B", request=_request())

    assert caught.value.status_code == 404 and on_disk == []


# ---------------------------------------------------------------------------
# POST /api/albums/download
# ---------------------------------------------------------------------------

@pytest.fixture
def queued(monkeypatch):
    calls = {"album": [], "atmos": []}

    def queue_album(artist, title, release_mbid, **kwargs):
        calls["album"].append({"artist": artist, "title": title, "release_mbid": release_mbid, **kwargs})
        return {"import_id": "import-1", "track_count": 2}

    def queue_atmos(artist, title, release_mbid, **kwargs):
        calls["atmos"].append((artist, title, release_mbid))
        return {"atmos_import_id": "import-2"}
    monkeypatch.setattr(albums, "queue_album_download", queue_album)
    monkeypatch.setattr(albums, "queue_atmos_album", queue_atmos)
    return calls


def test_a_source_album_goes_in_with_no_musicbrainz_release(queued):
    body = AlbumDownloadRequest(artist=" Mithoon ", album_title="Aashiqui 2", source_id="jiosaavn", source_album_id="1139549")

    result = albums.albums_download(body, _request())

    assert result["import_id"] == "import-1"
    (call,) = queued["album"]
    assert (call["artist"], call["release_mbid"]) == ("Mithoon", "")
    assert (call["source_id"], call["source_album_id"]) == ("jiosaavn", "1139549")


def test_a_musicbrainz_album_carries_no_source(queued):
    body = AlbumDownloadRequest(artist="A", album_title="B", release_mbid="0f0f0f0f-0000-4000-8000-000000000000")

    albums.albums_download(body, _request())

    (call,) = queued["album"]
    assert call["source_id"] is None and call["source_album_id"] is None


def test_an_album_with_nothing_to_identify_it_is_a_400(queued):
    for body in (
        AlbumDownloadRequest(artist="A", album_title="B"),
        AlbumDownloadRequest(artist="A", album_title="B", source_id="jiosaavn"),
        AlbumDownloadRequest(artist="A", album_title="B", source_album_id="1139549"),
        AlbumDownloadRequest(artist=" ", album_title="B", release_mbid="0f0f0f0f-0000-4000-8000-000000000000"),
    ):
        with pytest.raises(HTTPException) as caught:
            albums.albums_download(body, _request())
        assert caught.value.status_code == 400
    assert queued["album"] == []


def test_a_source_that_cannot_list_the_album_is_a_404(monkeypatch, queued):
    def refuse(*args, **kwargs):
        raise AlbumTracklistUnavailable("JioSaavn has no tracklist for that album")
    monkeypatch.setattr(albums, "queue_album_download", refuse)
    body = AlbumDownloadRequest(artist="A", album_title="B", source_id="jiosaavn", source_album_id="1139549")

    with pytest.raises(HTTPException) as caught:
        albums.albums_download(body, _request())

    assert caught.value.status_code == 404


def test_musicbrainz_being_busy_is_a_503_to_retry_not_a_500(monkeypatch, queued):
    """The album's tracklist comes from MusicBrainz; when it is refusing, the page says so."""
    from metadata.musicbrainz import MusicBrainzUnavailable

    def busy(*args, **kwargs):
        raise MusicBrainzUnavailable("MusicBrainz is busy; gave up waiting for a turn")
    monkeypatch.setattr(albums, "queue_album_download", busy)
    body = AlbumDownloadRequest(artist="A", album_title="B", release_mbid="0f0f0f0f-0000-4000-8000-000000000000")

    with pytest.raises(HTTPException) as caught:
        albums.albums_download(body, _request())

    assert caught.value.status_code == 503
    assert "Try again" in caught.value.detail


def test_atmos_is_only_asked_for_an_album_musicbrainz_knows(queued):
    """The Atmos offer looks the album up on MusicBrainz, which a source album has no entry on."""
    source_body = AlbumDownloadRequest(
        artist="A", album_title="B", source_id="jiosaavn", source_album_id="1139549", atmos=True)
    albums.albums_download(source_body, _request())
    assert queued["atmos"] == []

    mb_body = AlbumDownloadRequest(artist="A", album_title="B", release_mbid="0f0f0f0f-0000-4000-8000-000000000000", atmos=True)
    result = albums.albums_download(mb_body, _request())
    assert queued["atmos"] and result["atmos_import_id"] == "import-2"


def test_a_failed_atmos_lookup_leaves_the_stereo_album_queued_with_a_warning(monkeypatch, queued):
    def boom(*args, **kwargs):
        raise RuntimeError("indexers on fire")
    monkeypatch.setattr(albums, "queue_atmos_album", boom)
    body = AlbumDownloadRequest(artist="A", album_title="B", release_mbid="0f0f0f0f-0000-4000-8000-000000000000", atmos=True)

    result = albums.albums_download(body, _request())

    assert result["import_id"] == "import-1"
    assert "Dolby Atmos" in result["atmos_warning"]
