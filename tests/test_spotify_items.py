"""Spotify playlists: the length and id of each track, where Spotify says them.

The names stay exactly as they were ("Artist - Title" strings); `items` rides
beside them for a client that wants to tell a radio edit from the album version.
There is no ISRC on any Spotify page MusicGrabber can read, so none is promised.
"""

import json
import os
import subprocess
import sys
from types import SimpleNamespace

import httpx
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from platforms import spotify
from platforms.base import PlaylistRead, read_scraped, with_details
from platforms.spotify_rows import duration_seconds, row_details, track_id

REAL_CLIENT = httpx.Client
ID_A, ID_B, ID_C = "63CSozvYUEudPp12679UVF", "3w3y8KPTfNeOKPiqUTakBh", "6fNhZRFEkBfgW39W3wKARJ"


def _embed(monkeypatch, track_list, name="Mix"):
    data = {"props": {"pageProps": {"state": {"data": {"entity": {"title": name, "trackList": track_list}}}}}}
    html = f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script></html>'
    monkeypatch.setattr(spotify.httpx, "Client", lambda **kw: REAL_CLIENT(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, text=html)), **kw))


def _track(title, subtitle, duration, uri, **extra):
    return {"title": title, "subtitle": subtitle, "duration": duration, "uri": uri, "entityType": "track", **extra}


URL = "https://open.spotify.com/playlist/0zdxT0JIDeCpqMh1nVQbp0"


# ---- the embed ---------------------------------------------------------------

def test_the_embed_hands_back_length_and_id_beside_unchanged_names(monkeypatch):
    _embed(monkeypatch, [
        _track("Don't Worry (with Ray Dalton) - Radio Edit", "Madcon, Ray Dalton", 214789, f"spotify:track:{ID_A}"),
        _track("Locked out of Heaven", "Bruno Mars", 233478, f"spotify:track:{ID_B}", isExplicit=True),
        _track("Pompeii", "Bastille", 214147, f"spotify:track:{ID_C}", isExplicit=False),
    ])

    result = spotify._fetch_spotify_playlist_embed(URL)

    assert result["tracks"] == [
        "Madcon, Ray Dalton - Don't Worry (with Ray Dalton) - Radio Edit",
        "Bruno Mars - Locked out of Heaven",
        "Bastille - Pompeii",
    ]
    assert result["items"] == [
        {"artist": "Madcon, Ray Dalton", "title": "Don't Worry (with Ray Dalton) - Radio Edit",
         "duration_seconds": 214.789, "spotify_id": ID_A, "explicit": None},
        {"artist": "Bruno Mars", "title": "Locked out of Heaven",
         "duration_seconds": 233.478, "spotify_id": ID_B, "explicit": True},
        {"artist": "Bastille", "title": "Pompeii",
         "duration_seconds": 214.147, "spotify_id": ID_C, "explicit": False},
    ]


@pytest.mark.parametrize("duration,uri", [(None, "spotify:track:short"), (0, "spotify:episode:" + ID_A), ("x", ""), (-5, None)])
def test_a_missing_or_odd_length_or_uri_is_none_not_a_guess(monkeypatch, duration, uri):
    entry = {"title": "T", "subtitle": "A", "entityType": "track"}
    if duration is not None:
        entry["duration"] = duration
    if uri is not None:
        entry["uri"] = uri
    item = spotify.embed_item(entry, "A", "T")
    assert item["duration_seconds"] is None and item["spotify_id"] is None


def test_a_music_video_row_keeps_its_item_lined_up_with_its_track(monkeypatch):
    _embed(monkeypatch, [
        _track("Pompeii", "Bastille", 214147, f"spotify:track:{ID_C}"),
        _track("Daft Punk - One More Time", "Music Video", 320000, f"spotify:track:{ID_A}", entityType="music_video"),
        _track("Skipped, no artist", "", 1000, f"spotify:track:{ID_B}"),
        _track("Locked out of Heaven", "Bruno Mars", 233478, f"spotify:track:{ID_B}"),
    ])

    result = spotify._fetch_spotify_playlist_embed(URL)

    assert len(result["items"]) == len(result["tracks"]) == 3
    assert [f'{i["artist"]} - {i["title"]}' for i in result["items"]] == result["tracks"]


