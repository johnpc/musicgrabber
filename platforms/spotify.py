"""
MusicGrabber - Spotify Playlist Fetching

Scrapes Spotify embed pages and uses headless browser for large playlists.
Spotify killed their public API for playlist access, so we scrape the embed
page which has a predictable JSON-in-HTML structure. For playlists with >100
tracks, the embed is truncated and we fall back to Playwright.

Artist discographies use the browser to list releases and the album reader
to get their tracks. Liked songs require the user's sp_dc cookie.
"""

import json
import os
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
from fastapi import HTTPException

from core.constants import (
    TIMEOUT_SPOTIFY_BROWSER, SPOTIFY_BROWSER_STALL_SECONDS,
    SPOTIFY_BROWSER_MAX_SECONDS, SPOTIFY_BROWSER_SECONDS_PER_TRACK,
    SPOTIFY_BROWSER_BASE_OVERHEAD, SPOTIFY_BROWSER_DEADLINE_BUFFER,
    SPOTIFY_EMBED_MAX_ATTEMPTS, SPOTIFY_EMBED_RETRY_BACKOFF, TIMEOUT_HTTP_SPOTIFY,
)
from core.settings import get_setting, get_setting_int
from platforms.base import Platform, PlaylistRead, first_track_artist, read_scraped, with_details

_BROWSER_SCRIPT = Path(__file__).parent / "spotify_browser.py"


def _fetch_spotify_expected_total(spotify_id: str, spotify_type: str) -> int | None:
    """Best-effort fetch of reported track count from the public Spotify page."""
    url = f"https://open.spotify.com/{spotify_type}/{spotify_id}"
    try:
        with httpx.Client(timeout=15, follow_redirects=True) as client:
            response = client.get(
                url,
                # A browser gets an empty JS shell; a link-preview crawler gets the
                # server-rendered page, meta tags and track count included.
                headers={"User-Agent": "facebookexternalhit/1.1"},
            )
        if response.status_code != 200:
            return None

        html = response.text
        match = re.search(r'<meta\s+name="music:song_count"\s+content="(\d+)"', html)
        if match:
            return int(match.group(1))
        match = re.search(
            r'<meta\s+property="og:description"\s+content="[^"]*?(\d[\d,]*)\s+(?:items|songs)"',
            html,
            re.IGNORECASE,
        )
        if match:
            return int(match.group(1).replace(",", ""))
    except Exception:
        return None
    return None


