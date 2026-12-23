"""Amazon Music's lossless catalogue, delivered through api.zarz.moe.

Text search uses Amazon's signed-out web catalogue. Pasted track links
resolve directly. Older saved handles may still carry an ISRC.

The handle is amazon://track/<ASIN>, carrying the ISRC and duration when the
thing that resolved it knew them, so the download gets an exact MusicBrainz
lookup and an early length check. The Zarz gateway resolves the Widevine
licence itself and hands back the content key, so there is no CDM here; the
bytes are decrypted with ffmpeg in toolkit/zarz_amazon.py.
"""

import re
from concurrent.futures import ThreadPoolExecutor, wait
from urllib.parse import parse_qsl, urljoin, urlsplit

import httpx

from core.constants import (
    AMAZON_ASIN_RE, AMAZON_CATALOGUE_TIMEOUT, AMAZON_MUSIC_HOST_RE, AMAZON_MUSIC_URL,
    AMAZON_PREVIEW_LENGTH_SLACK, AMAZON_PREVIEW_NAMED_SLACK, FALLBACK_MATCH_CONFIDENCE_FLOOR,
    LOSSLESS_SOURCE_BONUS, SEARCH_MAX_PER_SOURCE_AMAZON, SERVICECHECK_TIMEOUT, TIER_LOSSLESS,
)
from toolkit import amazon_catalogue, apple_catalogue, zarz_amazon_session
from toolkit.matching import compute_match_confidence, words_only
from toolkit.scoring import result_explicit, parse_duration, parse_duration_string, score_search_result_with_breakdown
from toolkit.zarz_amazon import download_amazon
from toolkit.zarz_diagnostics import TrackUnavailable
from sources.base import Source, Verification

_ASIN = re.compile(AMAZON_ASIN_RE)
_ISRC = re.compile(r"^[A-Z]{2}[A-Z0-9]{3}\d{7}$")
_MUSIC_HOST = re.compile(AMAZON_MUSIC_HOST_RE, re.ASCII)


# ---------------------------------------------------------------------------
# Our own handle: amazon://track/<ASIN>?isrc=...&d=...
# ---------------------------------------------------------------------------

def _handle(asin, isrc="", duration=0):
    query = []
    if isrc:
        query.append(f"isrc={isrc}")
    if duration:
        query.append(f"d={int(duration)}")
    return f"amazon://track/{asin}" + ("?" + "&".join(query) if query else "")


def _parse(handle):
    """ASIN, ISRC and duration from one of our handles, or ValueError."""
    parts = urlsplit(handle or "")
    asin = parts.path.removeprefix("/")
    if parts.scheme != "amazon" or parts.netloc != "track" or parts.fragment or not _ASIN.fullmatch(asin):
        raise ValueError("Invalid Amazon track handle")
    fields = dict(parse_qsl(parts.query))
    if set(fields) - {"isrc", "d"}:
        raise ValueError("Unexpected Amazon handle parameters")
    isrc = fields.get("isrc", "").upper()
    if isrc and not _ISRC.fullmatch(isrc):
        raise ValueError("Invalid ISRC in Amazon handle")
    duration = fields.get("d", "0")
    if not duration.isascii() or not duration.isdigit() or len(duration) > 6:
        raise ValueError("Invalid duration in Amazon handle")
    return asin, isrc, int(duration)


def _owns(handle):
    try:
        _parse(handle)
        return True
    except (ValueError, AttributeError):
        return False


# ---------------------------------------------------------------------------
# Building a result the rest of the app understands
# ---------------------------------------------------------------------------

def _result(asin, title, artist, *, isrc="", duration=0, album="", cover="", query="", explicit=None):
    score, breakdown = score_search_result_with_breakdown(
        f"{artist} - {title}", artist, query or f"{artist} {title}",
        duration_seconds=duration or None, view_count=None, catalogue=True)
    score += 70 + LOSSLESS_SOURCE_BONUS
    breakdown += ["label_release=+70", f"source_quality=+{LOSSLESS_SOURCE_BONUS} (lossless)"]
    return {
        "video_id": f"amazon_{asin}", "title": title, "channel": artist,
        "album": album, "explicit": explicit, "duration": parse_duration(duration) if duration else "",
        "thumbnail": cover, "is_playlist": False, "video_count": None,
        "source": "amazon", "source_url": _handle(asin, isrc, duration),
        "quality": "FLAC", "relevance_score": score, "score_breakdown": breakdown,
        "slskd_username": None, "slskd_filename": None, "slskd_size": None,
    }


# ---------------------------------------------------------------------------
# Amazon Music links
# ---------------------------------------------------------------------------

