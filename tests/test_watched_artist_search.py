"""Artist search when MusicBrainz is having a lie down.

`search_artist_mbid` raises `MusicBrainzUnavailable` precisely so the API can
say "try again" rather than "no such artist". The Watched Artists route once let
it escape as a bare 500, which the slow suite caught for real on 2026-09-12.
Watched Artists and the album browser now share `/api/albums/search-artist`,
so this guards both.
"""

import os
import sys

import pytest
from fastapi import HTTPException

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from routes import albums


def test_musicbrainz_down_is_a_503_not_a_500(monkeypatch):
    from metadata.musicbrainz import MusicBrainzUnavailable

    def _down(_name):
        raise MusicBrainzUnavailable("three 503s in a row")

    monkeypatch.setattr(albums, "search_artist_mbid", _down)

    with pytest.raises(HTTPException) as caught:
        albums.albums_search_artist("Radiohead")
    assert caught.value.status_code == 503
    assert "MusicBrainz unreachable" in caught.value.detail


def test_musicbrainz_up_still_returns_results(monkeypatch):
    found = [{"mbid": "a74b1b7f", "name": "Radiohead", "disambiguation": "", "score": 100}]
    monkeypatch.setattr(albums, "search_artist_mbid", lambda _name: found)

    assert albums.albums_search_artist("Radiohead") == {"artists": found}