def fetch_spotify_playlist_via_browser(
    spotify_id: str,
    spotify_type: str,
    expected_total: int | None = None,
    sp_dc: str | None = None,
    user_id: str | None = None,
) -> dict:
    """Fetch playlist/album tracks using a headless browser

    This method works without API credentials by loading the Spotify page
    and scrolling to load all tracks (Spotify lazy-loads them).

    Runs Playwright in a completely separate subprocess to avoid any
    interference from uvicorn's event loop.

    Returns dict with: tracks (list of "Artist - Title"), playlist_name, count
    """
    print(f"Fetching Spotify {spotify_type} via headless browser: {spotify_id}")

    configured_base_timeout = get_setting_int(
        "spotify_browser_timeout_seconds", TIMEOUT_SPOTIFY_BROWSER
    )
    configured_stall_seconds = get_setting_int(
        "spotify_browser_stall_seconds", SPOTIFY_BROWSER_STALL_SECONDS
    )
    configured_base_timeout = max(60, min(1800, configured_base_timeout))
    configured_stall_seconds = max(5, min(300, configured_stall_seconds))
    ceiling = max(configured_base_timeout, SPOTIFY_BROWSER_MAX_SECONDS)

    if not expected_total and spotify_type != "discography":
        # Best-effort; when it comes back None the browser reads the count from the DOM.
        expected_total = _fetch_spotify_expected_total(spotify_id, spotify_type)

    # Size the hard subprocess timeout. When we somehow know the count up front, use
    # it as a time guesstimate (a few hundred ms per track plus fixed overhead). When
    # we don't, give the browser a generous ceiling and trust it to stop itself once
    # it has reached the end of the list (it reads the count from the rendered DOM)
    # rather than capping at a tight 300s and timing out on a 5,000-track playlist.
    if expected_total and expected_total > 0:
        estimate = SPOTIFY_BROWSER_BASE_OVERHEAD + int(expected_total * SPOTIFY_BROWSER_SECONDS_PER_TRACK)
        timeout_seconds = max(configured_base_timeout, min(ceiling, estimate))
    else:
        timeout_seconds = ceiling

    env = {**os.environ, "SPOTIFY_TYPE": spotify_type, "SPOTIFY_ID": spotify_id}
    if spotify_type == "collection" and spotify_id == "tracks":
        env["SPOTIFY_IS_LIKED_SONGS"] = "1"
    if expected_total and expected_total > 0:
        env["SPOTIFY_EXPECTED_TOTAL"] = str(expected_total)
    env["SPOTIFY_BROWSER_STALL_SECONDS"] = str(configured_stall_seconds)
    # Tell the browser when we're going to pull the plug so it can bow out cleanly a
    # few seconds early and hand back partial results, instead of being hard-killed
    # (which loses everything and drops us back to the 100-track embed).
    env["SPOTIFY_BROWSER_DEADLINE_SECONDS"] = str(max(30, timeout_seconds - SPOTIFY_BROWSER_DEADLINE_BUFFER))
    # Pass the per-track estimate so the browser can size its own working budget from
    # the count it finds in the DOM (the count we can't see from out here).
    env["SPOTIFY_BROWSER_SECONDS_PER_TRACK"] = str(SPOTIFY_BROWSER_SECONDS_PER_TRACK)
    env["SPOTIFY_BROWSER_BASE_OVERHEAD"] = str(SPOTIFY_BROWSER_BASE_OVERHEAD)
    if sp_dc:
        env["SPOTIFY_SP_DC"] = sp_dc
    if user_id:
        env["SPOTIFY_USER_ID"] = user_id

    print(
        "Spotify browser limits: "
        f"timeout={timeout_seconds}s, stall={configured_stall_seconds}s "
        f"(expected_total={expected_total or 'unknown'})"
    )

    try:
        result = subprocess.run(
            ["python3", str(_BROWSER_SCRIPT)],
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            env=env,
        )
        print(f"Script return code: {result.returncode}")
        print(f"Script stdout: {result.stdout[:500] if result.stdout else 'empty'}")
        print(f"Script stderr: {result.stderr[:500] if result.stderr else 'empty'}")
    except subprocess.TimeoutExpired:
        raise HTTPException(
            status_code=504,
            detail=f"Timeout fetching Spotify {spotify_type} via browser"
        )

    if result.returncode != 0:
        error_msg = result.stderr or "Unknown error"
        raise HTTPException(
            status_code=502,
            detail=f"Failed to fetch Spotify {spotify_type} via browser: {error_msg}"
        )

    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        raise HTTPException(
            status_code=502,
            detail=f"Invalid response from browser subprocess: {result.stdout[:200]}"
        )

    if not data.get("success"):
        error = data.get("error", "Unknown error")
        # Browser script signals expired cookies with a specific sentinel
        if error == "spotify_cookies_expired":
            if sp_dc and user_id is not None:
                from core.settings import set_user_setting
                set_user_setting(user_id, "spotify_cookies_expired", "true")
            elif sp_dc:
                from core.settings import set_setting
                set_setting("spotify_cookies_expired", "true")
            raise HTTPException(status_code=401, detail="spotify_cookies_expired")
        raise HTTPException(
            status_code=502,
            detail=f"Failed to fetch Spotify {spotify_type} via browser: {error}"
        )

    if spotify_type == "discography":
        return data

    tracks = data["tracks"]
    playlist_name = data["playlist_name"]

    print(f"Successfully extracted {len(tracks)} tracks via browser")

    if not tracks:
        raise HTTPException(
            status_code=422,
            detail=f"Could not extract tracks from {spotify_type}. The page structure may have changed."
        )

    result = {
        "tracks": tracks,
        "playlist_name": playlist_name,
        "count": len(tracks),
    }
    items = data.get("items")
    if isinstance(items, list) and len(items) == len(tracks):
        result["items"] = items
    # The browser reports the count it read from the page; if we came up short, the
    # playlist is probably huge and ran out of scroll time. Flag it instead of silently
    # handing back a partial list.
    detected_total = data.get("expected_total")
    if detected_total and len(tracks) < detected_total:
        result["partial"] = True
        result["warning"] = (
            f"Spotify reports {detected_total} tracks but only {len(tracks)} were extracted. "
            "Very large playlists may need a higher spotify_browser_timeout_seconds."
        )
        print(f"Spotify browser extracted {len(tracks)}/{detected_total} tracks (partial)")
    return result


