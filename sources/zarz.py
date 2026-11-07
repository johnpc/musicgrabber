"""Tidal's public catalogue, with lossless delivery through api.zarz.moe."""

import functools
from urllib.parse import urlsplit

import httpx

from core.constants import (
    SEARCH_MAX_PER_SOURCE_ZARZ, SERVICECHECK_TIMEOUT, TIDAL_API_BASE,
    TIDAL_API_COUNTRY, TIDAL_API_TOKEN, TIER_LOSSLESS, TIMEOUT_ZARZ_HTTP,
)
from toolkit.scoring import parse_duration, score_search_result_with_breakdown
from toolkit.zarz import download_tidal
from sources.base import Source, hosts

_tidal_audio = hosts("audio.tidal.com")


def _get(path, **params):
    response = httpx.get(TIDAL_API_BASE + path,
        params={"countryCode": TIDAL_API_COUNTRY, **params},
        headers={"X-Tidal-Token": TIDAL_API_TOKEN, "Accept": "application/json"},
        timeout=TIMEOUT_ZARZ_HTTP)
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


def search(query, limit):
    try:
        tracks = _get("/search/tracks", query=query, limit=max(1, min(limit, 30))).get("items") or []
        results = [_result(track, query) for track in tracks
                   if track.get("id") and track.get("title") and track.get("duration")
                   and track.get("audioQuality") in ("LOSSLESS", "HI_RES", "HI_RES_LOSSLESS")]
        return sorted(results, key=lambda item: item["relevance_score"], reverse=True)
    except Exception as error:
        print(f"Zarz catalogue search failed: {type(error).__name__}")
        return []


def health():
    try:
        response = httpx.get("https://api.zarz.moe/v1/health", timeout=SERVICECHECK_TIMEOUT)
        response.raise_for_status()
        if not response.json().get("services", {}).get("tidal", {}).get("ok"):
            return False, "Zarz reports its Tidal provider unavailable"
        if not _get("/tracks/20115564").get("id"):
            return False, "Tidal catalogue is unavailable"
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
    pipeline="direct", search=search, health=health, owns_url=_owns,
    estimate_tier=lambda result: (TIER_LOSSLESS, False),
    max_per_search=SEARCH_MAX_PER_SOURCE_ZARZ,
    download=download, download_ext=".flac", preview=preview,
    isrc_of=isrc_of, tags_of=tags_of,
    expected_hosts="zarz://tidal/<track id>",
)
