"""Deezer playlists in Bulk Import: links, paging past the 400 cap, and partial reads.

Deezer's /playlist/<id> embeds only the first 400 tracks, so every track comes
from /playlist/<id>/tracks, 500 at a time from the top, in Deezer's own order.
The fake answers the same shapes the real API did on 2026-12-08.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import httpx
import pytest
from fastapi import HTTPException

deezer = pytest.importorskip("platforms.deezer")
from toolkit import deezer as deezer_api  # noqa: E402


def _item(i, explicit=False, artist=None):
    return {
        "id": i, "title": f"Song {i}", "duration": 200 + i % 60, "explicit_lyrics": explicit,
        "readable": i % 7 != 0,  # unplayable on Deezer is no reason to skip a name
        "artist": {"name": f"Artist {i}" if artist is None else artist},
    }


@pytest.fixture
def deezer_site(monkeypatch):
    """A fake api.deezer.com: one playlist of `count` tracks, pages that can fail."""
    site = {"count": 706, "title": "Top 500", "fail_at": None, "asked": [], "missing": False}

    def get(path, params=None):
        site["asked"].append((path, dict(params or {})))
        if site["missing"]:
            raise deezer_api.DeezerError("Deezer API error: no data", 800)
        if path.endswith("/tracks"):
            index, limit = params["index"], params["limit"]
            if site["fail_at"] is not None and index >= site["fail_at"]:
                raise httpx.ConnectTimeout("too slow")
            data = [_item(i) for i in range(index, min(index + limit, site["count"]))]
            body = {"data": data, "total": site["count"]}
            if index + limit < site["count"]:
                body["next"] = f"https://api.deezer.com{path}?limit={limit}&index={index + limit}"
            return body
        # Like the real thing: the playlist itself embeds no more than 400.
        return {"title": site["title"], "nb_tracks": site["count"],
                "tracks": {"data": [_item(i) for i in range(min(400, site["count"]))]}}

    monkeypatch.setattr(deezer.deezer_api, "get", get)
    return site


# ---------------------------------------------------------------------------
# Links
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("url", [
    "https://www.deezer.com/playlist/908622995",
    "https://www.deezer.com/en/playlist/908622995",
    "https://deezer.com/pt-br/playlist/908622995/",
    "https://www.deezer.com/en/playlist/908622995?utm_source=deezer&utm_content=playlist",
])
def test_playlist_links_are_ours(url):
    assert deezer._match_playlist(url) == "908622995"


@pytest.mark.parametrize("url", [
    "https://link.deezer.com/s/30ABCdef_12",
    "https://deezer.page.link/AbCdEf123",
])
def test_share_links_are_filed_as_themselves(url):
    assert deezer._match_playlist(url) == url


@pytest.mark.parametrize("url", [
    "https://www.deezer.com/en/album/302127",
    "https://www.deezer.com/en/track/3135556",
    "https://www.deezer.com/en/artist/27",
    "https://open.spotify.com/playlist/908622995",
])
def test_other_links_are_not(url):
    assert deezer._match_playlist(url) is None


def test_a_share_link_is_followed_to_its_playlist(monkeypatch):
    class Resp:
        url = httpx.URL("https://www.deezer.com/en/playlist/12535041163?host=0&utm_campaign=x")

    monkeypatch.setattr(deezer.httpx, "get", lambda *a, **kw: Resp())
    assert deezer._playlist_id("https://link.deezer.com/s/30ABCdef") == "12535041163"


def test_a_share_link_to_an_album_is_turned_away(monkeypatch):
    class Resp:
        url = httpx.URL("https://www.deezer.com/en/album/302127")

    monkeypatch.setattr(deezer.httpx, "get", lambda *a, **kw: Resp())
    with pytest.raises(HTTPException) as exc:
        deezer._playlist_id("https://link.deezer.com/s/30ABCdef")
    assert exc.value.status_code == 400 and "not a playlist" in exc.value.detail


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

def test_a_long_playlist_is_read_whole_and_in_order(deezer_site):
    read = deezer._read_playlist("https://www.deezer.com/en/playlist/12535041163", None)
    assert read.name == "Top 500"
    assert len(read.tracks) == 706
    assert read.tracks == [(f"Artist {i}", f"Song {i}") for i in range(706)]
    assert not read.partial and read.warning is None
    pages = [params["index"] for path, params in deezer_site["asked"] if path.endswith("/tracks")]
    assert pages == [0, 500]


def test_details_carry_lengths_and_ratings_aligned_with_tracks(deezer_site, monkeypatch):
    read = deezer._read_playlist("https://www.deezer.com/playlist/1", None)
    assert read.details[401] == {"artist": "Artist 401", "title": "Song 401",
                                 "duration_seconds": 241.0, "explicit": False}
    assert len(read.details) == len(read.tracks)


def test_a_track_without_a_name_is_skipped_not_misaligned(monkeypatch):
    monkeypatch.setattr(deezer.deezer_api, "get", lambda path, params=None: (
        {"data": [_item(1), _item(2, artist=""), _item(3, explicit=True)]} if path.endswith("/tracks")
        else {"title": "Mixed"}
    ))
    read = deezer._read_playlist("https://www.deezer.com/playlist/1", None)
    assert read.tracks == [("Artist 1", "Song 1"), ("Artist 3", "Song 3")]
    assert [d["title"] for d in read.details] == ["Song 1", "Song 3"]
    assert read.details[1]["explicit"] is True


def test_a_page_that_fails_gives_a_partial_import(deezer_site):
    deezer_site["fail_at"] = 500
    read = deezer._read_playlist("https://www.deezer.com/playlist/1", None)
    assert len(read.tracks) == 500
    assert read.partial
    assert "after 500 tracks" in read.warning


def test_a_first_page_that_fails_is_an_error_not_an_empty_import(deezer_site):
    deezer_site["fail_at"] = 0
    with pytest.raises(HTTPException) as exc:
        deezer._read_playlist("https://www.deezer.com/playlist/1", None)
    assert exc.value.status_code == 502


def test_a_private_or_deleted_playlist_is_a_404(deezer_site):
    deezer_site["missing"] = True
    with pytest.raises(HTTPException) as exc:
        deezer._read_playlist("https://www.deezer.com/playlist/1", None)
    assert exc.value.status_code == 404 and "private" in exc.value.detail


def test_an_empty_playlist_says_so(deezer_site):
    deezer_site["count"] = 0
    with pytest.raises(HTTPException) as exc:
        deezer._read_playlist("https://www.deezer.com/playlist/1", None)
    assert exc.value.status_code == 404 and "empty" in exc.value.detail


def test_deezer_error_codes_are_kept(monkeypatch):
    class Resp:
        status_code = 200

        def json(self):
            return {"error": {"type": "DataException", "message": "no data", "code": 800}}

    monkeypatch.setattr(deezer_api.httpx, "get", lambda *a, **kw: Resp())
    with pytest.raises(deezer_api.DeezerError) as exc:
        deezer_api.get("/playlist/1")
    assert exc.value.code == 800


# ---------------------------------------------------------------------------
# One-off only, for now
# ---------------------------------------------------------------------------

def test_deezer_is_registered_but_not_watchable():
    import platforms

    assert platforms.detect_playlist("https://www.deezer.com/en/playlist/42") == ("deezer", "42")
    assert platforms.get("deezer").watchable is False


def test_watching_a_deezer_playlist_is_refused_with_a_reason(api, base_url):
    r = api.post(f"{base_url}/api/watched-playlists",
                 json={"url": "https://www.deezer.com/en/playlist/12535041163"}, timeout=10)
    assert r.status_code == 400
    assert "Bulk Import" in r.json()["detail"]


@pytest.mark.slow
def test_a_real_public_playlist_over_400_tracks_comes_in_whole():
    """Deezer's own 'Top 500', 706 tracks when measured, well past the 400 cap."""
    read = deezer._read_playlist("https://www.deezer.com/en/playlist/12535041163", None)
    assert len(read.tracks) > 400
    assert not read.partial
    assert len(read.details) == len(read.tracks)