def _extract_sp_dc(cookies_text: str) -> str | None:
    """Extract the sp_dc session cookie value from a Netscape-format cookie string."""
    for raw_line in (cookies_text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) >= 7 and parts[5] == "sp_dc":
            return parts[6].strip()
    return None


def _flag_spotify_cookies_expired(user_id: str | None) -> None:
    """Mark Spotify cookies as expired in settings so the UI can warn the user."""
    from core.settings import set_setting, set_user_setting
    if user_id:
        set_user_setting(user_id, "spotify_cookies_expired", "true")
    else:
        set_setting("spotify_cookies_expired", "true")


def embed_item(track: dict, artist: str, title: str) -> dict:
    """What one embed trackList entry says besides its name.

    The embed gives a duration in milliseconds and the track's Spotify uri, which
    is what tells a radio edit from the album version and one release from another
    of the same song. It has no ISRC.
    """
    duration = track.get("duration")
    uri = track.get("uri") or ""
    found = re.fullmatch(r"spotify:track:([A-Za-z0-9]{22})", uri)
    return {
        "artist": artist,
        "title": title,
        "duration_seconds": round(duration / 1000, 3) if isinstance(duration, (int, float)) and duration > 0 else None,
        "spotify_id": found.group(1) if found else None,
        "explicit": track.get("isExplicit") if isinstance(track.get("isExplicit"), bool) else None,
    }