def test_the_regex_fallback_promises_no_items(monkeypatch):
    html = '<script>"trackList":[{"title":"Pompeii","subtitle":"Bastille","entityType":"track"}]}</script>'
    monkeypatch.setattr(spotify.httpx, "Client", lambda **kw: REAL_CLIENT(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, text=html)), **kw))
    result = spotify._fetch_spotify_playlist_embed(URL)
    assert result["tracks"] == ["Bastille - Pompeii"]
    assert "items" not in result


# ---- the browser rows ----------------------------------------------------------

@pytest.mark.parametrize("parts,expected", [
    (["Pompeii", "Bastille", "Bad Blood", "Mar 1, 2013", "3:34"], 214),
    (["Long one", "Artist", "Album", "1:02:03"], 3723),
    (["T", "A", "Album", "0:59"], 59),
    (["T", "A", "Album", "2:75"], None),  # not a time
    (["T", "A", "12:34 Remix", "Album"], None),  # a time inside a name is not the length column
    (["T", "A"], None),
    ([], None),
])
def test_the_length_is_the_last_cell_that_is_only_a_time(parts, expected):
    assert duration_seconds(parts) == expected


@pytest.mark.parametrize("href,expected", [
    (f"/track/{ID_A}", ID_A),
    (f"https://open.spotify.com/track/{ID_A}?si=abc", ID_A),
    (f"/intl-de/track/{ID_A}#x", ID_A),
    ("/album/" + ID_A, None),
    ("/track/short", None),
    ("", None),
    (None, None),
])
def test_the_id_comes_from_the_rows_track_link(href, expected):
    assert track_id(href) == expected


def test_a_row_becomes_an_item():
    assert row_details("Bastille", "Pompeii", ["Pompeii", "Bastille", "3:34"], f"/track/{ID_C}") == {
        "artist": "Bastille", "title": "Pompeii", "duration_seconds": 214, "spotify_id": ID_C, "explicit": None}


# ---- the browser's answer ------------------------------------------------------

def _browser(monkeypatch, payload):
    monkeypatch.setattr(spotify.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(
        a, 0, stdout=json.dumps(payload), stderr=""))
    monkeypatch.setattr(spotify, "get_setting_int", lambda key, default=None: default)
    return spotify.fetch_spotify_playlist_via_browser("0zdxT0JIDeCpqMh1nVQbp0", "playlist", expected_total=2)


def test_the_browsers_items_are_passed_on_when_they_line_up(monkeypatch):
    items = [{"artist": "A", "title": "T1", "duration_seconds": 10, "spotify_id": None, "explicit": None},
             {"artist": "B", "title": "T2", "duration_seconds": 20, "spotify_id": None, "explicit": None}]
    result = _browser(monkeypatch, {"success": True, "tracks": ["A - T1", "B - T2"], "items": items,
                                    "playlist_name": "P", "expected_total": 2})
    assert result["tracks"] == ["A - T1", "B - T2"] and result["items"] == items


@pytest.mark.parametrize("items", [None, [], [{"artist": "A"}], "nope"])
def test_items_that_do_not_line_up_with_the_tracks_are_dropped(monkeypatch, items):
    payload = {"success": True, "tracks": ["A - T1", "B - T2"], "playlist_name": "P", "expected_total": 2}
    if items is not None:
        payload["items"] = items
    result = _browser(monkeypatch, payload)
    assert result["tracks"] == ["A - T1", "B - T2"] and "items" not in result


# ---- the importer and the route ----------------------------------------------

def test_read_scraped_keeps_details_only_when_aligned():
    good = read_scraped({"tracks": ["A - T"], "playlist_name": "P", "items": [{"artist": "A", "title": "T"}]})
    assert good.details == [{"artist": "A", "title": "T"}] and good.tracks == [("A", "T")]
    for items in (None, [], [{"artist": "A"}, {"artist": "B"}]):
        result = {"tracks": ["A - T"], "playlist_name": "P"}
        if items is not None:
            result["items"] = items
        assert getattr(read_scraped(result), "details", None) is None