def _asin_from_amazon_url(url):
    """The track ASIN an Amazon Music URL points at: trackAsin wins, else path."""
    try:
        parts = urlsplit(url or "")
    except ValueError:
        return ""
    if parts.scheme not in ("https", "http") or not _MUSIC_HOST.fullmatch(parts.netloc.lower()):
        return ""
    kind, _, path_asin = parts.path.lower().removeprefix("/").partition("/")
    asin = path_asin.split("/", 1)[0].upper()
    if kind in ("tracks", "track", "albums") and asin.isascii() and asin.isalnum():
        fields = {key.lower(): value.upper() for key, value in parse_qsl(parts.query)}
        track_asin = fields.get("trackasin", "")
        if _ASIN.fullmatch(track_asin):
            return track_asin
        if kind != "albums" and _ASIN.fullmatch(asin):
            return asin
    return ""


def resolve_link(text):
    """Resolve a pasted track link. Fingerprinting and MusicBrainz fill the tags in."""
    asin = _asin_from_amazon_url((text or "").strip())
    if not asin:
        return None
    return [_result(asin, f"Amazon Music track {asin}", "", query=asin)]


def _text(value):
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        return _text(value.get("text") or value.get("defaultValue") or value.get("observer"))
    return ""


def _album_of(link):
    """The album ASIN in a tile's "/albums/<ASIN>?trackAsin=..." link, or ""."""
    path = urlsplit(link or "").path
    asin = path.removeprefix("/albums/").split("/", 1)[0].upper() if path.startswith("/albums/") else ""
    return asin if _ASIN.fullmatch(asin) else ""


def _lengths(albums):
    """{track ASIN: seconds} across these albums, fetched side by side.

    Amazon's search tiles carry no length, and a result without one misses the
    duration checks every other lossless source gets. An album that does not
    answer in time just leaves its tracks without a length, as before.
    """
    found = {}
    if not albums:
        return found
    pool = ThreadPoolExecutor(max_workers=min(4, len(albums)))
    futures = [pool.submit(amazon_catalogue.album_lengths, album) for album in albums]
    done, _ = wait(futures, timeout=AMAZON_CATALOGUE_TIMEOUT)
    pool.shutdown(wait=False, cancel_futures=True)
    for future in done:
        try:
            found.update(future.result())
        except (httpx.HTTPError, ValueError, RuntimeError):
            pass
    return found


def _rating(item):
    """Amazon can put its E badge on the row or inside its text widget."""
    clean = False
    if isinstance(item, dict):
        if "explicit" in _text(item.get("explicitAriaLabel")).casefold():
            return True
        if isinstance(item.get("tags"), list):
            if "E" in item["tags"]:
                return True
            clean = not item["tags"]
        item = item.values()
    elif not isinstance(item, list):
        return None
    for child in item:
        rating = _rating(child)
        if rating is True:
            return True
        clean = clean or rating is False
    return False if clean else None


def search(query, limit):
    if limit <= 0 or not query.strip() or query.lstrip().lower().startswith(("https://", "http://")):
        return []
    tiles = {}
    for item in amazon_catalogue.track_items(amazon_catalogue.search(query)):
        title = _text(item.get("primaryText"))
        artist = _text(item.get("secondaryText1")) or _text(item.get("secondaryText"))
        if not title or not artist:
            continue
        for field in ("primaryTextLink", "primaryLink"):
            link = (item.get(field) or {}).get("deeplink")
            asin = _asin_from_amazon_url(urljoin(AMAZON_MUSIC_URL, link or ""))
            if asin:
                break
        else:
            continue
        cover = _text(item.get("image"))
        duration = parse_duration_string(_text(item.get("secondaryText3") or item.get("duration"))) or 0
        album = _album_of((item.get("primaryLink") or {}).get("deeplink"))
        tile = tiles.setdefault(asin, {
            "title": title, "artist": artist, "album": album, "duration": duration,
            "explicit": result_explicit({"title": title}),
            "cover": cover if cover.startswith("https://") else "",
        })
        # The same track as a tile and as a table row: keep what each knows.
        rating = _rating(item)
        if rating is True or tile["explicit"] is None:
            tile["explicit"] = rating
        tile["duration"] = tile["duration"] or duration
        tile["album"] = tile["album"] or album
    # Rank without lengths first, so only the albums of results we keep are fetched.
    ranked = sorted(tiles.items(), key=lambda pair: _result(
        pair[0], pair[1]["title"], pair[1]["artist"], query=query)["relevance_score"], reverse=True)[:limit]
    lengths = _lengths(sorted({tile["album"] for asin, tile in ranked if tile["album"] and not tile["duration"]}))
    results = [_result(asin, tile["title"], tile["artist"], duration=tile["duration"] or lengths.get(asin, 0),
                       cover=tile["cover"], query=query, explicit=tile["explicit"]) for asin, tile in ranked]
    return sorted(results, key=lambda result: result["relevance_score"], reverse=True)