def _fetch_spotify_playlist_embed(url: str, sp_dc: str | None = None, user_id: str | None = None, quick: bool = False) -> dict:
    """Fetch Spotify playlist tracks via embed endpoint.
    This is the fast path that works for playlists with <100 tracks.

    sp_dc is the Spotify session cookie. When provided it enables access to
    private playlists. Without it only public playlists are accessible.

    The embed holds at most 100 tracks. Past that this goes on to the headless
    browser, which scrolls the whole playlist and takes about a minute for 200
    tracks; `quick` stops at the embed and marks the answer partial instead.
    """
    # Extract ID and type from URL
    playlist_match = re.match(r'https?://open\.spotify\.com/playlist/([a-zA-Z0-9]+)', url)
    album_match = re.match(r'https?://open\.spotify\.com/album/([a-zA-Z0-9]+)', url)

    if playlist_match:
        spotify_id = playlist_match.group(1)
        spotify_type = "playlist"
    elif album_match:
        spotify_id = album_match.group(1)
        spotify_type = "album"
    else:
        raise HTTPException(status_code=400, detail="Invalid Spotify URL. Expected playlist or album URL.")

    # Build headers and cookies for the request.
    # sp_dc is the session credential that unlocks private content.
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }
    cookies = {"sp_dc": sp_dc} if sp_dc else {}

    # Fetch the embed page. Spotify's public playlist API is gone, so we scrape the
    # embed HTML which includes a predictable JSON-in-HTML "title"/"subtitle" pattern.
    # If this breaks, inspect the embed HTML for renamed fields or a new data blob.
    # Spotify's embed edge has a habit of throwing the odd transient 502/503/504
    # (gateway timeouts under load) or dropping the connection. One blip
    # shouldn't sink the whole fetch, so we retry a few times with a short
    # linear backoff. 401/403/404 are NOT transient (private/missing playlist),
    # so a definitive answer breaks out of the loop and is handled below.
    embed_url = f"https://open.spotify.com/embed/{spotify_type}/{spotify_id}"
    response = None
    last_error = None
    for attempt in range(SPOTIFY_EMBED_MAX_ATTEMPTS):
        try:
            with httpx.Client(timeout=TIMEOUT_HTTP_SPOTIFY, follow_redirects=True, cookies=cookies) as client:
                response = client.get(embed_url, headers=headers)
        except httpx.RequestError as e:
            response = None
            last_error = e
        else:
            if response.status_code not in (502, 503, 504):
                break  # definitive answer (200/401/403/404/...), stop retrying
            last_error = httpx.HTTPStatusError(
                f"transient {response.status_code} from Spotify embed",
                request=response.request, response=response,
            )
        if attempt < SPOTIFY_EMBED_MAX_ATTEMPTS - 1:
            time.sleep(SPOTIFY_EMBED_RETRY_BACKOFF * (attempt + 1))

    try:
        if response is None:
            # Every attempt hit a connection-level error; surface the last one.
            raise HTTPException(status_code=502, detail=f"Failed to connect to Spotify: {last_error}")
        if response.status_code in (401, 403):
            # Embed refused. Could be a private playlist or stale cookies.
            # The headless browser handles both cases more gracefully
            # when sp_dc is available, so try that before giving up.
            if sp_dc:
                print(
                    f"Spotify embed returned {response.status_code} for "
                    f"{spotify_type} {spotify_id}, trying headless browser..."
                )
                try:
                    return fetch_spotify_playlist_via_browser(
                        spotify_id, spotify_type, sp_dc=sp_dc, user_id=user_id,
                    )
                except HTTPException as browser_exc:
                    if browser_exc.detail == "spotify_cookies_expired":
                        _flag_spotify_cookies_expired(user_id)
                    raise
            raise HTTPException(status_code=403, detail=f"{spotify_type.title()} not found or is private")
        response.raise_for_status()
    except HTTPException:
        raise
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 404:
            raise HTTPException(status_code=404, detail=f"{spotify_type.title()} not found or is private")
        raise HTTPException(status_code=502, detail=f"Failed to fetch {spotify_type}: {e}")
    except httpx.RequestError as e:
        raise HTTPException(status_code=502, detail=f"Failed to connect to Spotify: {e}")

    html_content = response.text
    expected_total = None
    playlist_name = f"Spotify {spotify_type.title()}"
    tracks = []
    items = []  # what the embed also says about each track, aligned with `tracks`

    # Primary: parse the __NEXT_DATA__ JSON blob Spotify embeds in the page.
    # Previously we scraped this with regexes, but Spotify added nested arrays
    # (e.g. "contentRatings":{"labels":[]}) which broke the non-greedy trackList
    # regex. Proper JSON parsing handles any nesting depth.
    next_data_match = re.search(
        r'<script id="__NEXT_DATA__" type="application/json">(.+?)</script>',
        html_content,
        re.DOTALL,
    )
    if next_data_match:
        try:
            next_data = json.loads(next_data_match.group(1))
            entity = next_data["props"]["pageProps"]["state"]["data"]["entity"]
            playlist_name = entity.get("title") or entity.get("name") or playlist_name
            for track in entity.get("trackList", []):
                raw_title = track.get("title", "").strip()
                raw_artist = track.get("subtitle", "").strip()
                entity_type = track.get("entityType", "track")
                if not raw_title:
                    continue
                # Subtitle separator is sometimes a non-breaking space; normalise it
                raw_artist = raw_artist.replace(" ", " ")
                if raw_artist.lower() == "music video" or entity_type == "music_video":
                    from core.utils import extract_artist_title
                    artist, title = extract_artist_title(raw_title, channel="")
                    if artist and title and artist.lower() not in ("unknown artist", ""):
                        tracks.append(f"{artist} - {title}")
                        items.append(embed_item(track, artist, title))
                    continue
                if raw_artist:
                    tracks.append(f"{raw_artist} - {raw_title}")
                    items.append(embed_item(track, raw_artist, raw_title))
        except (KeyError, TypeError, json.JSONDecodeError):
            tracks = []
            items = []

    # Fallback: old regex approach, kept in case Spotify ever drops __NEXT_DATA__
    if not tracks:
        print("Spotify __NEXT_DATA__ parse failed, falling back to regex scrape")
        tracklist_match = re.search(r'"trackList":\[(.+?)\](?=,"|\})', html_content, re.DOTALL)
        if tracklist_match:
            tracklist_content = tracklist_match.group(1)
            tl_titles = re.findall(r'"title":"([^"]*)"', tracklist_content)
            tl_subtitles = re.findall(r'"subtitle":"([^"]*)"', tracklist_content)
            tl_entity_types = re.findall(r'"entityType":"([^"]*)"', tracklist_content)
            for i, (raw_title, raw_artist) in enumerate(zip(tl_titles, tl_subtitles)):
                entity_type = tl_entity_types[i] if i < len(tl_entity_types) else "track"
                try:
                    raw_title = json.loads(f'"{raw_title}"')
                except (json.JSONDecodeError, UnicodeDecodeError):
                    pass
                try:
                    raw_artist = json.loads(f'"{raw_artist}"')
                except (json.JSONDecodeError, UnicodeDecodeError):
                    pass
                if not raw_title:
                    continue
                if raw_artist.lower() == "music video" or entity_type == "music_video":
                    from core.utils import extract_artist_title
                    artist, title = extract_artist_title(raw_title, channel="")
                    if artist and title and artist.lower() not in ("unknown artist", ""):
                        tracks.append(f"{artist} - {title}")
                    continue
                if raw_artist:
                    tracks.append(f"{raw_artist} - {raw_title}")

    if not tracks:
        # Embed parsed cleanly but yielded zero tracks. The browser path works
        # for public playlists without sp_dc, so always try it before declaring
        # the playlist empty. Private playlists still need sp_dc and will
        # surface the proper "cookies expired" error if they're missing.
        print(
            f"Spotify embed returned no tracks for {spotify_type} {spotify_id}, "
            "trying headless browser..."
        )
        try:
            return fetch_spotify_playlist_via_browser(
                spotify_id, spotify_type, expected_total=expected_total,
                sp_dc=sp_dc, user_id=user_id,
            )
        except HTTPException as browser_exc:
            if browser_exc.detail == "spotify_cookies_expired":
                _flag_spotify_cookies_expired(user_id)
            # If the browser also couldn't find any tracks, give the user the
            # original "page structure may have changed" message instead of
            # the browser-specific error  -  it's the more accurate diagnosis.
            if browser_exc.status_code == 422:
                raise HTTPException(
                    status_code=422,
                    detail=f"Could not extract tracks from {spotify_type}. It may be empty or Spotify's page structure may have changed."
                )
            raise

    # At the embed limit, ask the public page how many tracks there really are.
    # A Top 100 is all there in the embed; only a longer list needs the headless
    # browser, which takes a minute or two to scroll it.
    if len(tracks) >= 95:
        expected_total = _fetch_spotify_expected_total(spotify_id, spotify_type)
        if expected_total and len(tracks) >= expected_total:
            print(f"Spotify reports {expected_total} tracks and the embed has them all, no browser needed")
            result = {"tracks": tracks, "playlist_name": playlist_name, "count": len(tracks)}
            if items and len(items) == len(tracks):
                result["items"] = items
            return result

    # The browser path works for public playlists without sp_dc; only private
    # playlists actually need the cookie.
    if len(tracks) >= 95 and quick:
        return {
            "tracks": tracks,
            "playlist_name": playlist_name,
            "count": len(tracks),
            "partial": True,
            "warning": f"Quick read: the first {len(tracks)} tracks only; the playlist may have more.",
            **({"items": items} if items and len(items) == len(tracks) else {}),
        }

    if len(tracks) >= 95:
        print(
            f"Spotify embed returned {len(tracks)} tracks (at limit), trying headless browser"
            + (" with sp_dc..." if sp_dc else " without sp_dc...")
        )
        browser_error = None
        try:
            browser_result = fetch_spotify_playlist_via_browser(
                spotify_id, spotify_type, expected_total=expected_total, sp_dc=sp_dc,
                user_id=user_id,
            )
            if browser_result["count"] > len(tracks):
                print(f"Headless browser returned {browser_result['count']} tracks (embed had {len(tracks)})")
                if expected_total and browser_result["count"] < expected_total:
                    browser_result = dict(browser_result)
                    browser_result["partial"] = True
                    browser_result["warning"] = (
                        f"Spotify reports {expected_total} items, browser extracted {browser_result['count']}. "
                        "Some tracks may still be missing."
                    )
                return browser_result
            # Browser confirmed same count as embed - playlist is probably complete
            print(f"Headless browser confirmed {browser_result['count']} tracks, playlist looks complete")
        except HTTPException as e:
            browser_error = e.detail
            print(f"Headless browser failed ({e.detail}), using embed results")
        except Exception as e:
            browser_error = str(e)
            print(f"Headless browser error: {e}, using embed results")

        if browser_error:
            expected_note = f" (Spotify reports {expected_total})" if expected_total else ""
            return {
                "tracks": tracks,
                "playlist_name": playlist_name,
                "count": len(tracks),
                "partial": True,
                "warning": (
                    f"Only the first {len(tracks)} tracks were fetched{expected_note}. "
                    f"Headless browser failed: {browser_error}. "
                    "Check that shm_size: '2gb' is set in docker-compose.yml."
                ),
            }

    result = {
        "tracks": tracks,
        "playlist_name": playlist_name,
        "count": len(tracks)
    }
    if items and len(items) == len(tracks):
        result["items"] = items
    return result


