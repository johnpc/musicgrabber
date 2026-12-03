"""Amazon Music's lossless catalogue, delivered through api.zarz.moe.

Phase one: no free-text search yet (that needs Amazon's own "skill" API, a job
for another day). What this does give is the download, and two ways in that
cover the automated flows: a pasted Amazon Music track link, and ISRC pinning,
which is how albums, watched playlists, bulk imports and upgrades find a track.

The handle is amazon://track/<ASIN>, carrying the ISRC and duration when the
thing that resolved it knew them, so the download gets an exact MusicBrainz
lookup and an early length check. The Zarz gateway resolves the Widevine
licence itself and hands back the content key, so there is no CDM here; the
bytes are decrypted with ffmpeg in toolkit/zarz_amazon.py.
"""

import re
from urllib.parse import parse_qsl, urlsplit

import httpx

from core.constants import (
    AMAZON_ASIN_RE, SEARCH_MAX_PER_SOURCE_AMAZON, SERVICECHECK_TIMEOUT,
    TIER_LOSSLESS, TIMEOUT_DEEZER,
)
from toolkit import deezer, zarz_amazon_session
from toolkit.scoring import parse_duration, score_search_result_with_breakdown
from toolkit.zarz_amazon import download_amazon
from sources.base import Source, Verification

_ASIN = re.compile(AMAZON_ASIN_RE)
_ISRC = re.compile(r"^[A-Z]{2}[A-Z0-9]{3}\d{7}$")
# music.amazon.<tld>/albums/<asin>?trackAsin=<asin>, or /tracks/<asin>.
_LINK = re.compile(
    r"https?://music\.amazon\.[a-z.]{2,6}/(?:albums|tracks|track)/([A-Za-z0-9]+)(?:/[^\s?#]*)?(?:\?[^\s#]*)?",
    re.IGNORECASE | re.ASCII)
_ODESLI = "https://api.song.link/v1-alpha.1/links"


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

def _result(asin, title, artist, *, isrc="", duration=0, album="", cover="", query=""):
    score, breakdown = score_search_result_with_breakdown(
        f"{artist} - {title}", artist, query or f"{artist} {title}",
        duration_seconds=duration or None, view_count=None)
    score += 70
    breakdown.append("label_release=+70")
    return {
        "video_id": f"amazon_{asin}", "title": title, "channel": artist,
        "album": album, "duration": parse_duration(duration) if duration else "",
        "thumbnail": cover, "is_playlist": False, "video_count": None,
        "source": "amazon", "source_url": _handle(asin, isrc, duration),
        "quality": "FLAC", "relevance_score": score, "score_breakdown": breakdown,
        "slskd_username": None, "slskd_filename": None, "slskd_size": None,
    }


# ---------------------------------------------------------------------------
# ISRC -> ASIN, via Deezer then song.link (odesli)
# ---------------------------------------------------------------------------

def _asin_from_amazon_url(url):
    """The track ASIN an Amazon Music URL points at: trackAsin wins, else path."""
    parts = urlsplit(url or "")
    if not parts.hostname or not parts.hostname.lower().startswith("music.amazon."):
        return ""
    track_asin = dict(parse_qsl(parts.query)).get("trackAsin") or dict(parse_qsl(parts.query)).get("trackasin")
    if track_asin and _ASIN.fullmatch(track_asin.upper()):
        return track_asin.upper()
    segments = [segment for segment in parts.path.split("/") if segment]
    if len(segments) >= 2 and segments[0].lower() in ("tracks", "track") and _ASIN.fullmatch(segments[1].upper()):
        return segments[1].upper()
    return ""


def _amazon_asin_for_deezer(deezer_id):
    """Ask odesli which Amazon Music track a Deezer track maps to."""
    try:
        response = httpx.get(_ODESLI, params={
            "url": f"https://www.deezer.com/track/{deezer_id}", "songIfSingle": "true",
        }, timeout=TIMEOUT_DEEZER, follow_redirects=True)
        response.raise_for_status()
        links = (response.json() or {}).get("linksByPlatform") or {}
    except (httpx.HTTPError, ValueError):
        return ""
    url = (links.get("amazonMusic") or {}).get("url") or ""
    return _asin_from_amazon_url(url)


def resolve_isrc(isrc, artist, title):
    """Pin the exact Amazon recording for an ISRC, or None.

    Deezer turns the ISRC into a track (and gives us its title, artist and
    length for free); odesli turns that track into the Amazon ASIN.
    """
    isrc = (isrc or "").strip().upper()
    if not _ISRC.fullmatch(isrc):
        return None
    try:
        track = deezer.get(f"/track/isrc:{isrc}")
    except Exception:
        return None
    deezer_id = track.get("id")
    if not deezer_id:
        return None
    asin = _amazon_asin_for_deezer(deezer_id)
    if not asin:
        return None
    album = track.get("album") or {}
    return _result(
        asin, track.get("title") or title, (track.get("artist") or {}).get("name") or artist,
        isrc=isrc, duration=int(track.get("duration") or 0),
        album=album.get("title", ""), cover=album.get("cover_medium") or album.get("cover") or "",
        query=f"{artist} {title}")


def resolve_link(text):
    """A pasted Amazon Music track link, answered with that track.

    We have no catalogue lookup yet, so the card is thin (the ASIN, no title);
    the download's fingerprint and MusicBrainz pass fill the tags in.
    """
    match = _LINK.fullmatch((text or "").strip())
    if not match:
        return None
    asin = match.group(1).upper()
    direct = _asin_from_amazon_url(text.strip())
    asin = direct or (asin if _ASIN.fullmatch(asin) else "")
    if not asin:
        return []
    return [_result(asin, f"Amazon Music track {asin}", "", query=asin)]


# ---------------------------------------------------------------------------
# Search is phase two; the source still needs to answer the call.
# ---------------------------------------------------------------------------

def search(query, limit):
    # Free-text search needs Amazon's own skill API (see sources/amazon.py).
    # Until then the source works through resolve_isrc and resolve_link only.
    return []


def health():
    """Is the Zarz gateway up and does it still own an Amazon provider?"""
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
    return True, ""


def download(handle, output_path, artist="", title=""):
    asin, _isrc, duration = _parse(handle)
    download_amazon(asin, output_path, float(duration))


def isrc_of(handle):
    try:
        return _parse(handle)[1]
    except (ValueError, AttributeError):
        return ""


SOURCE = Source(
    id="amazon", label="Amazon Music", badge="AMZN", colour="#00a8e1",
    pipeline="direct", search=search, health=health, owns_url=_owns,
    estimate_tier=lambda result: (TIER_LOSSLESS, False),
    max_per_search=SEARCH_MAX_PER_SOURCE_AMAZON,
    download=download, download_ext=".flac",
    resolve_isrc=resolve_isrc, resolve_link=resolve_link, isrc_of=isrc_of,
    expected_hosts="amazon://track/<ASIN>",
    verification=Verification(
        status=zarz_amazon_session.verification_status,
        start=zarz_amazon_session.start_verification,
        finish=zarz_amazon_session.finish_verification,
        keep_alive=zarz_amazon_session.keep_alive),
)
