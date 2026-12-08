"""
MusicGrabber - Deezer playlists

Read from Deezer's public API, no account needed. Measured on 2026-12-08
against a public 706-track playlist:

- /playlist/<id> names the playlist but embeds only its first 400 tracks, with
  no link to the rest.
- /playlist/<id>/tracks pages through all of them with index and limit, in the
  same order as the embedded list, and says `next` until the last page. It
  happily serves 500 at a time.
- An unknown or private playlist answers 200 with error code 800, "no data".

So the name comes from the first, every track from the second, from the top.
Deezer's own playability does not matter: the tracks are names to search for,
and the existing download sources find the audio.

One-off imports only, for now: a Deezer playlist cannot be watched yet.

Supports:
  https://www.deezer.com/playlist/908622995
  https://www.deezer.com/en/playlist/908622995     (any locale)
  https://link.deezer.com/s/...                    (the app's share links, and
  https://deezer.page.link/...                      the older ones, followed to
                                                    the playlist they point at)
"""

import re

import httpx
from fastapi import HTTPException

from core.constants import TIMEOUT_DEEZER
from platforms.base import Platform, PlaylistRead, length_item, with_details
from toolkit import deezer as deezer_api
from toolkit.scoring import positive_seconds

_PAGE_SIZE = 500
# 10,000 tracks, Deezer's own ceiling for a playlist, in case `next` never stops.
_MAX_PAGES = 20
_NO_DATA = 800

_PLAYLIST_RE = re.compile(
    r'^https?://(?:www\.)?deezer\.com/(?:[a-z]{2}(?:-[a-z]{2})?/)?playlist/(\d+)/?(?:[?#].*)?$',
    re.IGNORECASE,
)
_SHORT_RE = re.compile(
    r'^https?://(?:link\.deezer\.com/s/|deezer\.page\.link/)[A-Za-z0-9_-]+/?(?:[?#].*)?$',
    re.IGNORECASE,
)


def _resolve_short_link(url: str) -> str | None:
    """The playlist id a share link redirects to, or None if it points elsewhere."""
    try:
        resp = httpx.get(url, timeout=TIMEOUT_DEEZER, follow_redirects=True)
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Deezer did not answer for that share link: {exc}")
    found = _PLAYLIST_RE.match(str(resp.url))
    return found.group(1) if found else None


def _playlist_id(url: str) -> str:
    found = _PLAYLIST_RE.match(url)
    if found:
        return found.group(1)
    if _SHORT_RE.match(url):
        playlist_id = _resolve_short_link(url)
        if playlist_id:
            return playlist_id
        raise HTTPException(status_code=400, detail="That Deezer link is not a playlist.")
    raise HTTPException(status_code=400, detail="Not a Deezer playlist link")


def _ask(path: str, params: dict | None = None) -> dict:
    """One Deezer call, with "no data" turned into the 404 it really is."""
    try:
        return deezer_api.get(path, params)
    except deezer_api.DeezerError as exc:
        if exc.code == _NO_DATA:
            raise HTTPException(
                status_code=404,
                detail="Deezer has no public playlist at that link. It may be private, or deleted.",
            )
        raise HTTPException(status_code=502, detail=f"Deezer would not hand over that playlist: {exc}")
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Deezer did not answer for that playlist: {exc}")


def _track(item: dict) -> tuple[str, str, dict] | None:
    artist = ((item.get("artist") or {}).get("name") or "").strip()
    title = (item.get("title") or "").strip()
    if not (artist and title):
        return None
    detail = length_item(artist, title, positive_seconds(item.get("duration")))
    if isinstance(item.get("explicit_lyrics"), bool):
        detail["explicit"] = item["explicit_lyrics"]
    return artist, title, detail


def fetch_playlist_tracks(playlist_id: str) -> tuple[list[tuple[str, str]], list[dict], str | None]:
    """Every track in order, its details, and a warning if Deezer stopped short."""
    tracks: list[tuple[str, str]] = []
    details: list[dict] = []
    for page in range(_MAX_PAGES):
        try:
            body = _ask(f"/playlist/{playlist_id}/tracks", {"index": page * _PAGE_SIZE, "limit": _PAGE_SIZE})
        except HTTPException as exc:
            if not tracks:
                raise
            return tracks, details, (
                f"Deezer stopped answering after {len(tracks)} tracks ({exc.detail}), so the rest are missing."
            )
        for item in body.get("data") or []:
            found = _track(item)
            if found:
                tracks.append(found[:2])
                details.append(found[2])
        if not body.get("next"):
            break
    if not tracks:
        raise HTTPException(status_code=404, detail="That Deezer playlist is empty.")
    return tracks, details, None


def _match_playlist(url: str) -> str | None:
    found = _PLAYLIST_RE.match(url)
    if found:
        return found.group(1)
    # A share link names nothing until followed, so it is filed as itself.
    return url if _SHORT_RE.match(url) else None


def _read_playlist(url: str, user_id: str | None) -> PlaylistRead:
    playlist_id = _playlist_id(url)
    print(f"[Deezer] Fetching playlist {playlist_id}")
    # The name first: a dead link fails here, before any paging.
    name = (_ask(f"/playlist/{playlist_id}").get("title") or "").strip() or f"Deezer playlist {playlist_id}"
    tracks, details, warning = fetch_playlist_tracks(playlist_id)
    print(f"[Deezer] Found {len(tracks)} tracks in '{name}'")
    return with_details(
        PlaylistRead(tracks, name, warning, [None] * len(tracks), partial=bool(warning)),
        details,
    )


PLATFORMS = (
    Platform("deezer", match_playlist=_match_playlist, read_playlist=_read_playlist, watchable=False),
)