_LIKES_RE = re.compile(r'https?://open\.spotify\.com/collection/tracks')
_PLAYLIST_RE = re.compile(r'https?://open\.spotify\.com/playlist/([a-zA-Z0-9]+)')
_ALBUM_LINK_RE = re.compile(r'https?://open\.spotify\.com/album/([a-zA-Z0-9]+)')
# Stricter than the playlist path's album match: the whole link must be an
# album page, so a mangled one is not confidently named as some record.
_ALBUM_PAGE_RE = re.compile(r'^https?://open\.spotify\.com/album/([A-Za-z0-9]+)(?:[/?#].*)?$')
_DISCOGRAPHY_RE = re.compile(
    r'https?://open\.spotify\.com/(?:intl-[a-z]{2}(?:-[a-z]{2})?/)?'
    r'artist/([A-Za-z0-9]{22})/discography/all/?(?:[?#].*)?$', re.IGNORECASE,
)


def _sp_dc_for(user_id: str | None) -> str | None:
    cookies_text = get_setting("spotify_cookies", "", user_id=user_id)
    return _extract_sp_dc(cookies_text) if cookies_text.strip() else None


def _match_likes(url: str) -> str | None:
    return "collection/tracks" if _LIKES_RE.match(url) else None


def _read_likes(url: str, user_id: str | None) -> PlaylistRead:
    sp_dc = _sp_dc_for(user_id)
    if not sp_dc:
        raise HTTPException(
            status_code=401,
            detail="Spotify liked songs requires an sp_dc cookie. Add your Spotify cookies in Settings."
        )
    return read_scraped(fetch_spotify_playlist_via_browser(
        "tracks", "collection", sp_dc=sp_dc, user_id=user_id
    ))


