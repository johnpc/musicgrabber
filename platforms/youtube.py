"""
MusicGrabber - YouTube and YouTube Music playlists

Read with yt-dlp's flat-playlist listing, which also hands back each track's
original video id, aligned with the tracks. YouTube Music albums are the auto-generated OLAK5uy_ playlists, read with the
same yt-dlp call.
"""

import json
import re

from fastapi import HTTPException

from core.constants import TIMEOUT_YTDLP_PLAYLIST
from core.utils import extract_artist_title
from platforms.base import Platform, PlaylistRead, length_item, with_details
from toolkit.scoring import positive_seconds
from toolkit.ytdlp import (
    _ytdlp_base_args,
    classify_ytdlp_failure,
    is_personalised_youtube_playlist,
    resolve_cookie_file,
    run_ytdlp_with_retries,
)

# /playlist?list=... or /watch?v=...&list=... (Mixes, Radio, etc.)
_PLAYLIST_RE = re.compile(r'https?://(www\.|music\.)?youtube\.com/(?:playlist|watch)\?[^"]*list=([a-zA-Z0-9_-]+)')
# YouTube's auto-generated album playlists are the ones prefixed OLAK5uy_, on
# either the music. or www. host. That prefix is the whole signal: an ordinary
# user playlist (PL...) or a mix (RD...) is not an album and must not be
# treated as one. Album *browse* URLs (music.youtube.com/browse/MPREb_...) are
# not matched, because yt-dlp cannot read that shape.
_ALBUM_RE = re.compile(
    r'^https?://(?:music|www)\.youtube\.com/(?:playlist|watch)\?'
    r'(?:[^#]*&)?list=(OLAK5uy_[A-Za-z0-9_-]+)(?:[&#].*)?$',
    re.IGNORECASE,
)


def _match_playlist(url: str) -> str | None:
    found = _PLAYLIST_RE.search(url)
    return found.group(2) if found else None


