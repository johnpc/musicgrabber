"""Tidal's public catalogue, with lossless delivery through api.zarz.moe."""

import functools
import re
import time
from urllib.parse import urlsplit

import httpx

from core.constants import (
    SEARCH_MAX_PER_SOURCE_ZARZ, SERVICECHECK_TIMEOUT, TIDAL_API_BASE,
    TIDAL_API_COUNTRY, TIDAL_API_PAGE_SIZE, TIDAL_API_TOKENS, TIER_LOSSLESS,
    TIMEOUT_ZARZ_HTTP, ZARZ_ALBUM_TRACKS_CACHE, ZARZ_SEARCH_ALBUMS_COOLDOWN,
    ZARZ_SEARCH_ALBUMS_MAX, ZARZ_SEARCH_ALBUMS_TIMEOUT,
)
from toolkit.scoring import parse_duration, score_search_result_with_breakdown
from toolkit import zarz_session
from toolkit.zarz import download_tidal
from sources.base import Source, Verification, hosts

_tidal_audio = hosts("audio.tidal.com")
_LOSSLESS = ("LOSSLESS", "HI_RES", "HI_RES_LOSSLESS")
# tidal.com/track/<id>, tidal.com/browse/track/<id>, listen.tidal.com/track/<id>,
# with or without the share link's trailing /u or ?u.
_TIDAL_TRACK_LINK = re.compile(
    r"https?://(?:www\.|listen\.)?tidal\.com/(?:browse/)?track/(\d{1,20})(?:/u)?/?(?:\?[^\s#]*)?(?:#\S*)?",
    re.IGNORECASE | re.ASCII)
# Album lookups stay off until this moment (monotonic) once Tidal says 429.
_albums_paused_until = 0.0


# The public token Tidal last answered for; asked first from then on.
_token = TIDAL_API_TOKENS[0]


def _get(path, timeout=TIMEOUT_ZARZ_HTTP, **params):
    """A catalogue read. A 401 means Tidal has closed this route to that token, so try the next."""
    global _token
    for token in (_token, *(other for other in TIDAL_API_TOKENS if other != _token)):
        response = httpx.get(TIDAL_API_BASE + path,
            params={"countryCode": TIDAL_API_COUNTRY, **params},
            headers={"X-Tidal-Token": token, "Accept": "application/json"},
            timeout=timeout)
        if response.status_code != 401:
            break
    if response.is_success:
        _token = token
    response.raise_for_status()
    return response.json()


def _track_id(handle):
    parts = urlsplit(handle or "")
    track_id = parts.path.removeprefix("/")
    if (parts.scheme != "zarz" or parts.netloc != "tidal" or not track_id.isascii()
            or not track_id.isdigit() or len(track_id) > 20 or parts.query or parts.fragment):
        raise ValueError("Invalid Zarz Tidal track handle")
    return track_id


def _owns(handle):
    try:
        _track_id(handle)
        return True
    except (ValueError, AttributeError):
        return False


@functools.lru_cache(maxsize=256)
def _track(track_id):
    return _get(f"/tracks/{track_id}")


def _artist(track):
    return ", ".join(item["name"] for item in track.get("artists", []) if item.get("name")) or (track.get("artist") or {}).get("name", "")


def _result(track, query):
    title = track.get("title", "")
    version = track.get("version", "")
    if version and version.casefold() not in title.casefold():
        title += f" ({version})"
    artist = _artist(track)
    duration = int(track.get("duration") or 0)
    score, breakdown = score_search_result_with_breakdown(
        f"{artist} - {title}", artist, query, duration_seconds=duration or None,
        view_count=None,
    )
    score += 70
    breakdown.append("label_release=+70")
    album = track.get("album") or {}
    cover = str(album.get("cover") or "").replace("-", "/")
    return {
        "video_id": f"zarz_{track['id']}", "title": title, "channel": artist,
        "album": album.get("title", ""), "duration": parse_duration(duration),
        "thumbnail": f"https://resources.tidal.com/images/{cover}/320x320.jpg" if cover else "",
        "is_playlist": False, "video_count": None, "source": "zarz",
        "source_url": f"zarz://tidal/{track['id']}", "quality": "FLAC",
        "relevance_score": score, "score_breakdown": breakdown,
        "slskd_username": None, "slskd_filename": None, "slskd_size": None,
    }