def _match_playlist(url: str) -> str | None:
    discography = _DISCOGRAPHY_RE.fullmatch(url)
    if discography:
        return f"artist/{discography.group(1)}/discography/all"
    found = _PLAYLIST_RE.match(url) or _ALBUM_LINK_RE.match(url)
    return found.group(1) if found else None


def _read_discography(artist_id: str, sp_dc: str | None, user_id: str | None) -> PlaylistRead:
    catalogue = fetch_spotify_playlist_via_browser(
        artist_id, "discography", sp_dc=sp_dc, user_id=user_id,
    )

    def read_release(release):
        try:
            return _fetch_spotify_playlist_embed(
                f"https://open.spotify.com/album/{release['id']}", sp_dc=sp_dc, user_id=user_id,
            )
        except HTTPException as exc:
            return exc

    releases = catalogue["releases"]
    warnings = []
    if catalogue["partial"]:
        warnings.append("Spotify returned only part of the discography.")
    incomplete = 0
    errors = []
    seen = set()
    tracks = []
    details = []
    # Keep release order whilst avoiding one round trip at a time.
    with ThreadPoolExecutor(max_workers=4) as pool:
        for release, result in zip(releases, pool.map(read_release, releases)):
            if isinstance(result, HTTPException):
                errors.append(result)
                incomplete += 1
                continue
            read = read_scraped(result)
            if read.partial or release["track_count"] > len(read.tracks):
                incomplete += 1
            items = getattr(read, "details", None) or [{} for _ in read.tracks]
            for (artist, title), item in zip(read.tracks, items):
                track_key = item.get("spotify_id") or (artist, title)
                if track_key in seen:
                    continue
                seen.add(track_key)
                details.append(item or {"artist": artist, "title": title})
                tracks.append((details[-1]["artist"], details[-1]["title"]))

    if not tracks:
        expired = next((e for e in errors if e.detail == "spotify_cookies_expired"), None)
        if expired:
            raise expired
        raise HTTPException(status_code=502, detail="Could not read any tracks from the Spotify discography.")
    if incomplete:
        warnings.append(f"Spotify did not return all tracks for {incomplete} of {len(releases)} releases.")
    return with_details(PlaylistRead(
        tracks, catalogue["playlist_name"], " ".join(warnings) or None,
        [None] * len(tracks), partial=bool(warnings),
    ), details)


