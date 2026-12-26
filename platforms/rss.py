"""
MusicGrabber - RSS and Atom feeds (GitLab #129)

A song-of-the-day feed is a playlist that only ever grows: each item is one
song, named in its title. The audio the feed links to is the broadcaster's
128k with a presenter wrapped round it, so it is never fetched. The names go
through the normal search like any other playlist's.

Tested against, on 2026-12-14:
  https://feeds.publicradio.org/public_feeds/song-of-the-day   Artist - Title
  https://kutkutx.studio/category/song-of-the-day/feed         Artist: “Title” [Live In Studio 1A]
  https://www.obscuresound.com/feed/                           Artist – “Title”, EPs as ‘Name’ EP

No two feeds write a title the same way, so the quoted song name is looked for
first and a spaced dash second. Anything else (an EP, a compilation post, a
whole radio show) is skipped and counted, never guessed at.

A feed drops old episodes as new ones arrive, so watching one is always append
(Platform.append_only): mirror mode would forget last week's songs as soon as
the station did.

Feed links have no shape of their own, so this importer sits last in the
registry and fetches whatever link nobody else claimed to see if it is a feed.
That makes it the one importer that goes wherever a user points it, so it
refuses any address that is not on the public internet, redirects included:
a watched playlist is not a way to explore the server's own network.
"""

import html
import ipaddress
import re
import socket
import xml.etree.ElementTree as ET
from urllib.parse import urlparse

import httpx
from fastapi import HTTPException

from core.constants import FEED_MAX_BYTES, TIMEOUT_FEED_FETCH
from platforms.base import Platform, PlaylistRead

_USER_AGENT = "MusicGrabber feed reader"
_ACCEPT = "application/rss+xml, application/atom+xml, application/xml;q=0.9, text/xml;q=0.9, */*;q=0.5"

# Every feed seen so far lists far fewer; KUTX's 600 KB is ten items.
_MAX_ITEMS = 500


# ---------------------------------------------------------------------------
# Fetching, from the public internet only
# ---------------------------------------------------------------------------

class _NotPublic(HTTPException):
    def __init__(self, host: str):
        super().__init__(
            status_code=400,
            detail=f"{host} is not on the public internet, and feeds are only read from public addresses.",
        )


def _check_host(host: str | None) -> None:
    """Raise _NotPublic unless every address the host resolves to is public."""
    if not host:
        raise HTTPException(status_code=400, detail="That link has no host to fetch a feed from.")
    try:
        infos = socket.getaddrinfo(host.strip("[]"), None)
    except (socket.gaierror, UnicodeError):
        raise HTTPException(status_code=502, detail=f"Could not look up {host}.")
    for info in infos:
        address = ipaddress.ip_address(info[4][0].split("%", 1)[0])
        if not address.is_global:
            raise _NotPublic(host)


def _check_request(request: httpx.Request) -> None:
    # Runs for the first request and again for every redirect it is sent on.
    _check_host(request.url.host)


def fetch_feed(url: str) -> bytes:
    """The feed's bytes, or an HTTPException saying why not.

    A 404 or 410 is a 404, which a watched refresh counts towards pausing the
    playlist as gone: a dead feed goes quiet rather than failing every hour.
    """
    _check_host(urlparse(url).hostname)
    try:
        with httpx.Client(
            timeout=TIMEOUT_FEED_FETCH, follow_redirects=True, max_redirects=5,
            headers={"User-Agent": _USER_AGENT, "Accept": _ACCEPT},
            event_hooks={"request": [_check_request]},
        ) as client:
            with client.stream("GET", url) as response:
                if response.status_code in (404, 410):
                    raise HTTPException(status_code=404, detail="That feed is gone: its site says it no longer exists.")
                if response.status_code >= 400:
                    raise HTTPException(
                        status_code=502, detail=f"The feed's site answered HTTP {response.status_code}.",
                    )
                body = bytearray()
                for chunk in response.iter_bytes():
                    body += chunk
                    if len(body) > FEED_MAX_BYTES:
                        raise HTTPException(status_code=422, detail="That feed is too big to be a list of songs.")
                return bytes(body)
    except httpx.HTTPError as error:
        raise HTTPException(status_code=502, detail=f"Could not fetch the feed ({type(error).__name__}).")


# ---------------------------------------------------------------------------
# Reading the XML
# ---------------------------------------------------------------------------

def _local(tag) -> str:
    """An element's name without its namespace; comments have no string tag."""
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _text(element) -> str:
    """Its text, any markup and entities in it undone, whitespace collapsed."""
    raw = "".join(element.itertext())
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", raw))).strip()


def _child_title(element) -> str:
    for child in element:
        if _local(child.tag) == "title":
            return _text(child)
    return ""


