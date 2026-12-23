"""Watched RSS and Atom feeds (GitLab #129).

A song-of-the-day feed is a playlist that only ever grows. These pin down that
the three feeds it was built against read as songs (every title below is a
real one, from 2026-12-14), that releases and shows are skipped rather than
guessed at, that the importer never fetches anything off the public internet,
and that a feed can only ever be watched in append mode.

No network: the fetches go to an httpx MockTransport. The live check is slow.
"""

import os
import queue
import socket
import sys
import threading
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import platforms  # noqa: E402
from core import db  # noqa: E402
from platforms import rss  # noqa: E402
from platforms.base import PlaylistRead  # noqa: E402


# ---------------------------------------------------------------------------
# Reading a song out of a title
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("title,expected", [
    # The Current (MPR): plain dash.
    ("Anna Domino - Everyday, I Don't", ("Anna Domino", "Everyday, I Don't")),
    ("Land of Talk - Broken Tongue", ("Land of Talk", "Broken Tongue")),
    # KUTX: colon and curly quotes, sometimes a session in brackets.
    ("Jade Fusco: “Smooth Talker”", ("Jade Fusco", "Smooth Talker")),
    ("Taylor Williams: “This Ain’t Love”", ("Taylor Williams", "This Ain’t Love")),
    ("Paige Plaisance: “Swampwater” [Live In Studio 1A]", ("Paige Plaisance", "Swampwater")),
    ("Flight By Nothing: “Stay the Night” [KUTX Live At ACL Fest 2026]", ("Flight By Nothing", "Stay the Night")),
    # Obscure Sound: en dash and curly double quotes.
    ("A Spot on the Hill – “ECM dreams”", ("A Spot on the Hill", "ECM dreams")),
    ("y.m.a. – “tomorrow”", ("y.m.a.", "tomorrow")),
    # Straight quotes, a featured artist kept with the song.
    ('Someone - "Song" (feat. Other)', ("Someone", "Song (feat. Other)")),
    # A dashed title with a quoted nickname is not an artist called "Artist - Song".
    ('Artist - Song "Nickname"', ("Artist", 'Song "Nickname"')),
    # A plain dash title with a session tag.
    ("Band - Tune [Live on KEXP]", ("Band", "Tune")),
    # Some feeds use the long dash; written as an escape so this file has none.
    ("Band \u2014 Tune", ("Band", "Tune")),
    ("Band \u2014 “Tune”", ("Band", "Tune")),
])
def test_a_song_is_read_out_of_its_title(title, expected):
    assert rss.song_from_title(title) == expected


@pytest.mark.parametrize("title", [
    "MAIl – ‘Stream’ EP",                  # Obscure Sound's EPs: single quotes
    "Monique Maion – ‘MAION’",             # and its albums
    "Various Artists: Home To Austin",     # KUTX's compilation post
    "Various Artists - Winter Sampler",
    "Someone – “Thing” EP",
    "The best songs of 2026",              # NPR Music: a show, not a song
    "Alt.Latino: Our favorite albums of 2026",
    "",
])
def test_anything_but_one_song_is_skipped(title):
    assert rss.song_from_title(title) is None


def test_songs_come_out_in_order_once_each_with_the_skipped_counted():
    songs, skipped = rss.songs_from_titles([
        "Jade Fusco: “Smooth Talker”",
        "MAIl – ‘Stream’ EP",
        "Jade Fusco: “Smooth Talker” [Live In Studio 1A]",  # the studio one again
        "Ken Newman – “Taken”",
    ])
    assert songs == [("Jade Fusco", "Smooth Talker"), ("Ken Newman", "Taken")]
    assert skipped == ["MAIl – ‘Stream’ EP"]


# ---------------------------------------------------------------------------
# Reading the XML
# ---------------------------------------------------------------------------

RSS2 = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">
  <channel>
    <title>Song of the Day</title>
    <item><title>Anna Domino - Everyday, I Don't</title>
      <enclosure url="https://example.com/128.mp3" type="audio/mpeg"/></item>
    <item><title>Land of Talk - Broken Tongue</title></item>
    <item><title>Jade Fusco: &#8220;Smooth Talker&#8221;</title></item>
  </channel>