def _usable(track):
    return bool(track.get("id") and track.get("title") and track.get("duration")
                and track.get("audioQuality") in _LOSSLESS)


def _ranked(results):
    return sorted(results, key=lambda item: item["relevance_score"], reverse=True)


def search(query, limit):
    """One catalogue request, whoever is asking: bulk imports call this per track."""
    try:
        tracks = _get("/search/tracks", query=query, limit=max(1, min(limit, 30))).get("items") or []
        return _ranked([_result(track, query) for track in tracks if _usable(track)])
    except Exception as error:
        print(f"Zarz catalogue search failed: {type(error).__name__}")
        return []


def _words(text):
    """Lower case, bracketed versions and punctuation dropped: "Is It a Crime (Remastered)" -> "is it a crime"."""
    text = re.sub(r"[\(\[][^\)\]]*[\)\]]", " ", (text or "").casefold())
    return " ".join(re.sub(r"[^\w\s]", " ", text).split())


def _named(phrase, query_words):
    """The phrase appears in the query as whole words. One letter is never enough:
    an artist called "A" is not named by "Is It A Crime"."""
    words = _words(phrase)
    return len(words) >= 2 and f" {words} " in f" {query_words} "


def _without(query_words, phrases):
    """The query with these phrases taken out, unless that would leave nothing:
    for "Radiohead Creep", the single called Creep must not take the song with it."""
    for phrase in phrases:
        words = _words(phrase)
        rest = " ".join(f" {query_words} ".replace(f" {words} ", " ").split()) if len(words) >= 2 else query_words
        if rest:
            query_words = rest
    return query_words


def _is_the_song(track, query_words, album_title):
    """The track's title is most of what the query asks for, once its artist and
    album are taken out: "Is It a Crime" for "Sade Promise Is It A Crime", but
    not "Crime", which is merely one of its words."""
    artists = [artist.get("name", "") for artist in track.get("artists") or []]
    wanted = _without(query_words, [*artists, album_title])
    title = _words(track.get("title", ""))
    return _named(title, wanted) and 2 * len(title.split()) > len(wanted.split())


@functools.lru_cache(maxsize=ZARZ_ALBUM_TRACKS_CACHE)
def _album_tracks(album_id):
    # A release's track list does not change, so asking twice is just rude.
    return tuple(_get(f"/albums/{album_id}/tracks", timeout=ZARZ_SEARCH_ALBUMS_TIMEOUT,
                      limit=TIDAL_API_PAGE_SIZE).get("items") or [])


def _albums_to_open(albums, tracks, query_words):
    """The searched artist's albums that might hold a release the track search left out.

    Only albums by an artist the query names, and not one that already gave us
    the song. An album the query names (Promise, or a single named after the
    song) goes first, then the oldest: what the track search leaves out is
    usually the original album, while the remasters and best-ofs that came
    later turn up by themselves. Tidal's own album order shuffles between one
    search and the next, which is no way to spend a budget of three.
    """
    answered = {(track.get("album") or {}).get("id") for track in tracks
                if _is_the_song(track, query_words, (track.get("album") or {}).get("title", ""))}
    albums = [album for album in albums
              if album.get("id") and album["id"] not in answered
              and any(_named(artist.get("name", ""), query_words) for artist in album.get("artists") or [])]
    albums.sort(key=lambda album: (not _named(album.get("title", ""), query_words),
                                   album.get("releaseDate") or "9999"))
    return albums[:ZARZ_SEARCH_ALBUMS_MAX]


def _from_albums(query, tracks, albums):
    """Tracks of the searched song found on the artist's albums rather than by the track search.

    Tidal's track search returns one or two releases of a song and never the
    rest: Sade's "Is It a Crime" comes back from three compilations and a live
    set, never from Promise, the album it was written for. Rationed (see
    ZARZ_SEARCH_ALBUMS_MAX), one album at a time, and a 429 or a slow answer
    stops it, because the track search results are worth more than these.
    """
    global _albums_paused_until
    if time.monotonic() < _albums_paused_until:
        return []
    query_words = _words(query)
    known = {track.get("id") for track in tracks}
    found = []
    for album in _albums_to_open(albums, tracks, query_words):
        try:
            listed = _album_tracks(album["id"])
        except httpx.HTTPStatusError as error:
            if error.response.status_code == 429:
                _albums_paused_until = time.monotonic() + ZARZ_SEARCH_ALBUMS_COOLDOWN
                print(f"Zarz: Tidal rate-limited the album lookups; tracks only for {ZARZ_SEARCH_ALBUMS_COOLDOWN // 60} minutes")
                break
            continue
        except Exception as error:
            print(f"Zarz: album lookup gave up: {type(error).__name__}")
            break
        for track in listed:
            if (track.get("id") in known or not _usable(track)
                    or not _is_the_song(track, query_words, album.get("title", ""))):
                continue
            known.add(track["id"])
            found.append(_result(track, query))
    return found