def _read_playlist(url: str, user_id: str | None) -> PlaylistRead:
    # Use yt-dlp to get playlist info
    m = re.search(r'list=([a-zA-Z0-9_-]+)', url)
    if not m:
        raise HTTPException(status_code=400, detail="Invalid YouTube playlist URL: no list= parameter found")
    playlist_id = m.group(1)

    # Mix/Radio playlists (RD prefix) only work when seeded with the original watch URL  - 
    # YouTube refuses the bare /playlist?list=RD... form. Pass the URL as-is in that case.
    # Personalised playlists keep their original URL too, music.youtube.com host and all,
    # because rewriting them to www.youtube.com is one more way to lose the account context.
    personalised = is_personalised_youtube_playlist(url, playlist_id)
    if playlist_id.startswith("RD") or personalised:
        ytdlp_url = url
    else:
        ytdlp_url = f"https://www.youtube.com/playlist?list={playlist_id}"

    # An account-personalised playlist has no meaningful anonymous answer: YouTube
    # will happily hand back somebody else's recommendations with a straight face.
    # Refuse to guess rather than quietly importing a stranger's taste.
    if personalised and not resolve_cookie_file(user_id, allow_global_fallback=False):
        raise HTTPException(
            status_code=401,
            detail=(
                "This is a personalised YouTube Music playlist and needs your YouTube "
                "cookies to enumerate. Add them in Settings, then refresh."
            ),
        )

    info_cmd = [
        "yt-dlp",
        *_ytdlp_base_args(user_id=user_id, require_cookies=personalised),
        "--dump-json",
        "--flat-playlist",
        "--no-warnings",
        ytdlp_url
    ]

    result, timed_out = run_ytdlp_with_retries(
        info_cmd,
        TIMEOUT_YTDLP_PLAYLIST,
        # Never drop cookies and retry anonymously for a personalised playlist.
        # A cookieless retry "succeeds", which is the whole problem: we would
        # enqueue generic recommendations and mark them as the user's playlist.
        allow_cookie_fallback=not personalised,
        operation=f"YouTube playlist metadata lookup for {playlist_id}",
    )
    if timed_out:
        raise HTTPException(status_code=504, detail="Timeout fetching YouTube playlist")

    if result is None or result.returncode != 0:
        # A bad/missing/private playlist is the caller's mistake (404), not an
        # upstream gateway failure (502). yt-dlp tells us which in stderr: a
        # dud or malformed list id makes YouTube's API answer "400 Bad
        # Request", a deleted/private one says so outright. Anything else
        # (timeouts, transient network) stays a 502.
        stderr = result.stderr if result is not None else ""
        stderr_lc = stderr.lower()
        # Personalised playlists are the one case where "private" and friends
        # mean "your session was not accepted", not "this playlist is gone".
        # Say so plainly instead of sending the user off to check a URL that
        # is perfectly fine.
        if personalised:
            raise HTTPException(
                status_code=401,
                detail=(
                    "YouTube would not enumerate this personalised playlist with your "
                    "cookies. They may have expired or belong to a different account; "
                    "re-export them in Settings. Nothing has been queued or changed."
                ),
            )
        client_error_signs = (
            "does not exist", "unavailable", "private", "has been removed",
            "this playlist does not exist or is private",
            "http error 400", "bad request",
            "not a valid url", "incomplete youtube id",
        )
        if (
            classify_ytdlp_failure(stderr) == "missing"
            or any(s in stderr_lc for s in client_error_signs)
        ):
            raise HTTPException(status_code=404, detail="YouTube playlist not found (it may have been deleted, made private, or the URL is wrong)")
        raise HTTPException(status_code=502, detail="Failed to fetch YouTube playlist")

    tracks = []
    original_video_ids = []
    items = []
    playlist_name = "YouTube Playlist"

    for line in result.stdout.strip().split('\n'):
        if not line:
            continue
        try:
            data = json.loads(line)
            # First entry often has playlist title
            if data.get("playlist_title") and playlist_name == "YouTube Playlist":
                playlist_name = data["playlist_title"]

            if data.get("id"):
                title = data.get("title", "Unknown")
                channel = data.get("channel", data.get("uploader", "Unknown"))
                artist, clean_title_val = extract_artist_title(title, channel)
                tracks.append((artist, clean_title_val))
                original_video_ids.append(data["id"])
                # Flat entries carry the video's length in seconds, when YouTube
                # bothers to say; a missing one is just None.
                items.append(length_item(artist, clean_title_val, positive_seconds(data.get("duration"))))
        except json.JSONDecodeError:
            continue

    if not tracks:
        raise HTTPException(status_code=422, detail="No tracks found in YouTube playlist")

    return with_details(PlaylistRead(tracks, playlist_name, None, original_video_ids), items)


def _name_album(playlist_id: str) -> dict:
    """Read a YouTube Music OLAK5uy_ album playlist's title and credited artist.

    The playlist title is the album name on these auto-generated lists. The
    artist comes from the first entry's uploader, which on an album playlist is
    the artist's (usually "- Topic") channel rather than a random uploader.
    """
    artist, album = None, None
    try:
        cmd = [
            "yt-dlp",
            *_ytdlp_base_args(),
            "--dump-single-json",
            "--flat-playlist",
            "--no-warnings",
            f"https://music.youtube.com/playlist?list={playlist_id}",
        ]
        result, timed_out = run_ytdlp_with_retries(
            cmd,
            TIMEOUT_YTDLP_PLAYLIST,
            operation=f"YouTube album metadata lookup for {playlist_id}",
        )
        if not timed_out and result is not None and result.returncode == 0:
            data = json.loads(result.stdout)
            album = (data.get("title") or "").strip() or None
            entries = data.get("entries") or []
            if entries:
                first = entries[0] or {}
                artist = (first.get("uploader") or first.get("channel") or "").strip() or None
            # "Album - Topic" channels are YouTube's own plumbing, not a credit.
            if artist:
                artist = re.sub(r'\s*-\s*Topic$', '', artist).strip() or None
    except Exception as exc:
        print(f"YouTube album lookup failed for {playlist_id}: {exc}")

    return {"id": playlist_id, "artist": artist, "album": album}


def _parse_album(url: str) -> dict | None:
    found = _ALBUM_RE.match(url)
    return _name_album(found.group(1)) if found else None


PLATFORMS = (
    Platform("youtube", match_playlist=_match_playlist, read_playlist=_read_playlist, parse_album=_parse_album),
)