</rss>""".encode()

ATOM = b"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title type="text">A Blog</title>
  <entry><title type="html">Ken Newman &amp;#8211; &amp;#8220;Taken&amp;#8221;</title></entry>
  <entry><title>MAIl &#8211; &#8216;Stream&#8217; EP</title></entry>
</feed>"""

RDF = b"""<?xml version="1.0"?>
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns="http://purl.org/rss/1.0/">
  <channel rdf:about="x"><title>Old School</title></channel>
  <item rdf:about="a"><title>Band - Tune</title></item>
</rdf:RDF>"""


def test_rss_two_is_read():
    assert rss.parse_feed(RSS2) == ("Song of the Day", [
        "Anna Domino - Everyday, I Don't", "Land of Talk - Broken Tongue", "Jade Fusco: “Smooth Talker”",
    ])


def test_atom_is_read_with_its_escaped_html_titles_undone():
    assert rss.parse_feed(ATOM) == ("A Blog", ["Ken Newman – “Taken”", "MAIl – ‘Stream’ EP"])


def test_rss_one_keeps_its_items_beside_the_channel():
    assert rss.parse_feed(RDF) == ("Old School", ["Band - Tune"])


def test_a_byte_order_mark_and_leading_blank_lines_are_forgiven():
    assert rss.parse_feed(b"\xef\xbb\xbf\n\n" + RSS2)[0] == "Song of the Day"


@pytest.mark.parametrize("body", [
    b"<!DOCTYPE html><html><head><title>Not a feed</title></head></html>",
    b"<html><body><p>unclosed",
    b'{"json": "is not a feed"}',
    b"<?xml version='1.0'?><svg xmlns='http://www.w3.org/2000/svg'/>",
])
def test_anything_else_is_not_a_feed(body):
    assert rss.parse_feed(body) is None


def test_a_billion_laughs_is_refused_not_expanded():
    bomb = b"""<?xml version="1.0"?>
<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">
<!ENTITY lol3 "&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;">
<!ENTITY lol4 "&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;">
<!ENTITY lol5 "&lol4;&lol4;&lol4;&lol4;&lol4;&lol4;&lol4;&lol4;&lol4;&lol4;">
<!ENTITY lol6 "&lol5;&lol5;&lol5;&lol5;&lol5;&lol5;&lol5;&lol5;&lol5;&lol5;">
<!ENTITY lol7 "&lol6;&lol6;&lol6;&lol6;&lol6;&lol6;&lol6;&lol6;&lol6;&lol6;">
<!ENTITY lol8 "&lol7;&lol7;&lol7;&lol7;&lol7;&lol7;&lol7;&lol7;&lol7;&lol7;">
<!ENTITY lol9 "&lol8;&lol8;&lol8;&lol8;&lol8;&lol8;&lol8;&lol8;&lol8;&lol8;">]>
<rss><channel><title>&lol9;</title></channel></rss>"""
    assert rss.parse_feed(bomb) is None


# ---------------------------------------------------------------------------
# Fetching, from the public internet only
# ---------------------------------------------------------------------------

ADDRESSES = {
    "feeds.example.com": "93.184.216.34",
    "moved.example.com": "93.184.216.35",
    "router.lan": "192.168.1.1",
    "localhost": "127.0.0.1",
    "metadata.cloud": "169.254.169.254",
    "v6.lan": "fd00::1",
}


