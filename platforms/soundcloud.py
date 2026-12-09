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
from toolkit.ytdlp import _is_ytdlp_403, run_ytdlp_with_retries

_SETS_RE = re.compile(r'https?://soundcloud\.com/[^/]+/sets/[^/?]+', re.IGNORECASE)
_LIKES_RE = re.compile(
    r'https?://(?:(?:www|m)\.)?soundcloud\.com/(?P<profile>[^/?#]+)/likes/?(?:[?#].*)?$', re.IGNORECASE,
)


def _read_playlist(url: str, user_id: str | None) -> PlaylistRead:
    """Fetch tracks from a SoundCloud set or likes URL via yt-dlp.

    Flat results omit the uploader. Full metadata gives us the artist and
    recording length, and can contain a null for a track that could not be read.
    Only the metadata is wanted, so a DRM-protected track (no playable formats)
    still counts; another source can supply the audio.
    """
    likes = _LIKES_RE.fullmatch(url)
    if likes and likes["profile"].casefold() == "you":
        raise HTTPException(status_code=400, detail="Use your public SoundCloud profile's Likes URL: https://soundcloud.com/PROFILE/likes")
    failure = (
        "Could not read SoundCloud Likes. Check the public profile's /likes URL and try again."
        if likes else "Failed to fetch SoundCloud playlist"
    )
    cmd = [
        "yt-dlp",
        "--dump-single-json",
        "--no-warnings",
        "--ignore-no-formats-error",
    ]
    if likes:
        cmd.append("--ignore-errors")
    cmd.append(url)
    result, timed_out = run_ytdlp_with_retries(
        cmd,
        TIMEOUT_YTDLP_PLAYLIST,
        allow_cookie_fallback=False,
        operation="SoundCloud playlist metadata lookup",
        retry_forbidden=False,
    )
    if timed_out:
        raise HTTPException(status_code=504, detail="Timeout fetching SoundCloud playlist")
    if result is not None and _is_ytdlp_403(result.stderr or ""):
        # SoundCloud's firewall refuses some addresses outright, VPNs and
        # hosting providers especially; a broken link would not get a 403.
        failure = (
            "SoundCloud refused the request (HTTP 403). It blocks some internet addresses, "
            "VPNs and hosting providers especially, so try from another connection."
        )

    # Parse stdout even after an extraction error. A non-zero exit can still
    # return the tracks yt-dlp read before it hit an unavailable entry.
    try:
        data = json.loads(result.stdout) if result is not None else None
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=failure) from exc
    if not isinstance(data, dict):
        raise HTTPException(status_code=502, detail=failure)

    entries = data.get("entries")
    if not isinstance(entries, list):
        raise HTTPException(status_code=502, detail=failure)
    name = "SoundCloud Likes" if likes else "SoundCloud Playlist"
    playlist_title = data.get("title")
    if isinstance(playlist_title, str) and playlist_title.strip():
        name = playlist_title
    partial = result.returncode != 0 or any(line.startswith("ERROR:") for line in (result.stderr or "").splitlines())

    tracks = []
    items = []
    seen: set[tuple[str, str]] = set()

    for entry in entries:
        if not isinstance(entry, dict):
            partial = True
            continue
        # Likes can include entire sets. They are collections, so importing one
        # as an individual track would search for the set's title as a song.
        if entry.get("_type") in ("playlist", "multi_video"):
            continue
        title = entry.get("title")
        if not entry.get("id") or not isinstance(title, str) or not title.strip():
            partial = True
            continue
        channel = entry.get("uploader") or entry.get("channel") or "Unknown"
        artist, clean_title = extract_artist_title(title, channel if isinstance(channel, str) else "Unknown")
        key = (artist.lower(), clean_title.lower())
        if key not in seen:
            seen.add(key)
            tracks.append((artist, clean_title))
            items.append(length_item(artist, clean_title, positive_seconds(entry.get("duration"))))

    if not tracks:
        if partial:
            raise HTTPException(status_code=502, detail=failure)
        detail = "No individual tracks found in SoundCloud Likes" if likes else "No tracks found in SoundCloud playlist"
        raise HTTPException(status_code=422, detail=detail)

    warning = "Some SoundCloud tracks could not be read." if partial else None
    return with_details(PlaylistRead(tracks, name, warning, [None] * len(tracks), partial=partial), items)


def _match_playlist(url: str) -> str | None:
    return url if (_SETS_RE.match(url) or _LIKES_RE.match(url)) else None


PLATFORMS = (
    Platform("soundcloud", match_playlist=_match_playlist, read_playlist=_read_playlist,
             preferred_source="soundcloud"),
)