def health():
    """Check that the download gateway and the search catalogue both respond."""
    try:
        response = httpx.get("https://api.zarz.moe/v1/health", timeout=SERVICECHECK_TIMEOUT)
        response.raise_for_status()
        services = (response.json().get("services") or {})
    except Exception:
        return False, "Zarz gateway is unreachable"
    # The gateway may key the provider under any of these; a present-and-false
    # flag is a real outage, an absent one is nothing to go on.
    for key in ("amazon", "amazonmusic", "amz", "amazeamazeamaze"):
        provider = services.get(key)
        if isinstance(provider, dict) and provider.get("ok") is False:
            return False, "Zarz reports its Amazon provider unavailable"
    try:
        if not search("Daft Punk Get Lucky", 1):
            return False, "Amazon Music catalogue search returned no tracks"
    except (httpx.HTTPError, ValueError, RuntimeError):
        return False, "Amazon Music catalogue search is unavailable"
    return True, ""


def _alternate_release(asin, duration, artist, title):
    """Another Amazon listing of the same recording, or None.

    Amazon retires IDs and relists the song under a new one. The catalogue shows
    no ISRC, so the name, credit, and length all have to agree, and so does the
    explicit badge: with the old listing gone, copies that disagree on it are
    left to the Tidal route, which can tell them apart.
    """
    if not duration or not artist or not title:
        return None
    listed = search(f"{artist} {title}", SEARCH_MAX_PER_SOURCE_AMAZON)
    gone = next((item for item in listed if _parse(item["source_url"])[0] == asin), None)
    if gone:
        artist, title = gone["channel"], gone["title"]
    matches = [item for item in listed if item is not gone
               and item["title"].casefold() == title.casefold()
               and item["channel"].casefold() == artist.casefold()
               and 0 < _parse(item["source_url"])[2]
               and abs(_parse(item["source_url"])[2] - duration) <= 2]
    if gone:
        matches = [item for item in matches if item["explicit"] == gone["explicit"]]
    elif len({item["explicit"] for item in matches}) > 1:
        return None
    return _parse(matches[0]["source_url"])[0] if matches else None


def download(handle, output_path, artist="", title=""):
    asin, _isrc, duration = _parse(handle)
    try:
        download_amazon(asin, output_path, float(duration))
    except TrackUnavailable:
        try:
            other = _alternate_release(asin, duration, artist, title)
        except (httpx.HTTPError, RuntimeError, ValueError, TypeError, AttributeError, KeyError):
            other = None
        if not other:
            raise
        print(f"Zarz: Amazon listing {asin} unavailable, trying matching listing {other}")
        download_amazon(other, output_path, float(duration))


def preview(video_id, source_url, artist="", title=""):
    """Amazon offers no signed-out clip. Match an Apple preview on name and length."""
    _asin, _isrc, duration = _parse(source_url)
    if not artist or not title:
        raise LookupError("No artist and title to find a preview by")
    # Amazon repeats guest credits in both fields. Apple can return no songs
    # for that query. Keep mix and remaster labels for the version check.
    artist = re.split(r"\s+(?:feat(?:uring)?|ft)\.?\s+", artist, maxsplit=1, flags=re.I)[0]
    title = re.sub(r"\s*\[(?:feat(?:uring)?|ft)\.?\s+[^]]+\]", "", title, flags=re.I).strip()
    if not title:
        raise LookupError("No song title to find a preview by")
    wanted_title, wanted_artist = words_only(title).casefold(), words_only(artist).casefold()
    near = None
    for track in apple_catalogue.search_songs(f"{artist} {title}", limit=10):
        clip = track.get("preview") or ""
        if not clip.startswith("https://"):
            continue
        name, credit = track.get("title") or "", track.get("artist") or ""
        if not name or not credit:
            continue
        gap = abs((track.get("duration") or 0) - duration) if duration else 0
        if (words_only(name).casefold() == wanted_title and words_only(credit).casefold() == wanted_artist
                and gap <= AMAZON_PREVIEW_NAMED_SLACK):
            return clip
        if duration and gap <= AMAZON_PREVIEW_LENGTH_SLACK and not near:
            confidence, _ = compute_match_confidence(artist, title, name, credit, catalogue=True)
            if confidence >= FALLBACK_MATCH_CONFIDENCE_FLOOR:
                near = clip
    if near:
        return near
    raise LookupError("No matching preview of this track")


def isrc_of(handle):
    try:
        return _parse(handle)[1]
    except (ValueError, AttributeError):
        return ""


SOURCE = Source(
    # Wears Zarz's badge and colour: one gateway, one chip. The label still
    # says which road, for the history and the logs.
    id="amazon", label="Zarz (Amazon)", badge="ZARZ", colour="#6366f1",
    pipeline="direct", search=search, health=health, owns_url=_owns,
    estimate_tier=lambda result: (TIER_LOSSLESS, False),
    max_per_search=SEARCH_MAX_PER_SOURCE_AMAZON,
    download=download, download_ext=".flac", preview=preview,
    alternate_route="zarz", route_of="zarz",
    duration_of=lambda handle: _parse(handle)[2],
    resolve_link=resolve_link, isrc_of=isrc_of,
    expected_hosts="amazon://track/<ASIN>",
    verification=Verification(
        status=zarz_amazon_session.verification_status,
        start=zarz_amazon_session.start_verification,
        finish=zarz_amazon_session.finish_verification,
        keep_alive=zarz_amazon_session.keep_alive),
)