@pytest.fixture
def web(monkeypatch):
    """A pretend internet: hostnames from ADDRESSES, pages from `site`."""
    site = {}

    def getaddrinfo(host, port, *args, **kwargs):
        # Like the real one, an address is its own answer.
        address = host if host.replace(".", "").isdigit() or ":" in host else ADDRESSES.get(host)
        if address is None:
            raise socket.gaierror("no such host")
        family = socket.AF_INET6 if ":" in address else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 6, "", (address, 0))]

    def handler(request):
        site.setdefault("asked", []).append(str(request.url))
        page = site.get(str(request.url))
        if page is None:
            return httpx.Response(404)
        if isinstance(page, httpx.Response):
            return page
        return httpx.Response(200, content=page)

    real_client = httpx.Client

    def client(**kwargs):
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(rss.socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(rss.httpx, "Client", client)
    return site


def test_a_public_feed_is_fetched(web):
    web["https://feeds.example.com/sotd"] = RSS2
    assert rss.fetch_feed("https://feeds.example.com/sotd") == RSS2


@pytest.mark.parametrize("url", [
    "http://router.lan/feed",
    "http://localhost:8080/feed",
    "http://169.254.169.254/latest/meta-data/",
    "http://127.0.0.1/feed",
    "http://[::1]/feed",
    "http://v6.lan/feed",
])
def test_nothing_off_the_public_internet_is_fetched(web, url):
    with pytest.raises(HTTPException) as refused:
        rss.fetch_feed(url)
    assert refused.value.status_code == 400
    assert "public" in refused.value.detail
    assert not web.get("asked")


def test_a_redirect_inwards_is_refused_before_it_is_followed(web):
    web["https://feeds.example.com/sotd"] = httpx.Response(302, headers={"Location": "http://router.lan/admin"})
    with pytest.raises(HTTPException) as refused:
        rss.fetch_feed("https://feeds.example.com/sotd")
    assert refused.value.status_code == 400
    assert web["asked"] == ["https://feeds.example.com/sotd"]


def test_a_redirect_elsewhere_public_is_followed(web):
    web["https://feeds.example.com/sotd"] = httpx.Response(301, headers={"Location": "https://moved.example.com/sotd"})
    web["https://moved.example.com/sotd"] = RSS2
    assert rss.fetch_feed("https://feeds.example.com/sotd") == RSS2


@pytest.mark.parametrize("status", [404, 410])
def test_a_feed_that_is_gone_is_a_404_so_watching_it_pauses_quietly(web, status):
    web["https://feeds.example.com/sotd"] = httpx.Response(status)
    with pytest.raises(HTTPException) as gone:
        rss.fetch_feed("https://feeds.example.com/sotd")
    assert gone.value.status_code == 404


def test_a_server_error_is_not_mistaken_for_gone(web):
    web["https://feeds.example.com/sotd"] = httpx.Response(503)
    with pytest.raises(HTTPException) as failed:
        rss.fetch_feed("https://feeds.example.com/sotd")
    assert failed.value.status_code == 502


def test_an_enormous_feed_is_not_read_to_the_end(web, monkeypatch):
    monkeypatch.setattr(rss, "FEED_MAX_BYTES", 1000)
    web["https://feeds.example.com/sotd"] = b"<rss>" + b" " * 5000 + b"</rss>"
    with pytest.raises(HTTPException) as refused:
        rss.fetch_feed("https://feeds.example.com/sotd")
    assert refused.value.status_code == 422


# ---------------------------------------------------------------------------
# The importer
# ---------------------------------------------------------------------------

def test_a_feed_is_read_as_its_songs_with_the_rest_owned_up_to(web):
    web["https://feeds.example.com/blog"] = ATOM
    read = rss._read_playlist("https://feeds.example.com/blog", None)
    assert read.tracks == [("Ken Newman", "Taken")]
    assert read.name == "A Blog"
    assert read.video_ids == [None]
    assert not read.partial
    assert "Skipped 1 of 2" in read.warning and "Stream" in read.warning


def test_a_feed_of_no_songs_says_so(web):
    web["https://feeds.example.com/shows"] = (
        b"<rss><channel><title>NPR Music</title><item><title>The best songs of 2026</title></item></channel></rss>"
    )
    with pytest.raises(HTTPException) as empty:
        rss._read_playlist("https://feeds.example.com/shows", None)
    assert empty.value.status_code == 422
    assert "one song" in empty.value.detail


def test_a_feed_link_is_claimed_and_a_web_page_is_not(web):
    web["https://feeds.example.com/sotd"] = RSS2
    web["https://feeds.example.com/about"] = b"<!DOCTYPE html><html></html>"
    assert rss._match_playlist("https://feeds.example.com/sotd") == "https://feeds.example.com/sotd"
    assert rss._match_playlist("https://feeds.example.com/about") is None
    assert rss._match_playlist("https://feeds.example.com/missing") is None
    assert rss._match_playlist("https://nowhere.invalid/feed") is None
    assert rss._match_playlist("not a link at all") is None


def test_a_private_link_says_why_rather_than_calling_itself_unsupported(web):
    with pytest.raises(HTTPException) as refused:
        rss._match_playlist("http://router.lan/feed")
    assert "public" in refused.value.detail


def test_feeds_are_asked_last_so_no_other_link_is_ever_fetched(web):
    assert list(platforms.PLATFORMS)[-1] == "rss"
    assert platforms.detect_playlist("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M")[0] == "spotify"
    assert not web.get("asked")
    web["https://feeds.example.com/sotd"] = RSS2
    assert platforms.detect_playlist("https://feeds.example.com/sotd") == ("rss", "https://feeds.example.com/sotd")


def test_a_feed_is_watchable_and_append_only():
    feed = platforms.get("rss")
    assert feed.watchable and feed.append_only
    assert not any(p.append_only for p in platforms.PLATFORMS.values() if p.id not in ("rss", "telegram"))


# ---------------------------------------------------------------------------
# Watching one: always append
# ---------------------------------------------------------------------------

@pytest.fixture
def fresh_db(monkeypatch, tmp_path):
    """A real MusicGrabber schema on a throwaway file, with a cold pool."""
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "feeds.db")
    monkeypatch.setattr(db, "_DB_POOL_SIZE", 4)
    monkeypatch.setattr(db, "_db_pool", queue.LifoQueue(maxsize=4))
    monkeypatch.setattr(db, "_db_pool_created", 0)
    monkeypatch.setattr(db, "_db_pool_lock", threading.Lock())
    db.init_db()
    return db.db_conn


