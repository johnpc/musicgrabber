"""
MusicGrabber - ListenBrainz playlists

Two platforms. A playlist link (by UUID) reads like any other playlist. A user
link, or a bare username, stands for every "Created for You" playlist that
user has, so it is expanded into one watched playlist each when added; it is
never read as a playlist itself.
"""

import re

import httpx
from fastapi import HTTPException

from core.constants import LISTENBRAINZ_API_URL, TIMEOUT_LISTENBRAINZ, TIMEOUT_LISTENBRAINZ_PLAYLIST
from platforms.base import Platform, PlaylistRead, length_item, read_lengths, with_details
from toolkit.scoring import positive_seconds

_UUID_RE = re.compile(r'([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})', re.IGNORECASE)
_PLAYLIST_RE = re.compile(r'https?://listenbrainz\.org/playlist/([0-9a-f-]{36})', re.IGNORECASE)
_USER_RE = re.compile(r'https?://listenbrainz\.org/user/([a-zA-Z0-9_-]+)', re.IGNORECASE)
# A bare username: no protocol, no dots, just alphanumerics, underscores and hyphens.
_BARE_USERNAME_RE = re.compile(r'^[a-zA-Z0-9_-]+$')


def _parse_listenbrainz_jspf_tracks(jspf_playlist: dict, items: list | None = None) -> list[tuple[str, str]]:
    """Extract (artist, title) pairs from a JSPF playlist dict.

    JSPF uses 'creator' for artist and 'title' for track name. Tracks with
    either field missing are skipped -- a song with no name is no song at all.
    Pass a list as *items* to have each kept track's length (JSPF `duration`,
    in milliseconds) appended to it, aligned with the pairs returned.
    """
    tracks = []
    for track in jspf_playlist.get("track", []):
        artist = (track.get("creator") or "").strip()
        title = (track.get("title") or "").strip()
        if artist and title:
            tracks.append((artist, title))
            if items is not None:
                items.append(length_item(artist, title, positive_seconds(track.get("duration"), scale=1000)))
    return tracks


def fetch_listenbrainz_createdfor(username: str) -> list[dict]:
    """Fetch all 'Created for You' playlists for a ListenBrainz user.

    Returns a list of dicts, each with:
        playlist_url  -- stable JSPF URL for the individual playlist
        playlist_uuid -- UUID extracted from the URL
        name          -- playlist title from LB
        tracks        -- list of (artist, title) tuples
        track_seconds -- track lengths in seconds, aligned with tracks

    Raises HTTPException on error.
    """
    url = f"{LISTENBRAINZ_API_URL}/1/user/{username}/playlists/createdfor"
    try:
        with httpx.Client(timeout=TIMEOUT_LISTENBRAINZ) as client:
            resp = client.get(url, headers={"Accept": "application/json"})
            if resp.status_code == 404:
                raise HTTPException(status_code=404, detail=f"ListenBrainz user '{username}' not found")
            resp.raise_for_status()
    except HTTPException:
        raise
    except httpx.RequestError as e:
        raise HTTPException(status_code=502, detail=f"Failed to connect to ListenBrainz: {e}")
    except httpx.HTTPStatusError as e:
        raise HTTPException(status_code=502, detail=f"ListenBrainz API error: {e.response.status_code}")

    data = resp.json()
    raw_playlists = data.get("playlists", [])

    if not raw_playlists:
        raise HTTPException(
            status_code=422,
            detail=f"No 'Created for You' playlists found for '{username}'. "
                   "ListenBrainz generates these weekly  -  check back after your account has some listening history."
        )

    results = []
    for entry in raw_playlists:
        playlist = entry.get("playlist", {})
        name = playlist.get("title", "ListenBrainz Playlist").strip()
        # The identifier is a URL like https://listenbrainz.org/playlist/UUID/
        identifier = playlist.get("identifier", "")
        uuid_match = re.search(r'([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})', identifier, re.IGNORECASE)
        if not uuid_match:
            print(f"ListenBrainz: skipping playlist '{name}'  -  no UUID in identifier '{identifier}'")
            continue
        playlist_uuid = uuid_match.group(1)
        # Store the canonical per-playlist URL (without trailing slash for consistency)
        playlist_url = f"https://listenbrainz.org/playlist/{playlist_uuid}"
        # The listing endpoint always returns track:[]; tracks only exist on the
        # per-playlist JSPF endpoint, so we have to fetch each one individually.
        try:
            read = _fetch_listenbrainz_playlist(playlist_uuid)
        except HTTPException as e:
            print(f"ListenBrainz: skipping playlist '{name}' ({playlist_uuid}): {e.detail}")
            continue
        results.append({
            "playlist_url": playlist_url,
            "playlist_uuid": playlist_uuid,
            "name": name,
            "tracks": read.tracks,
            "track_seconds": read_lengths(read),
        })

    return results


def _fetch_listenbrainz_playlist(playlist_uuid: str) -> PlaylistRead:
    """Fetch a single ListenBrainz playlist by UUID via the JSPF API."""
    url = f"{LISTENBRAINZ_API_URL}/1/playlist/{playlist_uuid}"
    try:
        with httpx.Client(timeout=TIMEOUT_LISTENBRAINZ_PLAYLIST) as client:
            resp = client.get(url, headers={"Accept": "application/json"})
            if resp.status_code == 404:
                raise HTTPException(status_code=404, detail="ListenBrainz playlist not found (may have been rotated)")
            resp.raise_for_status()
    except HTTPException:
        raise
    except httpx.RequestError as e:
        raise HTTPException(status_code=502, detail=f"Failed to connect to ListenBrainz: {e}")
    except httpx.HTTPStatusError as e:
        raise HTTPException(status_code=502, detail=f"ListenBrainz API error: {e.response.status_code}")

    data = resp.json()
    playlist = data.get("playlist", {})
    name = playlist.get("title", "ListenBrainz Playlist").strip()
    items = []
    tracks = _parse_listenbrainz_jspf_tracks(playlist, items)

    if not tracks:
        raise HTTPException(status_code=422, detail="No tracks found in ListenBrainz playlist")

    print(f"Fetched {len(tracks)} tracks from ListenBrainz playlist '{name}'")
    return with_details(PlaylistRead(tracks, name, None, [None] * len(tracks)), items)


def _match_playlist(url: str) -> str | None:
    found = _PLAYLIST_RE.match(url)
    return found.group(1) if found else None


def _read_playlist(url: str, user_id: str | None) -> PlaylistRead:
    found = _UUID_RE.search(url)
    if not found:
        raise HTTPException(status_code=400, detail="Invalid ListenBrainz playlist URL: no UUID found")
    return _fetch_listenbrainz_playlist(found.group(1))


def _match_user(url: str) -> str | None:
    found = _USER_RE.match(url)
    if found:
        return found.group(1)
    if _BARE_USERNAME_RE.match(url) and "." not in url:
        return url
    return None


def _read_user(url: str, user_id: str | None) -> PlaylistRead:
    # Username URLs are handled at the add-watched level (fan-out to multiple playlists).
    # If we ever reach here at refresh time something has gone wrong.
    raise HTTPException(
        status_code=400,
        detail="ListenBrainz user URLs are only valid when adding a watched playlist. Individual playlist URLs are stored for refresh."
    )


PLATFORMS = (
    Platform("listenbrainz", match_playlist=_match_playlist, read_playlist=_read_playlist),
    Platform("listenbrainz_user", match_playlist=_match_user, read_playlist=_read_user,
             expand=fetch_listenbrainz_createdfor),
)