def parse_feed(body: bytes) -> tuple[str, list[str]] | None:
    """(the feed's name, each item's title in feed order) for RSS or Atom, else None."""
    body = body.removeprefix(b"\xef\xbb\xbf").lstrip()
    try:
        # A stranger's XML, and ElementTree is safe with it: it never fetches an
        # external entity, and the image's expat caps entity expansion (see
        # toolkit/zarz.py, tested in test_zarz.py).
        root = ET.fromstring(body)  # nosec B314 - expat caps entity expansion
    except ET.ParseError:
        return None
    if _local(root.tag) not in ("rss", "feed", "RDF"):
        return None
    # RSS 2.0 names itself in <channel>; Atom on the root; RSS 1.0 (RDF) in a
    # <channel> whose items sit beside it rather than in it.
    channel = next((child for child in root if _local(child.tag) == "channel"), root)
    items = [el for el in root.iter() if _local(el.tag) in ("item", "entry")][:_MAX_ITEMS]
    return _child_title(channel), [_child_title(item) for item in items]


# ---------------------------------------------------------------------------
# Reading a song out of a title
# ---------------------------------------------------------------------------

# Artist, an optional dash or colon, then the song in double quotes, then
# whatever is left: `Jade Fusco: “Smooth Talker”`, `Ken Newman – “Taken”`.
_QUOTED = re.compile(r'^(?P<artist>.+?)\s*(?:[-\u2013\u2014:]\s*)?[“"](?P<title>[^”"]+)[”"]\s*(?P<rest>.*)$')
# Artist, a dash with a space either side, title: `Land of Talk - Broken Tongue`.
_PLAIN = re.compile(r"^(?P<artist>.+?)\s+[-\u2013\u2014]\s+(?P<title>.+)$")
# Single quotes round the name mark a release, not a song: `‘Stream’ EP`.
_RELEASE = re.compile(r"^[‘'].+[’'](?:\s+(?:EP|LP|album|mixtape))?$", re.IGNORECASE)
_RELEASE_WORD = re.compile(r"^(?:EP|LP|album|mixtape)$", re.IGNORECASE)
# A trailing [Live In Studio 1A] or [KUTX Live At ACL Fest 2026]: the studio
# version is the one to fetch.
_BRACKETED = re.compile(r"\s*\[[^\]]*\]\s*$")
_COMPILATION = {"various artists", "various", "va", "v.a."}


def song_from_title(title: str) -> tuple[str, str] | None:
    """(artist, title) when an item's title names one song, else None."""
    title = re.sub(r"\s+", " ", title or "").strip()
    quoted = _QUOTED.match(title)
    # `Artist - Song "Nickname"` is a dashed title with quotes in it, not an
    # artist called "Artist - Song".
    if quoted and re.search(r"\s[-\u2013\u2014]\s", quoted["artist"]):
        quoted = None
    if quoted:
        artist, song, rest = quoted["artist"], quoted["title"], quoted["rest"].strip()
        if _RELEASE_WORD.match(rest):
            return None
        if rest.startswith("("):
            song = f"{song} {rest}"  # (feat. Someone) belongs to the song
    else:
        plain = _PLAIN.match(title)
        if not plain:
            return None
        artist, song = plain["artist"], _BRACKETED.sub("", plain["title"])
        if _RELEASE.match(song):
            return None
    artist, song = artist.strip(" :-\u2013\u2014"), song.strip()
    if not artist or not song or artist.lower() in _COMPILATION:
        return None
    return artist, song


def songs_from_titles(titles: list[str]) -> tuple[list[tuple[str, str]], list[str]]:
    """The songs the titles name, in order and once each, and the titles that named none."""
    songs, skipped, seen = [], [], set()
    for title in titles:
        song = song_from_title(title)
        if song is None:
            skipped.append(title)
        elif (key := (song[0].casefold(), song[1].casefold())) not in seen:
            seen.add(key)
            songs.append(song)
    return songs, skipped


# ---------------------------------------------------------------------------
# The importer
# ---------------------------------------------------------------------------

def _match_playlist(url: str) -> str | None:
    """The link itself when it is a feed. Only ever asked about a link no
    other importer claimed, since this one is last in the registry."""
    if not re.match(r"^https?://", url or "", re.IGNORECASE):
        return None
    try:
        body = fetch_feed(url)
    except _NotPublic:
        raise  # Worth saying, where "not a supported link" would mislead.
    except HTTPException:
        return None
    return url if parse_feed(body) is not None else None


def _read_playlist(url: str, user_id: str | None) -> PlaylistRead:
    parsed = parse_feed(fetch_feed(url))
    if parsed is None:
        raise HTTPException(status_code=422, detail="That link is not an RSS or Atom feed (any more).")
    name, titles = parsed
    songs, skipped = songs_from_titles(titles)
    if not songs:
        raise HTTPException(
            status_code=422,
            detail=(
                "No songs in that feed: none of its items reads as one song by one artist."
                if titles else "That feed has no items in it."
            ),
        )
    warning = None
    if skipped:
        example = skipped[0][:80]
        warning = (
            f"Skipped {len(skipped)} of {len(titles)} feed items that are not one song "
            f"(an EP, a compilation or a show), such as “{example}”."
        )
    name = name or urlparse(url).hostname or "Feed"
    print(f"[Feed] '{name}': {len(songs)} songs, {len(skipped)} items skipped")
    return PlaylistRead(songs, name, warning, [None] * len(songs))


PLATFORMS = (
    Platform("rss", match_playlist=_match_playlist, read_playlist=_read_playlist, append_only=True),
)