def _read_playlist(url: str, user_id: str | None, *, quick: bool = False) -> PlaylistRead:
    sp_dc = _sp_dc_for(user_id)
    discography = _DISCOGRAPHY_RE.fullmatch(url)
    if discography:
        return _read_discography(discography.group(1), sp_dc, user_id)
    return read_scraped(_fetch_spotify_playlist_embed(url, sp_dc=sp_dc, user_id=user_id, quick=quick))


def _read_playlist_quick(url: str, user_id: str | None) -> PlaylistRead:
    return _read_playlist(url, user_id, quick=True)


def _parse_album(url: str) -> dict | None:
    found = _ALBUM_PAGE_RE.match(url)
    if not found:
        return None
    artist, album = None, None
    try:
        result = _fetch_spotify_playlist_embed(url)
        album = result.get("playlist_name") or None
        artist = first_track_artist(result.get("tracks") or [])
    except Exception as exc:
        print(f"Spotify album scrape failed for {url}: {exc}")
    return {"id": found.group(1), "artist": artist, "album": album}


PLATFORMS = (
    Platform("spotify_likes", match_playlist=_match_likes, read_playlist=_read_likes),
    Platform("spotify", match_playlist=_match_playlist, read_playlist=_read_playlist, parse_album=_parse_album,
             read_playlist_quick=_read_playlist_quick),
)