def test_a_read_with_details_still_unpacks_as_the_five_fields_every_caller_expects():
    read = with_details(PlaylistRead([("A", "T")], "P", "warn", [None], partial=True), [{"artist": "A", "title": "T"}])
    tracks, name, warning, video_ids, partial = read  # exactly five, as before
    assert (tracks, name, warning, video_ids, partial) == ([("A", "T")], "P", "warn", [None], True)
    assert len(read) == 5 and read == PlaylistRead([("A", "T")], "P", "warn", [None], partial=True)
    assert read.details == [{"artist": "A", "title": "T"}]


def test_an_importer_without_details_is_untouched():
    read = PlaylistRead([("A", "T")], "P", None, [None])
    assert with_details(read, None) is read and with_details(read, []) is read
    assert getattr(read, "details", None) is None and len(read) == 5


def _route(monkeypatch, read):
    from routes import bulk
    monkeypatch.setattr(bulk, "fetch_playlist_tracks", lambda url, platform, user_id=None, quick=False: read)
    monkeypatch.setattr(bulk, "detect_playlist_platform", lambda url: ("spotify", None))
    request = SimpleNamespace(state=SimpleNamespace(user_id="u1"))
    return bulk.fetch_playlist(request, SimpleNamespace(url=URL, quick=False))


def test_the_route_adds_items_beside_the_unchanged_tracks(monkeypatch):
    details = [{"artist": "Bastille", "title": "Pompeii", "duration_seconds": 214.147, "spotify_id": ID_C, "explicit": None}]
    response = _route(monkeypatch, with_details(PlaylistRead([("Bastille", "Pompeii")], "Mix", None, [None]), details))
    assert response["tracks"] == ["Bastille - Pompeii"] and response["items"] == details
    assert response["count"] == 1 and response["platform"] == "spotify"


def test_the_route_without_details_answers_exactly_as_before(monkeypatch):
    response = _route(monkeypatch, PlaylistRead([("Bastille", "Pompeii")], "Mix", None, [None]))
    assert set(response) == {"tracks", "playlist_name", "count", "platform"}


def test_the_route_does_not_pass_on_details_that_do_not_line_up(monkeypatch):
    response = _route(monkeypatch, with_details(PlaylistRead([("A", "T1"), ("B", "T2")], "Mix", None, [None, None]),
                                     [{"artist": "A", "title": "T1"}]))
    assert "items" not in response


def test_html_in_a_name_is_decoded_in_the_details_too(monkeypatch):
    from ingest import watched_playlists
    raw = with_details(PlaylistRead([("A", "Guess I&#39;m Fallin")], "P &amp; Q", None, [None]),
                       [{"artist": "A", "title": "Guess I&#39;m Fallin", "duration_seconds": 1}])
    monkeypatch.setattr(watched_playlists.platforms, "require",
                        lambda platform: SimpleNamespace(admin_only=False, read_playlist=lambda url, user_id: raw))
    read = watched_playlists.fetch_playlist_tracks(URL, "spotify")
    assert read.tracks == [("A", "Guess I'm Fallin")] and read.name == "P & Q"
    assert read.details == [{"artist": "A", "title": "Guess I'm Fallin", "duration_seconds": 1}]


DISCOGRAPHY = f"https://open.spotify.com/artist/{ID_A}/discography/all"


@pytest.mark.parametrize("url", [
    DISCOGRAPHY,
    f"https://open.spotify.com/intl-en/artist/{ID_A}/discography/all/?si=abc#releases",
])
def test_spotify_discography_is_a_watchable_playlist(url):
    import platforms

    assert platforms.detect_playlist(url) == ("spotify", f"artist/{ID_A}/discography/all")
    assert platforms.require("spotify").watchable
    assert platforms.parse_album(url) is None
    assert spotify._match_playlist(f"https://open.spotify.com/artist/{ID_A}") is None
    assert spotify._match_playlist(DISCOGRAPHY + "/other") is None


