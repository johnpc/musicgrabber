"""
MusicGrabber - SoundCloud sets and likes

Read with yt-dlp. A watched SoundCloud playlist prefers SoundCloud as its
source unless told otherwise, since that is where every track demonstrably is.
"""

import json
import re

from fastapi import HTTPException

from core.constants import TIMEOUT_YTDLP_PLAYLIST
from core.utils import extract_artist_title
from platforms.base import Platform, PlaylistRead, length_item, with_details
from toolkit.scoring import positive_seconds
from toolkit.ytdlp import run_ytdlp_with_retries

_SETS_RE = re.compile(r'https?://soundcloud\.com/[^/]+/sets/[^/?]+', re.IGNORECASE)
_LIKES_RE = re.compile(r'https?://soundcloud\.com/[^/]+/likes', re.IGNORECASE)


def _fetch_soundcloud_playlist(url: str, items: list | None = None) -> tuple[list[tuple[str, str]], str]:
    """Fetch tracks from a SoundCloud set or likes URL via yt-dlp.

    Unlike YouTube, SoundCloud's flat-playlist mode returns stub entries with
    no title or uploader. --dump-single-json fetches the full playlist object
    including complete track metadata in one shot.

    Pass a list as *items* to have each kept track's length (yt-dlp's
    `duration`, in seconds) appended to it, aligned with the tracks returned.
    """
    cmd = [
        "yt-dlp",
        "--dump-single-json",
        "--no-warnings",
        url,
    ]
    result, timed_out = run_ytdlp_with_retries(
        cmd,
        TIMEOUT_YTDLP_PLAYLIST,
        allow_cookie_fallback=False,
        operation="SoundCloud playlist metadata lookup",
    )
    if timed_out:
        raise HTTPException(status_code=504, detail="Timeout fetching SoundCloud playlist")

    # yt-dlp may exit non-zero if individual tracks are geo-restricted, but
    # still return valid playlist JSON on stdout.  Parse first, fail later.
    try:
        data = json.loads(result.stdout.strip()) if result is not None else {}
    except (json.JSONDecodeError, ValueError):
        raise HTTPException(status_code=502, detail="Failed to fetch SoundCloud playlist")

    playlist_name = data.get("title") or "SoundCloud Playlist"
    entries = data.get("entries") or []

    tracks = []
    seen: set[tuple[str, str]] = set()

    for entry in entries:
        if not entry or not entry.get("id"):
            continue
        title = entry.get("title") or "Unknown"
        channel = entry.get("uploader") or entry.get("channel") or "Unknown"
        artist, clean_title = extract_artist_title(title, channel)
        key = (artist.lower(), clean_title.lower())
        if key not in seen:
            seen.add(key)
            tracks.append((artist, clean_title))
            if items is not None:
                items.append(length_item(artist, clean_title, positive_seconds(entry.get("duration"))))

    if not tracks:
        raise HTTPException(status_code=422, detail="No tracks found in SoundCloud playlist")

    return tracks, playlist_name


def _match_playlist(url: str) -> str | None:
    return url if (_SETS_RE.match(url) or _LIKES_RE.match(url)) else None


def _read_playlist(url: str, user_id: str | None) -> PlaylistRead:
    items: list = []
    tracks, name = _fetch_soundcloud_playlist(url, items)
    return with_details(PlaylistRead(tracks, name, None, [None] * len(tracks)), items)


PLATFORMS = (
    Platform("soundcloud", match_playlist=_match_playlist, read_playlist=_read_playlist,
             preferred_source="soundcloud"),
)
