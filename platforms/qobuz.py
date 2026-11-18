"""
MusicGrabber - Qobuz playlists and albums

Read from the pages anyone can open without a Qobuz account. Measured on
2026-11-03:

- A store playlist page (www.qobuz.com/gb-en/playlists/<id>) names the playlist
  in JSON-LD and shows its first 50 tracks, but only for playlists Qobuz
  features. A listener's own public playlist redirects to the playlists index.
- The page's own "more" button reads /v4/ajax/playlist/load-tracks, 50 tracks at
  a time, for any public playlist, featured or not, so every track comes from
  there. It answers offset 0 with a 500 (PHP's empty("0") being true) and reads
  "00" as the zero it is; past the end, or for a playlist that is not there, it
  answers 200 with nothing at all.
- A listener's playlist is named only on its share page (open.qobuz.com), which
  is drawn by script, so that name is read in SeleniumBase by qobuzpage.py:
  about five seconds. If the browser cannot oblige, the playlist is filed
  under its id and the tracks come in regardless.
- An album page names its album in JSON-LD: Product.name is the plain title
  ("Abbey Road"; the heading adds "(Super Deluxe Edition)", which no MusicBrainz
  release group is called) and brand.name is the artist.

Supports:
  https://www.qobuz.com/gb-en/playlists/indie-rock-newcomers/2519871
  https://www.qobuz.com/gb-en/playlists/2519871
  https://open.qobuz.com/playlist/3477630          (play.qobuz.com too)
  https://www.qobuz.com/gb-en/album/abbey-road-the-beatles/trrcz9pvaaz6b
  https://open.qobuz.com/album/trrcz9pvaaz6b       (play.qobuz.com too)

Share links carry no store, so they are read from the UK one.
"""

import html
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

import httpx
from fastapi import HTTPException

from core.constants import TIMEOUT_HTTP_REQUEST, TIMEOUT_QOBUZ_BROWSER
from platforms.base import Platform, PlaylistRead

_PAGE_SCRIPT = (Path(__file__).parent / "qobuzpage.py").resolve()
_SITE = "https://www.qobuz.com"
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/140.0 Safari/537.36"
    ),
    "Accept-Language": "en-GB,en;q=0.9",
}
_DEFAULT_STORE = "gb-en"
# What the store's own "more" button asks for; it answers a larger page with a 500.
_PAGE_SIZE = 50
# 5,000 tracks: past anything Qobuz holds, in case it ever stops saying when to stop.
_MAX_PAGES = 100
_TRACK_START = 'class="track track--playlist"'

_STORE_PLAYLIST_RE = re.compile(
    r'^https?://(?:www\.)?qobuz\.com/([a-z]{2}-[a-z]{2})/playlists/(?:[^/?#]+/)?(\d+)/?(?:[?#].*)?$',
    re.IGNORECASE,
)
_SHARE_PLAYLIST_RE = re.compile(
    r'^https?://(?:open|play)\.qobuz\.com/playlist/(\d+)/?(?:[?#].*)?$', re.IGNORECASE,
)
_STORE_ALBUM_RE = re.compile(
    r'^https?://(?:www\.)?qobuz\.com/([a-z]{2}-[a-z]{2})/album/[^/?#]+/([a-z0-9]+)/?(?:[?#].*)?$',
    re.IGNORECASE,
)
_SHARE_ALBUM_RE = re.compile(
    r'^https?://(?:open|play)\.qobuz\.com/album/([a-z0-9]+)/?(?:[?#].*)?$', re.IGNORECASE,
)


def _store_and_id(url: str, store_re: re.Pattern, share_re: re.Pattern) -> tuple[str, str] | None:
    found = store_re.match(url)
    if found:
        return found.group(1).lower(), found.group(2)
    found = share_re.match(url)
    return (_DEFAULT_STORE, found.group(1)) if found else None


def _get(url: str, **params) -> httpx.Response:
    return httpx.get(url, params=params or None, headers=_HEADERS,
                     timeout=TIMEOUT_HTTP_REQUEST, follow_redirects=True)


def _text(fragment: str) -> str:
    return re.sub(r'\s+', ' ', html.unescape(re.sub(r'<[^>]+>', '', fragment))).strip()


def _json_ld(page: str, kind: str) -> dict | None:
    for block in re.findall(r'<script type="application/ld\+json">(.*?)</script>', page, re.DOTALL):
        try:
            data = json.loads(block)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and data.get("@type") == kind:
            return data
    return None


def _page_tracks(fragment: str) -> tuple[list[tuple[str, str]], int]:
    """(artist, title) for each track in a page of the store's markup, and how
    many track rows the page held, readable or not, so paging knows when to stop."""
    rows = fragment.split(_TRACK_START)[1:]
    tracks = []
    for row in rows:
        artist = re.search(r'track__item--artist" title="([^"]*)"', row)
        title = re.search(r'track__item--name" title="([^"]*)"', row)
        if artist and title:
            tracks.append((_text(artist.group(1)), _text(title.group(1))))
    return tracks, len(rows)


