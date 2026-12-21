"""Apple Music's catalogue as a lookup: the token's habits, and what comes back."""

import httpx
import pytest

from toolkit import apple_catalogue as catalogue


@pytest.fixture
def apple(monkeypatch):
    """Apple accepting only the tokens in `good`; every catalogue request is noted."""
    state = {"good": {"fresh"}, "bundle": ["fresh"], "scrapes": 0, "asked": [], "body": {"data": []}, "status": 200}

    def scrape():
        state["scrapes"] += 1
        return list(state["bundle"])

    def get(url, params=None, headers=None, timeout=None):
        token = headers["Authorization"].removeprefix("Bearer ")
        state["asked"].append((url, token))
        if token not in state["good"]:
            return httpx.Response(401)
        return httpx.Response(state["status"], json=state["body"])

    monkeypatch.setattr(catalogue, "_token", "")
    monkeypatch.setattr(catalogue, "_scrape_after", 0.0)
    monkeypatch.setattr(catalogue, "_scrape_tokens", scrape)
    monkeypatch.setattr(catalogue.httpx, "get", get)
    return state


def test_the_token_is_scraped_once_and_kept(apple):
    catalogue.get("/songs")
    catalogue.get("/songs")
    assert apple["scrapes"] == 1
    assert [token for _, token in apple["asked"]] == ["fresh", "fresh"]


def test_a_rotated_token_is_replaced_and_the_request_repeated(apple, monkeypatch):
    monkeypatch.setattr(catalogue, "_token", "stale")
    apple["bundle"] = ["dud", "fresh"]
    assert catalogue.get("/songs") == {"data": []}
    assert [token for _, token in apple["asked"]] == ["stale", "dud", "fresh"]
    assert catalogue._token == "fresh"


def test_when_every_token_is_refused_apple_is_left_alone_for_a_while(apple):
    apple["good"] = set()
    with pytest.raises(catalogue.AppleCatalogueError):
        catalogue.get("/songs")
    with pytest.raises(catalogue.AppleCatalogueError):
        catalogue.get("/songs")
    assert apple["scrapes"] == 1


def test_missing_is_empty_but_trouble_raises(apple):
    apple["status"] = 404
    assert catalogue.get("/artists/1/view/similar-artists") == {}
    apple["status"] = 500
    with pytest.raises(catalogue.AppleCatalogueError):
        catalogue.get("/songs")


def test_an_artist_must_match_by_whole_name(apple):
    apple["body"] = {"results": {"artists": {"data": [
        {"id": "9", "attributes": {"name": "Nirvana Tribute Band"}},
        {"id": "112018", "attributes": {"name": "Nirvana"}}]}}}
    assert catalogue.find_artist("Nirvana") == {"id": "112018", "name": "Nirvana"}
    assert catalogue.find_artist("Pendulum") is None
    assert catalogue.find_artist(" ") is None


def test_the_exact_name_beats_a_looser_match_listed_first(apple):
    apple["body"] = {"results": {"artists": {"data": [
        {"id": "99", "attributes": {"name": "Chemical Brothers"}},
        {"id": "7", "attributes": {"name": "The Chemical Brothers"}}]}}}
    assert catalogue.find_artist("The Chemical Brothers")["id"] == "7"


def test_songs_carry_isrc_length_and_preview(apple):
    apple["body"] = {"data": [
        {"id": "5", "attributes": {"name": "Glue", "artistName": "Bicep", "albumName": "Bicep", "isrc": "GBCFB1700295",
                                   "durationInMillis": 269840, "artwork": {"url": "https://is1-ssl.mzstatic.com/g/{w}x{h}bb.jpg"}, "previews": [{"url": "https://audio-ssl.itunes.apple.com/g.m4a"}]}},
        {"id": "6", "attributes": {"name": "Bare", "artistName": "Bicep"}}]}
    first, bare = catalogue.top_songs("1", 5)
    assert first == {"id": "5", "title": "Glue", "artist": "Bicep", "album": "Bicep", "duration": 270,
                     "isrc": "GBCFB1700295", "preview": "https://audio-ssl.itunes.apple.com/g.m4a",
                     "cover": "https://is1-ssl.mzstatic.com/g/300x300bb.jpg"}
    assert bare["isrc"] is None and bare["preview"] is None and bare["duration"] is None and bare["cover"] is None
