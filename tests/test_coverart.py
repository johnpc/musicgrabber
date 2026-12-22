"""Offline checks for the Apple Music fallback on cards and embedded covers."""

from types import SimpleNamespace

import pytest

from metadata import coverart
from toolkit import apple_catalogue


@pytest.mark.parametrize("album", [True, False])
def test_apple_artwork_uses_the_right_search_and_checks_the_match(monkeypatch, album):
    monkeypatch.setattr(coverart, "_URL_CACHE", {})
    monkeypatch.setattr(coverart, "_itunes_artwork_url", lambda *a: None)

    def search(term, limit):
        assert term == "Knife Party Haunted House"
        return [{"title": "Other", "artist": "Other", "cover": "https://images.test/wrong.jpg"},
                {"title": "Haunted House", "artist": "Knife Party", "cover": "https://images.test/right.jpg"}]

    monkeypatch.setattr(apple_catalogue, "search_albums" if album else "search_songs", search)
    monkeypatch.setattr(apple_catalogue, "search_songs" if album else "search_albums", lambda *a, **k: pytest.fail())
    assert coverart.fetch_cover_art_url("Knife Party", "Haunted House", album=album) == "https://images.test/right.jpg"


def test_retag_uses_apple_album_art_after_itunes_misses(monkeypatch):
    monkeypatch.setattr(coverart, "_RELEASE_COVER_CACHE", {})
    monkeypatch.setattr(coverart, "_fetch_itunes_cover", lambda *a: None)
    monkeypatch.setattr(apple_catalogue, "search_albums", lambda *a, **k: [
        {"artist": "Sade", "title": "Promise", "cover": "https://images.test/cover.jpg"}])
    monkeypatch.setattr(coverart.httpx, "get", lambda *a, **k: SimpleNamespace(
        status_code=200, content=b"image", headers={"content-type": "image/jpeg"}))
    assert coverart.fetch_release_cover("", "Sade", "Promise") == (b"image", "image/jpeg", "Apple Music")