def fetch_playlist_tracks(playlist_id: str, store: str) -> tuple[list[tuple[str, str]], str | None]:
    """Every track of a public playlist, 50 at a time, and a warning if Qobuz stopped short."""
    tracks: list[tuple[str, str]] = []
    rows_seen = 0
    for page in range(_MAX_PAGES):
        # "00", not "0": the endpoint falls over on a bare zero (see the module docstring).
        offset = "00" if page == 0 else str(page * _PAGE_SIZE)
        try:
            resp = _get(f"{_SITE}/v4/ajax/playlist/load-tracks", playlistId=playlist_id,
                        offset=offset, limit=_PAGE_SIZE, store=store)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            if not tracks:
                raise HTTPException(status_code=502, detail=f"Qobuz did not answer for that playlist: {exc}")
            return tracks, f"Qobuz stopped answering after {len(tracks)} tracks, so the rest are missing."
        found, rows = _page_tracks(resp.text)
        tracks.extend(found)
        rows_seen += rows
        if rows < _PAGE_SIZE:
            break
    if not rows_seen:
        raise HTTPException(status_code=404,
                            detail="Qobuz has no public playlist at that link. It may be private, or deleted.")
    if not tracks:
        raise HTTPException(status_code=422,
                            detail="Qobuz sent the playlist, but in a shape MusicGrabber could not read.")
    return tracks, None


def _share_page_name(playlist_id: str) -> str | None:
    """A listener's playlist's name, from its share page in a browser."""
    # SeleniumBase writes locks and diagnostics relative to its cwd, so it gets
    # private scratch space, and the page lands there too rather than on stdout.
    with tempfile.TemporaryDirectory(prefix="mg-qobuz-") as work_dir:
        out = Path(work_dir) / "playlist.html"
        env = {**os.environ, "QOBUZ_URL": f"https://open.qobuz.com/playlist/{playlist_id}", "QOBUZ_OUT": str(out)}
        result = subprocess.run(
            ["python3", str(_PAGE_SCRIPT)],
            capture_output=True, text=True, env=env, cwd=work_dir, timeout=TIMEOUT_QOBUZ_BROWSER,
        )
        if not out.exists():
            print(f"[Qobuz] share page did not load: {(result.stdout or result.stderr or 'no answer')[-200:]}")
            return None
        page = out.read_text(encoding="utf-8", errors="ignore")
    found = re.search(r'<h1[^>]*\bheading__title\b[^>]*>(.*?)</h1>', page, re.DOTALL)
    return (_text(found.group(1)) or None) if found else None


def playlist_name(playlist_id: str, store: str) -> str | None:
    """The playlist's name: its store page if Qobuz features it, else its share page."""
    try:
        data = _json_ld(_get(f"{_SITE}/{store}/playlists/{playlist_id}").text, "MusicPlaylist")
        if data and data.get("name"):
            return _text(data["name"])
    except httpx.HTTPError:
        pass
    try:
        return _share_page_name(playlist_id)
    except Exception as exc:
        print(f"[Qobuz] could not read the name of playlist {playlist_id}: {exc}")
        return None


def _match_playlist(url: str) -> str | None:
    found = _store_and_id(url, _STORE_PLAYLIST_RE, _SHARE_PLAYLIST_RE)
    return found[1] if found else None


def _read_playlist(url: str, user_id: str | None) -> PlaylistRead:
    found = _store_and_id(url, _STORE_PLAYLIST_RE, _SHARE_PLAYLIST_RE)
    if not found:
        raise HTTPException(status_code=400, detail="Not a Qobuz playlist link")
    store, playlist_id = found
    print(f"[Qobuz] Fetching playlist {playlist_id} from the {store} store")
    # Tracks first: a dead link should fail before the browser is started.
    tracks, warning = fetch_playlist_tracks(playlist_id, store)
    partial = bool(warning)
    name = playlist_name(playlist_id, store)
    if not name:
        name = f"Qobuz playlist {playlist_id}"
        missing_name = f"Qobuz would not say what this playlist is called, so it is filed as '{name}'."
        warning = f"{warning} {missing_name}" if warning else missing_name
    print(f"[Qobuz] Found {len(tracks)} tracks in '{name}'")
    return PlaylistRead(tracks, name, warning, [None] * len(tracks), partial=partial)


def _parse_album(url: str) -> dict | None:
    found = _store_and_id(url, _STORE_ALBUM_RE, _SHARE_ALBUM_RE)
    if not found:
        return None
    store, album_id = found
    artist, album = None, None
    try:
        # Any slug will do: the store redirects to the album's proper one.
        data = _json_ld(_get(f"{_SITE}/{store}/album/-/{album_id}").text, "Product") or {}
        album = _text(data.get("name") or "") or None
        artist = _text((data.get("brand") or {}).get("name") or "") or None
    except Exception as exc:
        print(f"[Qobuz] album lookup failed for {album_id}: {exc}")
    return {"id": album_id, "artist": artist, "album": album}


PLATFORMS = (
    Platform("qobuz", match_playlist=_match_playlist, read_playlist=_read_playlist, parse_album=_parse_album),
)