@pytest.mark.parametrize("short_catalogue, failed_release", [(False, False), (True, False), (False, True)])
def test_spotify_discography_preview_and_watch_read(monkeypatch, short_catalogue, failed_release):
    from fastapi import HTTPException
    from ingest import watched_playlists
    from routes import bulk

    def read_catalogue(artist_id, spotify_type, *, sp_dc, user_id):
        assert (artist_id, spotify_type, sp_dc, user_id) == (ID_A, "discography", None, "u1")
        return {
            "playlist_name": "Artist - Spotify Discography",
            "releases": [{"id": ID_B, "track_count": 1}, {"id": ID_C, "track_count": 2}],
            "partial": short_catalogue,
        }

    def read_album(url, *, sp_dc, user_id):
        assert (sp_dc, user_id) == (None, "u1")
        first_item = {"artist": "Artist", "title": "First", "spotify_id": ID_A, "duration_seconds": 121}
        if url.endswith(ID_B):
            return {"tracks": ["Artist - First"], "items": [first_item], "playlist_name": "Single"}
        assert url.endswith(ID_C)
        if failed_release:
            raise HTTPException(status_code=502, detail="Unavailable")
        return {
            "tracks": ["Artist - First", "Artist - Second"],
            "items": [first_item, {"artist": "Artist", "title": "Second", "spotify_id": ID_B}],
            "playlist_name": "Album",
        }

    monkeypatch.setattr(spotify, "_sp_dc_for", lambda user_id: None)
    monkeypatch.setattr(spotify, "fetch_spotify_playlist_via_browser", read_catalogue)
    monkeypatch.setattr(spotify, "_fetch_spotify_playlist_embed", read_album)

    request = SimpleNamespace(state=SimpleNamespace(user_id="u1"))
    preview = bulk.fetch_playlist(request, SimpleNamespace(url=DISCOGRAPHY, quick=True))
    assert preview["playlist_name"] == "Artist - Spotify Discography"
    assert preview["tracks"] == ["Artist - First"] + ([] if failed_release else ["Artist - Second"])
    assert preview["items"][0]["duration_seconds"] == 121
    assert preview.get("partial", False) is (short_catalogue or failed_release)
    assert bool(preview.get("warning")) is (short_catalogue or failed_release)

    read = watched_playlists.fetch_playlist_tracks(DISCOGRAPHY, "spotify", user_id="u1")
    assert read.name == preview["playlist_name"]
    assert read.partial is preview.get("partial", False)
    assert watched_playlists.read_lengths(read) == ([121.0] if failed_release else [121.0, None])


# ---- the quick read ------------------------------------------------------------

def _hundred(monkeypatch, n=100):
    _embed(monkeypatch, [_track(f"T{i}", "A", 200000 + i, f"spotify:track:{ID_A}") for i in range(n)])
    monkeypatch.setattr(spotify, "_fetch_spotify_expected_total", lambda *a, **k: None)
    calls = []
    monkeypatch.setattr(spotify, "fetch_spotify_playlist_via_browser",
                        lambda *a, **k: calls.append(a) or {"tracks": [f"A - T{i}" for i in range(222)], "playlist_name": "Mix", "count": 222})
    return calls


def test_a_quick_read_of_a_full_embed_does_not_start_the_browser(monkeypatch):
    browser = _hundred(monkeypatch)
    result = spotify._fetch_spotify_playlist_embed(URL, quick=True)
    assert browser == []
    assert result["count"] == 100 and result["partial"] is True and "100" in result["warning"]
    assert len(result["items"]) == 100


def test_the_same_read_without_quick_still_goes_on_to_the_browser(monkeypatch):
    browser = _hundred(monkeypatch)
    result = spotify._fetch_spotify_playlist_embed(URL)
    assert len(browser) == 1 and result["count"] == 222


def test_a_top_100_the_page_says_is_100_long_skips_the_browser(monkeypatch):
    """People love a Top 100, and the embed holds exactly 100: no minute of scrolling."""
    browser = _hundred(monkeypatch)
    monkeypatch.setattr(spotify, "_fetch_spotify_expected_total", lambda *a, **k: 100)
    for quick in (False, True):
        result = spotify._fetch_spotify_playlist_embed(URL, quick=quick)
        assert result["count"] == 100 and "partial" not in result and len(result["items"]) == 100
    assert browser == []