def search_deep(query, limit):
    """For a person at the search box: the same search, plus the artist's albums.

    Tidal answers tracks and albums in one request, so finding the albums costs
    nothing; only opening them does (see _from_albums).
    """
    try:
        answer = _get("/search", query=query, limit=max(1, min(limit, 30)), types="TRACKS,ALBUMS")
    except Exception as error:
        print(f"Zarz catalogue search failed: {type(error).__name__}")
        return []
    tracks = (answer.get("tracks") or {}).get("items") or []
    albums = (answer.get("albums") or {}).get("items") or []
    results = [_result(track, query) for track in tracks if _usable(track)]
    return _ranked(results + _from_albums(query, tracks, albums))


def resolve_link(text):
    """A pasted Tidal track link, answered with exactly that track."""
    match = _TIDAL_TRACK_LINK.fullmatch((text or "").strip())
    if not match:
        return None
    try:
        track = _track(match.group(1))
    except httpx.HTTPStatusError as error:
        if error.response.status_code in (400, 404):
            return []
        raise
    if not _usable(track):
        return []
    return [_result(track, f"{_artist(track)} - {track.get('title', '')}")]


def health():
    try:
        response = httpx.get("https://api.zarz.moe/v1/health", timeout=SERVICECHECK_TIMEOUT)
        response.raise_for_status()
        if not response.json().get("services", {}).get("tidal", {}).get("ok"):
            return False, "Zarz reports its Tidal provider unavailable"
        if not _get("/tracks/20115564").get("id"):
            return False, "Tidal catalogue is unavailable"
        # Tidal closed search to a token once whilst lookups carried on, and a canary
        # that only looked tracks up waved it through (B1). Search is the point.
        if not _get("/search/tracks", query="nirvana lithium", limit=1).get("items"):
            return False, "Tidal catalogue search is unavailable"
        return True, ""
    except Exception:
        return False, "Zarz gateway or Tidal catalogue is unreachable"


def download(handle, output_path, artist="", title=""):
    track_id = _track_id(handle)
    download_tidal(track_id, output_path, float(_track(track_id).get("duration") or 0))


def preview(video_id, source_url, artist="", title=""):
    """Tidal's own 30-second clip, from the public catalogue, not the gateway.

    A resting mouse should not spend a download ticket, wake the verification
    browser, or earn a rate limit that then blocks the downloads people asked
    for. The FLAC can wait until somebody actually clicks.
    """
    try:
        url = _get(f"/tracks/{_track_id(source_url)}/previewurl").get("url") or ""
    except httpx.HTTPStatusError as error:
        if error.response.status_code < 500:
            raise LookupError("Tidal has no preview of this track") from None
        raise
    if not url.startswith("https://") or not _tidal_audio(url):
        raise LookupError("Tidal returned no playable preview")
    return url


def isrc_of(handle):
    return _track(_track_id(handle)).get("isrc", "")


def tags_of(result_id):
    track_id = result_id.removeprefix("zarz_")
    if not track_id.isascii() or not track_id.isdigit():
        return {}
    track = _track(track_id)
    album = track.get("album") or {}
    return {"album": album.get("title", ""), "album_artist": _artist(track)}


SOURCE = Source(
    id="zarz", label="Zarz", badge="ZARZ", colour="#6366f1",
    pipeline="direct", search=search, search_deep=search_deep,
    resolve_link=resolve_link, health=health, owns_url=_owns,
    estimate_tier=lambda result: (TIER_LOSSLESS, False),
    max_per_search=SEARCH_MAX_PER_SOURCE_ZARZ,
    download=download, download_ext=".flac", preview=preview,
    isrc_of=isrc_of, tags_of=tags_of,
    expected_hosts="zarz://tidal/<track id>",
    verification=Verification(
        status=zarz_session.verification_status, start=zarz_session.start_verification,
        finish=zarz_session.finish_verification, keep_alive=zarz_session.keep_alive),
)
