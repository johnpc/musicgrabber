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
                     "cover": "https://is1-ssl.mzstatic.com/g/300x300bb.jpg",
                     "album_id": None, "track_number": None, "disc_number": None, "genre": None, "explicit": None, "release_date": None}
    assert bare["isrc"] is None and bare["preview"] is None and bare["duration"] is None and bare["cover"] is None


SONG = {"id": "1737990264", "type": "songs", "attributes": {
    "name": "Starburster", "artistName": "Fontaines D.C.", "trackNumber": 2, "discNumber": 1,
    "genreNames": ["Music", "Alternative"], "releaseDate": "2024-04-17", "contentRating": "clean",
    "url": "https://music.apple.com/gb/album/starburster/1737990072?i=1737990264"}}
ALBUM = {"id": "1737990072", "type": "albums", "attributes": {
    "name": "Romance", "artistName": "Fontaines D.C.", "trackCount": 11, "isSingle": False, "isCompilation": False,
    "genreNames": ["Alternative", "Music"], "releaseDate": "2024-08-23", "contentRating": "explicit"}}


def test_song_search_and_isrc_lookup_know_the_album_and_the_place_on_it(apple):
    apple["body"] = {"results": {"songs": {"data": [SONG]}}}
    [found] = catalogue.search_songs("starburster", 5)
    assert (found["album_id"], found["track_number"], found["disc_number"]) == ("1737990072", 2, 1)
    assert (found["genre"], found["release_date"], found["explicit"]) == ("Alternative", "2024-04-17", False)
    apple["body"] = {"data": [SONG]}
    assert catalogue.songs_by_isrc("gbbks2400090") == [found]


def test_albums_carry_their_own_date_and_artist(apple):
    apple["body"] = {"results": {"albums": {"data": [ALBUM]}}}
    [found] = catalogue.search_albums("romance", 5)
    assert found == {"id": "1737990072", "title": "Romance", "artist": "Fontaines D.C.", "release_date": "2024-08-23",
                     "track_count": 11, "is_single": False, "is_compilation": False, "genre": "Alternative",
                     "explicit": True, "cover": None}
    apple["body"] = {"data": [ALBUM]}
    assert catalogue.album_by_id("1737990072") == found
    apple["status"] = 404
    assert catalogue.album_by_id("1") is None


def test_nothing_to_look_for_asks_apple_nothing(apple):
    assert catalogue.search_songs(" ", 5) == catalogue.search_albums("", 5) == catalogue.songs_by_isrc("") == []
    assert apple["asked"] == []


def test_a_long_album_is_read_to_the_end_without_its_videos(monkeypatch):
    pages = {0: {"data": [SONG, {"id": "8", "type": "music-videos"}], "next": "/more"}, 2: {"data": [SONG]}}
    monkeypatch.setattr(catalogue, "get", lambda path, params: pages[params["offset"]])
    assert len(catalogue.album_tracks("1737990072")) == 2


def test_the_same_page_over_and_over_is_read_once(monkeypatch):
    page = {"data": [{"id": "1", "type": "songs", "attributes": {"name": "Again"}}], "next": "/more"}
    calls = []
    monkeypatch.setattr(catalogue, "get", lambda path, params: calls.append(1) or page)
    assert len(catalogue.album_tracks("9")) == 1
    assert len(calls) == 2