def test_a_longer_playlist_goes_to_the_browser_knowing_how_long_it_is(monkeypatch):
    browser = []
    _hundred(monkeypatch)
    monkeypatch.setattr(spotify, "_fetch_spotify_expected_total", lambda *a, **k: 222)
    monkeypatch.setattr(spotify, "fetch_spotify_playlist_via_browser",
                        lambda *a, **k: browser.append(k["expected_total"]) or {"tracks": ["A - T"] * 222, "playlist_name": "Mix", "count": 222})
    assert spotify._fetch_spotify_playlist_embed(URL)["count"] == 222
    assert browser == [222]


@pytest.mark.parametrize("meta, total", [
    ('<meta name="music:song_count" content="150"/>', 150),
    ('<meta property="og:description" content="Various Artists · Compilation · 2021 · 25 songs"/>', 25),
    ("<html>a JS shell</html>", None),
])
def test_the_public_page_count_is_read_as_a_link_preview_crawler(monkeypatch, meta, total):
    agents = []
    def page(request):
        agents.append(request.headers["user-agent"])
        return httpx.Response(200, text=f"<html><head>{meta}</head></html>")
    monkeypatch.setattr(spotify.httpx, "Client", lambda **kw: REAL_CLIENT(transport=httpx.MockTransport(page), **kw))
    assert spotify._fetch_spotify_expected_total("0zdxT0JIDeCpqMh1nVQbp0", "playlist") == total
    assert agents == ["facebookexternalhit/1.1"], "a browser user agent gets a JS shell with no count in it"


def test_a_quick_read_of_a_short_playlist_is_complete_and_not_partial(monkeypatch):
    browser = _hundred(monkeypatch, n=40)
    result = spotify._fetch_spotify_playlist_embed(URL, quick=True)
    assert browser == [] and result["count"] == 40 and "partial" not in result


def test_the_quick_reader_of_the_importer_says_partial_in_the_playlist_read(monkeypatch):
    _hundred(monkeypatch)
    read = spotify._read_playlist_quick(URL, None)
    assert read.partial is True and len(read.tracks) == 100 and len(read.details) == 100


def test_fetch_playlist_tracks_uses_the_quick_reader_only_when_asked_and_present(monkeypatch):
    import platforms
    from platforms.base import Platform
    from ingest import watched_playlists
    seen = []
    full = lambda url, uid: seen.append("full") or PlaylistRead([("A", "T")], "P", None, [None])
    quick = lambda url, uid: seen.append("quick") or PlaylistRead([("A", "T")], "P", None, [None], partial=True)
    monkeypatch.setitem(platforms.PLATFORMS, "x", Platform("x", read_playlist=full, read_playlist_quick=quick))
    monkeypatch.setitem(platforms.PLATFORMS, "y", Platform("y", read_playlist=full))
    watched_playlists.fetch_playlist_tracks("u", "x")
    watched_playlists.fetch_playlist_tracks("u", "x", quick=True)
    watched_playlists.fetch_playlist_tracks("u", "y", quick=True)  # no quick reader: read in full
    assert seen == ["full", "quick", "full"]


def test_the_route_reports_a_partial_read_and_defaults_to_a_full_one(monkeypatch):
    from core.models import PlaylistFetchRequest
    from routes import bulk
    assert PlaylistFetchRequest(url="u").quick is False
    asked = []
    read = PlaylistRead([("A", "T")], "P", "short", [None], partial=True)
    monkeypatch.setattr(bulk, "fetch_playlist_tracks", lambda url, platform, user_id=None, quick=False: asked.append(quick) or read)
    monkeypatch.setattr(bulk, "detect_playlist_platform", lambda url: ("spotify", None))
    request = SimpleNamespace(state=SimpleNamespace(user_id="u1"))
    answer = bulk.fetch_playlist(request, SimpleNamespace(url=URL, quick=True))
    assert asked == [True] and answer["partial"] is True and answer["warning"] == "short"
    whole = PlaylistRead([("A", "T")], "P", None, [None])
    monkeypatch.setattr(bulk, "fetch_playlist_tracks", lambda url, platform, user_id=None, quick=False: whole)
    assert "partial" not in bulk.fetch_playlist(request, SimpleNamespace(url=URL, quick=False))
