"""
MusicGrabber - Amazon Music Playlist Fetching

Runs amazonpl.py as a subprocess (Playwright headless browser) to scrape
public Amazon Music playlist pages.  Amazon's pages are fully JS-rendered
so there's no fast HTML-only path like Spotify -- it's headless or nothing.
"""

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from fastapi import HTTPException

from core.constants import (
    AMAZON_ALBUM_TITLE_WAIT,
    TIMEOUT_AMAZON_ALBUM_BROWSER,
    TIMEOUT_AMAZON_BROWSER,
)
from platforms.base import Platform, PlaylistRead, read_scraped

_BROWSER_SCRIPT = Path(__file__).parent / "amazonpl.py"
_ALBUM_SCRIPT = (Path(__file__).parent / "amazonalbum.py").resolve()


def fetch_amazon_playlist(url: str) -> dict:
    """Scrape an Amazon Music playlist via headless browser.

    Runs amazonpl.py in a separate subprocess to keep Playwright's
    event loop away from uvicorn's.

    Returns dict with: tracks (list of "Artist - Title"), playlist_name, count
    """
    print(f"Fetching Amazon Music playlist via headless browser: {url}")

    env = {**os.environ, "AMAZON_URL": url}

    try:
        result = subprocess.run(
            ["python3", str(_BROWSER_SCRIPT)],
            capture_output=True,
            text=True,
            timeout=TIMEOUT_AMAZON_BROWSER,
            env=env,
        )
        print(f"Amazon script return code: {result.returncode}")
        if result.stdout:
            print(f"Amazon script stdout: {result.stdout[:500]}")
        if result.stderr:
            print(f"Amazon script stderr: {result.stderr[:500]}")
    except subprocess.TimeoutExpired:
        raise HTTPException(
            status_code=504,
            detail="Timeout fetching Amazon Music playlist; the page took too long to load"
        )

    if result.returncode != 0:
        error_msg = result.stderr or "Unknown error"
        raise HTTPException(
            status_code=502,
            detail=f"Failed to fetch Amazon Music playlist: {error_msg}"
        )

    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        raise HTTPException(
            status_code=502,
            detail=f"Invalid response from Amazon browser script: {result.stdout[:200]}"
        )

    if not data.get("success"):
        raise HTTPException(
            status_code=502,
            detail=f"Failed to scrape Amazon playlist: {data.get('error', 'Unknown error')}"
        )

    tracks = data["tracks"]
    playlist_name = data["playlist_name"]

    print(f"Successfully extracted {len(tracks)} tracks from Amazon playlist")

    if not tracks:
        raise HTTPException(
            status_code=422,
            detail=(
                "No tracks found in Amazon playlist. Amazon sometimes serves a page with "
                "nothing on it for a few minutes, so try again shortly; if it keeps "
                "happening, the page has changed. What it served: "
                f"{data.get('saw') or 'not recorded'}"
            ),
        )

    return {
        "tracks": tracks,
        "playlist_name": playlist_name,
        "count": len(tracks)
    }


def fetch_amazon_album_info(url: str) -> dict:
    """Name an Amazon Music album page: {"artist": ..., "album": ...}.

    Runs amazonalbum.py as a subprocess, same as the playlist path, but that
    script drives SeleniumBase rather than Playwright.  Album pages hand
    Playwright a shell of skeleton rows that never fill in; under undetected
    mode Amazon at least sets a document title naming the record, which is all
    the album pipeline wants.  See amazonalbum.py for the full story.

    Raises HTTPException on failure, so a dead ASIN surfaces as an honest
    error rather than a confidently wrong album.
    """
    print(f"Naming Amazon Music album via headless browser: {url}")

    env = {
        **os.environ,
        "AMAZON_ALBUM_URL": url,
        "AMAZON_ALBUM_TIMEOUT": str(AMAZON_ALBUM_TITLE_WAIT),
    }

    try:
        # SeleniumBase writes locks and diagnostics relative to its cwd. Keep
        # those in private scratch space, never beside root-owned application code.
        with tempfile.TemporaryDirectory(prefix="mg-amazon-album-") as work_dir:
            result = subprocess.run(
                ["python3", str(_ALBUM_SCRIPT)],
                capture_output=True,
                text=True,
                timeout=TIMEOUT_AMAZON_ALBUM_BROWSER,
                env=env,
                cwd=work_dir,
            )
    except subprocess.TimeoutExpired:
        raise HTTPException(
            status_code=504,
            detail="Timeout naming Amazon Music album; the page took too long to load",
        )

    if result.stderr:
        print(f"Amazon album script stderr: {result.stderr[:500]}")

    # SeleniumBase chatters on stdout, so take the last line that parses as the
    # JSON payload rather than assuming the script had the stream to itself.
    data = None
    for line in reversed((result.stdout or "").strip().splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            data = json.loads(line)
            break
        except json.JSONDecodeError:
            continue

    if data is None:
        raise HTTPException(
            status_code=502,
            detail=f"Invalid response from Amazon album script: {(result.stdout or '')[:200]}",
        )

    if not data.get("success"):
        raise HTTPException(
            status_code=502,
            detail=f"Failed to name Amazon album: {data.get('error', 'Unknown error')}",
        )

    print(f"Amazon album resolved: {data.get('artist')} - {data.get('album')}")
    return {"artist": data.get("artist"), "album": data.get("album")}


# Amazon Music's own storefronts, and nothing that merely starts "music.amazon.".
# These links are opened by this server's own browser, so `[a-z.]+` here once
# meant music.amazon.attacker.com was an Amazon link too.
_AMAZON_HOST = (
    r'music\.amazon\.(?:com|co\.uk|de|fr|it|es|nl|se|pl|ie|ca|com\.mx|com\.br|'
    r'in|co\.jp|com\.au|ae|sa|sg|com\.tr|eg|co\.za)'
)
# A user or curated playlist, on any regional storefront. No extractable id, so
# the full URL is what gets filed.
_PLAYLIST_RE = re.compile(rf'https?://{_AMAZON_HOST}/(user-playlists|playlists)/\S+')
# Albums are /albums/<ASIN> on any regional storefront. A playlist lives at
# /playlists/ or /user-playlists/ and must not be caught here.
_ALBUM_RE = re.compile(
    rf'^https?://{_AMAZON_HOST}/albums/([A-Z0-9]{{10}})(?:[/?#].*)?$',
    re.IGNORECASE,
)


def _match_playlist(url: str) -> str | None:
    return url if _PLAYLIST_RE.match(url) else None


def _read_playlist(url: str, user_id: str | None) -> PlaylistRead:
    return read_scraped(fetch_amazon_playlist(url))


def _parse_album(url: str) -> dict | None:
    """Name an Amazon album by driving SeleniumBase at its page title.

    The slowest album reader by some way, since it starts a real browser and
    waits out a consent dialog. Only an Amazon album link ever gets this far.
    """
    found = _ALBUM_RE.match(url)
    if not found:
        return None
    artist, album = None, None
    try:
        info = fetch_amazon_album_info(url)
        artist, album = info.get("artist"), info.get("album")
    except Exception as exc:
        print(f"Amazon album scrape failed for {url}: {exc}")
    return {"id": found.group(1).upper(), "artist": artist, "album": album}


PLATFORMS = (
    Platform("amazon", match_playlist=_match_playlist, read_playlist=_read_playlist, parse_album=_parse_album),
)