ADMIN = SimpleNamespace(state=SimpleNamespace(user_id=None, is_admin=True))


@pytest.fixture
def watched_feed(fresh_db, monkeypatch):
    """Watch a feed while asking for mirror mode, as the add form might."""
    from core.models import WatchedPlaylistRequest
    from routes import watched_playlists as routes

    url = "https://feeds.example.com/sotd"
    read = PlaylistRead([("Land of Talk", "Broken Tongue")], "Song of the Day", None, [None])
    monkeypatch.setattr(routes, "detect_playlist_platform", lambda u: ("rss", u))
    monkeypatch.setattr(routes, "fetch_playlist_tracks", lambda *a, **kw: read)
    monkeypatch.setattr(routes, "wake_scheduler", lambda: None)
    monkeypatch.setattr(routes, "start_bulk_import_for_tracks", lambda *a, **kw: "import01")
    added = routes.add_watched_playlist(
        WatchedPlaylistRequest(url=url, sync_mode="mirror", convert_audio=False), ADMIN,
    )
    return routes, added["id"]


def test_a_feed_asked_to_mirror_is_watched_in_append_anyway(watched_feed, fresh_db):
    _, playlist_id = watched_feed
    with fresh_db() as conn:
        mode = conn.execute("SELECT sync_mode FROM watched_playlists WHERE id = ?", (playlist_id,)).fetchone()[0]
    assert mode == "append"


def test_a_feed_cannot_be_switched_to_mirror_later(watched_feed, fresh_db):
    from core.models import WatchedPlaylistUpdate

    routes, playlist_id = watched_feed
    with pytest.raises(HTTPException) as refused:
        routes.update_watched_playlist(playlist_id, WatchedPlaylistUpdate(sync_mode="mirror"), ADMIN)
    assert refused.value.status_code == 400
    with fresh_db() as conn:
        mode = conn.execute("SELECT sync_mode FROM watched_playlists WHERE id = ?", (playlist_id,)).fetchone()[0]
    assert mode == "append"
    # Append is still fine to ask for: it is what it already is.
    routes.update_watched_playlist(playlist_id, WatchedPlaylistUpdate(sync_mode="append"), ADMIN)


def test_the_card_is_told_a_feed_is_append_only(watched_feed):
    routes, playlist_id = watched_feed
    listed = {p["id"]: p for p in routes.list_watched_playlists(ADMIN)["playlists"]}
    assert listed[playlist_id]["append_only"] is True
    assert listed[playlist_id]["platform"] == "rss"


# ---------------------------------------------------------------------------
# The real feeds it was built against
# ---------------------------------------------------------------------------

@pytest.mark.slow
@pytest.mark.parametrize("url", [
    "https://feeds.publicradio.org/public_feeds/song-of-the-day",
    "https://kutkutx.studio/category/song-of-the-day/feed",
    "https://www.obscuresound.com/feed/",
])
def test_the_real_feeds_still_read_as_songs(url):
    read = rss._read_playlist(url, None)
    assert len(read.tracks) >= 3
    assert all(artist and title for artist, title in read.tracks)
