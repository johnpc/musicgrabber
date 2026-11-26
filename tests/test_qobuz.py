"""Qobuz importer: links, the store's load-more paging, names, and albums.

The markup is cut from the real pages (November 2026), keeping what the parser
reads: a track row's artist and name titles, entities and all, the playlist
page's MusicPlaylist JSON-LD, and the album page's Product JSON-LD.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import httpx
import pytest
from fastapi import HTTPException

qobuz = pytest.importorskip("platforms.qobuz")
base = pytest.importorskip("platforms.base")


def _row(artist, title, index=0):
    return (
        f'<div class="track track--playlist" data-track="45030487{index}" data-index="{index}">'
        f'<div class="track__items"><div class="track__item track__item--name" title="{title}">'
        f'<span>{title}</span></div><span class="track__item track__item--artist" title="{artist}">'
        f'<a class="link" href="/gb-en/interpreter/x/1">{artist}</a></span></div></div>'
    )


def _rows(count, start=0):
    return "".join(_row(f"Artist {i}", f"Song {i}", i) for i in range(start, start + count))


FEATURED_PAGE = (
    '<script type="application/ld+json">{"@context":"https://schema.org","@type":"MusicPlaylist",'
    '"name":"Indie Newcomers","numTracks":80,"track":[]}</script>'
)
ALBUM_PAGE = (
    '<script type="application/ld+json">{"@context":"https://schema.org/","@type":"Product",'
    '"name":"Abbey Road","sku":"trrcz9pvaaz6b","brand":{"@type":"Brand","name":"The Beatles"}}</script>'
    '<h1 class="album-meta__title"><span class="album-title">Abbey Road (Super Deluxe Edition)</span></h1>'
)


class _Resp:
    def __init__(self, text="", status=200):
        self.text, self.status = text, status

    def raise_for_status(self):
        if self.status >= 400:
            raise httpx.HTTPStatusError("boom", request=None, response=None)


@pytest.fixture
def qobuz_site(monkeypatch):
    """A fake www.qobuz.com: load-more pages by offset, and store pages by path."""
    site = {"pages": {}, "store": {}, "asked": [], "browser": None, "browser_asked": []}

    def get(url, **params):
        if url.endswith("/v4/ajax/playlist/load-tracks"):
            site["asked"].append(params["offset"])
            answer = site["pages"].get(params["offset"], "")
            return answer if isinstance(answer, _Resp) else _Resp(answer)
        return _Resp(site["store"].get(url.split("qobuz.com", 1)[1], ""))

    def share_page_name(playlist_id):
        site["browser_asked"].append(playlist_id)
        if isinstance(site["browser"], Exception):
            raise site["browser"]
        return site["browser"]

    monkeypatch.setattr(qobuz, "_get", get)
    monkeypatch.setattr(qobuz, "_share_page_name", share_page_name)
    return site


# ---------------------------------------------------------------------------
# Links
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("url, playlist_id", [
    ("https://www.qobuz.com/gb-en/playlists/indie-rock-newcomers/2519871", "2519871"),
    ("https://www.qobuz.com/us-en/playlists/2519871", "2519871"),
    ("https://qobuz.com/fr-fr/playlists/indie-rock-newcomers/2519871/?utm=x", "2519871"),
    ("https://open.qobuz.com/playlist/3477630", "3477630"),
    ("http://play.qobuz.com/playlist/3477630", "3477630"),
])
def test_playlist_links_are_recognised(url, playlist_id):
    import platforms
    assert platforms.detect_playlist(url) == ("qobuz", playlist_id)


@pytest.mark.parametrize("url", [
    "https://www.qobuz.com/gb-en/playlists",
    "https://www.qobuz.com/gb-en/album/abbey-road-the-beatles/trrcz9pvaaz6b",
    "https://open.qobuz.com/album/trrcz9pvaaz6b",
    "https://open.qobuz.com/track/450304870",
    "https://open.qobuz.com.evil.example/playlist/3477630",
])
def test_other_links_are_not_qobuz_playlists(url):
    assert qobuz._match_playlist(url) is None


def test_a_store_link_keeps_its_store_and_a_share_link_gets_the_uk_one():
    assert qobuz._store_and_id("https://www.qobuz.com/us-en/playlists/x/1",
                               qobuz._STORE_PLAYLIST_RE, qobuz._SHARE_PLAYLIST_RE) == ("us-en", "1")
    assert qobuz._store_and_id("https://open.qobuz.com/playlist/1",
                               qobuz._STORE_PLAYLIST_RE, qobuz._SHARE_PLAYLIST_RE) == ("gb-en", "1")


# ---------------------------------------------------------------------------
# Tracks, 50 at a time
# ---------------------------------------------------------------------------

def test_every_page_is_read_and_the_first_asks_for_00_not_0(qobuz_site):
    """A bare 0 gets a 500 from Qobuz; "00" is the zero it understands."""
    qobuz_site["pages"] = {"00": _rows(50), "50": _rows(30, start=50)}
    tracks, warning = qobuz.fetch_playlist_tracks("2519871", "gb-en")
    assert qobuz_site["asked"] == ["00", "50"]
    assert len(tracks) == 80 and warning is None
    assert tracks[0] == ("Artist 0", "Song 0") and tracks[-1] == ("Artist 79", "Song 79")


def test_a_full_last_page_asks_once_more_and_stops_at_nothing(qobuz_site):
    qobuz_site["pages"] = {"00": _rows(50)}
    tracks, _ = qobuz.fetch_playlist_tracks("3477630", "gb-en")
    assert len(tracks) == 50
    assert qobuz_site["asked"] == ["00", "50"]


def test_names_arrive_unescaped(qobuz_site):
    qobuz_site["pages"] = {"00": _row("Guns N&#039; Roses", "Sweet Child O&#039; Mine")
                           + _row("Simon &amp; Garfunkel", "Mrs. Robinson")}
    tracks, _ = qobuz.fetch_playlist_tracks("1", "gb-en")
    assert tracks == [("Guns N' Roses", "Sweet Child O' Mine"), ("Simon & Garfunkel", "Mrs. Robinson")]


def test_a_playlist_that_is_not_there_is_a_404(qobuz_site):
    """Qobuz answers an unknown or private playlist with an empty 200."""
    with pytest.raises(HTTPException) as refused:
        qobuz.fetch_playlist_tracks("99999999999", "gb-en")
    assert refused.value.status_code == 404


def test_rows_that_cannot_be_read_are_not_mistaken_for_a_missing_playlist(qobuz_site):
    """A 404 counts towards pausing a watched playlist as gone; a changed page is not that."""
    qobuz_site["pages"] = {"00": '<div class="track track--playlist"><span>new shape</span></div>'}
    with pytest.raises(HTTPException) as refused:
        qobuz.fetch_playlist_tracks("1", "gb-en")
    assert refused.value.status_code == 422


def test_qobuz_failing_at_once_is_a_502(qobuz_site):
    qobuz_site["pages"] = {"00": _Resp(status=500)}
    with pytest.raises(HTTPException) as refused:
        qobuz.fetch_playlist_tracks("1", "gb-en")
    assert refused.value.status_code == 502


def test_qobuz_failing_part_way_keeps_what_came_and_says_so(qobuz_site):
    qobuz_site["pages"] = {"00": _rows(50), "50": _Resp(status=500)}
    tracks, warning = qobuz.fetch_playlist_tracks("1", "gb-en")
    assert len(tracks) == 50
    assert "after 50 tracks" in warning


def test_partial_tracks_stay_partial_even_without_a_playlist_name(qobuz_site):
    qobuz_site["pages"] = {"00": _rows(50), "50": _Resp(status=500)}

    result = qobuz._read_playlist("https://open.qobuz.com/playlist/3477630", None)

    assert result.partial is True
    assert len(result.tracks) == 50
    assert "after 50 tracks" in result.warning
    assert "Qobuz playlist 3477630" in result.warning


# ---------------------------------------------------------------------------
# Names
# ---------------------------------------------------------------------------

def test_a_featured_playlist_is_named_by_its_store_page_without_a_browser(qobuz_site):
    qobuz_site["pages"] = {"00": _rows(3)}
    qobuz_site["store"] = {"/gb-en/playlists/2519871": FEATURED_PAGE}
    tracks, name, warning, ids, partial = qobuz._read_playlist("https://open.qobuz.com/playlist/2519871", None)
    assert name == "Indie Newcomers" and warning is None
    assert qobuz_site["browser_asked"] == []
    assert len(tracks) == 3 and ids == [None, None, None]
    assert partial is False


def test_a_listeners_playlist_is_named_by_its_share_page(qobuz_site):
    qobuz_site["pages"] = {"00": _rows(3)}
    qobuz_site["browser"] = "Senna1a - Top 50 Reference"
    _, name, warning, _, partial = qobuz._read_playlist("https://open.qobuz.com/playlist/3477630", None)
    assert name == "Senna1a - Top 50 Reference" and warning is None
    assert qobuz_site["browser_asked"] == ["3477630"]
    assert partial is False


@pytest.mark.parametrize("browser", [None, RuntimeError("no Chromium")])
def test_without_a_name_the_tracks_still_come_in_under_the_id(qobuz_site, browser):
    qobuz_site["pages"] = {"00": _rows(3)}
    qobuz_site["browser"] = browser
    tracks, name, warning, _, partial = qobuz._read_playlist("https://open.qobuz.com/playlist/3477630", None)
    assert name == "Qobuz playlist 3477630"
    assert "Qobuz playlist 3477630" in warning
    assert len(tracks) == 3
    assert partial is False


def test_a_dead_link_fails_before_the_browser_is_started(qobuz_site):
    with pytest.raises(HTTPException):
        qobuz._read_playlist("https://open.qobuz.com/playlist/99999999999", None)
    assert qobuz_site["browser_asked"] == []


def test_the_share_page_heading_is_the_name(monkeypatch, tmp_path):
    """The real script is not run here; its output file is written as it would be."""
    def run(cmd, env, cwd, **kwargs):
        with open(env["BROWSERPAGE_OUT"], "w", encoding="utf-8") as fh:
            fh.write('<h1 class="heading__title heading__title--playlist">Rock &amp; Roll  Classics</h1>')
        assert env["BROWSERPAGE_URL"] == "https://open.qobuz.com/playlist/42"
        return type("Result", (), {"stdout": '{"success": true}', "stderr": ""})()
    monkeypatch.setattr(base.subprocess, "run", run)
    assert qobuz._share_page_name("42") == "Rock & Roll Classics"


# ---------------------------------------------------------------------------
# Albums
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("url", [
    "https://www.qobuz.com/gb-en/album/abbey-road-the-beatles/trrcz9pvaaz6b",
    "https://open.qobuz.com/album/trrcz9pvaaz6b",
    "https://play.qobuz.com/album/trrcz9pvaaz6b",
])
def test_albums_are_named_with_the_plain_title_musicbrainz_uses(qobuz_site, url):
    qobuz_site["store"] = {"/gb-en/album/-/trrcz9pvaaz6b": ALBUM_PAGE}
    import platforms
    assert platforms.parse_album(url) == {
        "service": "qobuz", "id": "trrcz9pvaaz6b", "artist": "The Beatles", "album": "Abbey Road",
    }


def test_an_album_that_cannot_be_named_is_still_recognised(qobuz_site):
    assert qobuz._parse_album("https://open.qobuz.com/album/nope123") == {
        "id": "nope123", "artist": None, "album": None,
    }


def test_a_playlist_link_is_not_an_album():
    assert qobuz._parse_album("https://open.qobuz.com/playlist/2519871") is None
