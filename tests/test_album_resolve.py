"""One door for "which album is this?": POST /api/albums/resolve.

It replaced resolve-url (MusicBrainz links), resolve-release-group (a picked
search result) and resolve-album-url (everyone else's album links), which were
three spellings of the same question with two different answer shapes. Now every
answer has the album-link shape, and MusicBrainz is just the one service that is
always sure of itself.
"""

import os
import sys

import pytest
from fastapi import HTTPException

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.models import AlbumResolveRequest
from routes import albums

GROUP = "11111111-2222-3333-4444-555555555555"
RELEASE = "66666666-7777-8888-9999-000000000000"
SUMMARY = {"artist": "Underworld", "album_title": "Second Toughest in the Infants",
           "release_mbid": RELEASE, "year": "1996", "track_count": 8}


@pytest.fixture
def musicbrainz(monkeypatch):
    asked = []

    def summary(kind, mbid):
        asked.append((kind, mbid))
        return dict(SUMMARY)

    monkeypatch.setattr(albums, "fetch_release_summary", summary)
    monkeypatch.setattr(albums, "resolve_album_url", lambda url: {"recognised": False, "url": url})
    return asked


def test_a_picked_release_group_comes_back_confident(musicbrainz):
    result = albums.albums_resolve(AlbumResolveRequest(release_group_mbid=GROUP))
    assert musicbrainz == [("release-group", GROUP)]
    assert result["confident"] is True and result["service"] == "musicbrainz"
    assert result["match"] == {
        "artist": "Underworld", "title": "Second Toughest in the Infants",
        "release_mbid": RELEASE, "release_group_mbid": GROUP, "year": "1996", "track_count": 8,
    }


def test_a_musicbrainz_release_link_needs_no_guessing(musicbrainz):
    result = albums.albums_resolve(AlbumResolveRequest(url=f"https://musicbrainz.org/release/{RELEASE}"))
    assert musicbrainz == [("release", RELEASE)]
    assert result["match"]["release_mbid"] == RELEASE
    assert result["match"]["release_group_mbid"] == ""


def test_anyone_elses_link_goes_to_the_fuzzy_matcher(musicbrainz):
    url = "https://open.spotify.com/album/abc"
    assert albums.albums_resolve(AlbumResolveRequest(url=url)) == {"recognised": False, "url": url}
    assert musicbrainz == []


def test_nothing_to_resolve_is_a_400(musicbrainz):
    with pytest.raises(HTTPException) as caught:
        albums.albums_resolve(AlbumResolveRequest(url="  "))
    assert caught.value.status_code == 400


def test_musicbrainz_with_nothing_there_is_a_404(monkeypatch):
    monkeypatch.setattr(albums, "fetch_release_summary", lambda kind, mbid: None)
    with pytest.raises(HTTPException) as caught:
        albums.albums_resolve(AlbumResolveRequest(release_group_mbid=GROUP))
    assert caught.value.status_code == 404


def test_musicbrainz_down_is_a_503_whichever_way_in(monkeypatch):
    from metadata.musicbrainz import MusicBrainzUnavailable

    def down(*args):
        raise MusicBrainzUnavailable("having a lie down")

    monkeypatch.setattr(albums, "fetch_release_summary", down)
    monkeypatch.setattr(albums, "resolve_album_url", down)
    for body in (AlbumResolveRequest(release_group_mbid=GROUP),
                 AlbumResolveRequest(url="https://open.spotify.com/album/abc")):
        with pytest.raises(HTTPException) as caught:
            albums.albums_resolve(body)
        assert caught.value.status_code == 503


def test_a_release_group_id_must_look_like_one():
    with pytest.raises(ValueError):
        AlbumResolveRequest(release_group_mbid="not-a-uuid")
