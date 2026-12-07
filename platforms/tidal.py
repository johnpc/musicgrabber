"""
MusicGrabber - Tidal playlist fetching

Tidal's main web app is a client-side SPA with no useful SSR data. The embed
player (embed.tidal.com/playlists/UUID) server-renders its tracks as custom
<list-item> web components, which was lovely right up until Tidal capped it at
the first 50; a 204-track playlist came back as 50 and looked perfectly healthy.

So playlists now come from the public API at api.tidal.com, paginated properly,
using the token the embed's own JS bundle carries around with it. The embed
scrape stays on as a fallback, because 50 tracks beats nothing if the API sulks.
Album lookups still use the embed; they only want two names, and it still has those.
"""

import json
import re
import urllib.error
import urllib.parse
import urllib.request

from fastapi import HTTPException

from core.constants import (
    TIDAL_API_BASE,
    TIDAL_API_COUNTRY,
    TIDAL_API_PAGE_SIZE,
    TIDAL_API_TOKEN,
    TIMEOUT_HTTP_SPOTIFY,
)
from platforms.base import Platform, PlaylistRead, length_item, read_scraped
from toolkit.scoring import positive_seconds

_TIMEOUT = TIMEOUT_HTTP_SPOTIFY
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-GB,en;q=0.9",
}
_EMBED_URL = "https://embed.tidal.com/playlists/{uuid}"
_ALBUM_EMBED_URL = "https://embed.tidal.com/albums/{album_id}"
_EMBED_ORIGIN = "https://embed.tidal.com"

# The live API token, seeded from constants and swapped in place if Tidal ever
# rotates theirs and greets us with a 401. A plain rebind is atomic enough for
# our daemon threads; worst case two of them scrape the same token at once.
_api_token = TIDAL_API_TOKEN


class _ApiUnavailable(Exception):
    """The API path did not work out; fall back to scraping the embed."""


def fetch_tidal_album_info(album_id: str) -> dict:
    """Fetch just the artist and album title for a Tidal album, via the embed player.

    Only the two names, deliberately: this feeds the album-URL resolver, which
    hands them to MusicBrainz and takes the real tracklist from there. The album
    embed does render its tracks, but with empty artist slots (every track on an
    album shares the credit shown once at the top), so scraping them would give
    us a list of titles with nobody attached to them. Not worth the bother when
    MusicBrainz is about to supply a better tracklist anyway.

    Returns {"artist": str|None, "album": str|None}.
    """
    url = _ALBUM_EMBED_URL.format(album_id=album_id)
    print(f"[Tidal] Fetching album embed: {url}")
    html = _fetch_html(url)
    return {"artist": _extract_album_artist(html), "album": _extract_album_title(html)}


def _extract_album_title(html: str) -> str | None:
    # <h1 ...><a href="https://tidal.com/album/77640617" ...>Achtung Baby</a></h1>
    match = re.search(r'<h1[^>]*>\s*<a[^>]*>([^<]+)</a>', html)
    if match:
        return match.group(1).strip() or None

    # Older/alternative shape: <h1 class="media-album" title="Album: Achtung Baby">
    match = re.search(r'<h1[^>]+class="media-album"[^>]+title="Album:\s*([^"]+)"', html)
    return match.group(1).strip() if match else None


def _extract_album_artist(html: str) -> str | None:
    # <span class="media-artist" title="Artist: U2"><a ...>U2</a></span>
    match = re.search(r'class="media-artist"[^>]*title="Artist:\s*([^"]+)"', html)
    if match:
        return match.group(1).strip() or None

    match = re.search(r'class="media-artist"[^>]*>\s*(?:<a[^>]*>)?([^<]+)<', html)
    return match.group(1).strip() if match else None


def fetch_tidal_playlist(uuid: str) -> dict:
    """Fetch tracks from a Tidal playlist: API first, embed scrape as backup.

    Returns tracks (list of "Artist - Title"), playlist_name, count, and a
    warning when the returned tracklist may be incomplete.
    """
    warning = None
    items: list = []
    try:
        print(f"[Tidal] Fetching playlist {uuid} from the API")
        tracks, playlist_name, warning = _fetch_playlist_via_api(uuid, items=items)
    except _ApiUnavailable as exc:
        items = []  # the embed says nothing about lengths, and a half list is worse
        print(
            f"[Tidal] API unavailable ({exc}); falling back to the embed scrape, "
            f"which only ever shows the first 50 tracks"
        )
        html = _fetch_html(_EMBED_URL.format(uuid=uuid))
        playlist_name = _extract_playlist_name(html)
        tracks = _extract_tracks(html)
        warning = (
            "Tidal's API is unavailable. Its embed page only shows the first 50 tracks, "
            "so this playlist may be incomplete. Try again later for the full list."
        )

    if not tracks:
        raise HTTPException(
            status_code=422,
            detail=(
                "No tracks found in that Tidal playlist. "
                "It may be empty, private, or the embed structure has changed."
            ),
        )

    print(f"[Tidal] Found {len(tracks)} tracks from '{playlist_name}'")
    result = {"tracks": tracks, "playlist_name": playlist_name, "count": len(tracks)}
    if items:
        result["items"] = items
    if warning:
        result["warning"] = warning
        result["partial"] = True
    return result


def _fetch_playlist_via_api(uuid: str, items: list | None = None) -> tuple[list[str], str, str | None]:
    """Read a whole playlist from api.tidal.com, 100 tracks at a time.

    Pass a list as *items* to have each track's length (Tidal's `duration`, in
    seconds) appended to it, aligned with the tracks returned.
    """
    meta = _api_get(f"/playlists/{uuid}", {"countryCode": TIDAL_API_COUNTRY}, uuid)
    playlist_name = (meta.get("title") or "").strip() or "Tidal Playlist"
    expected = meta.get("numberOfTracks") or 0

    tracks: list[str] = []
    offset = 0
    while True:
        page = _api_get(
            f"/playlists/{uuid}/items",
            {
                "countryCode": TIDAL_API_COUNTRY,
                "offset": offset,
                "limit": TIDAL_API_PAGE_SIZE,
            },
            uuid,
        )
        page_items = page.get("items") or []
        if not page_items:
            break

        for wrapper in page_items:
            # Playlists can hold videos as well; we are only after the audio.
            if wrapper.get("type") != "track":
                continue
            item = wrapper.get("item") or {}
            artist = ((item.get("artist") or {}).get("name") or "").strip()
            title = _track_title(item)
            if artist and title:
                tracks.append(f"{artist} - {title}")
                if items is not None:
                    detail = length_item(artist, title, positive_seconds(item.get("duration")))
                    if isinstance(item.get("explicit"), bool):
                        detail["explicit"] = item["explicit"]
                    items.append(detail)

        offset += len(page_items)
        if offset >= (page.get("totalNumberOfItems") or 0):
            break

    # Silent truncation is the very bug we are fixing, so if the sums stop
    # adding up again we would rather hear about it in the logs.
    warning = None
    if expected and len(tracks) < expected:
        warning = (
            f"Tidal reports {expected} tracks but only {len(tracks)} could be read; "
            "some may be unavailable or missing artist/title."
        )
        print(f"[Tidal] {warning}")

    return tracks, playlist_name, warning


def _track_title(item: dict) -> str:
    """Rebuild the title exactly as the embed used to render it.

    The embed baked the version into its title slot ("Enter Sandman (Remastered
    2021)") while the API keeps the two apart. Watched playlists hash these
    strings, so drifting here would look like a pile of tracks leaving and an
    identical pile arriving. Some titles already carry their version inline, so
    take care not to say it twice.
    """
    title = (item.get("title") or "").strip()
    version = (item.get("version") or "").strip()
    if version and version.lower() not in title.lower():
        title = f"{title} ({version})"
    return title


def _api_get(path: str, params: dict, probe_uuid: str) -> dict:
    """GET from Tidal's public API, refreshing the token once on a 401.

    probe_uuid exists purely to give a token re-scrape an embed page to read:
    any real embed page carries the JS bundle, the bare embed root does not.
    """
    global _api_token

    url = f"{TIDAL_API_BASE}{path}?{urllib.parse.urlencode(params)}"
    for attempt in (1, 2):
        token = _api_token
        req = urllib.request.Request(url, headers={**_HEADERS, "X-Tidal-Token": token})
        try:
            with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:  # nosec B310 - http(s) only, and the matcher pinned the host
                return json.loads(resp.read().decode("utf-8", errors="ignore"))
        except urllib.error.HTTPError as exc:
            if exc.code == 401 and attempt == 1:
                fresh = _scrape_api_token(probe_uuid)
                if fresh and fresh != token:
                    print("[Tidal] API token had rotated; picked up the new one from the embed bundle")
                    _api_token = fresh
                    continue
            raise _ApiUnavailable(f"HTTP {exc.code} from {path}")
        except Exception as exc:
            raise _ApiUnavailable(f"{type(exc).__name__}: {exc}")

    raise _ApiUnavailable(f"401 from {path}, and no fresher token to try")


def _scrape_api_token(uuid: str) -> str | None:
    """Dig the current API token out of the embed player's JS bundle.

    Only ever called when our stored token earns a 401, so the happy path pays
    nothing for this bit of paranoia.
    """
    try:
        html = _fetch_html(_EMBED_URL.format(uuid=uuid))
        bundle = re.search(r'<script[^>]+src="(/embed-resources/js/[^"]+\.js)"', html)
        if not bundle:
            return None
        js = _fetch_html(_EMBED_ORIGIN + bundle.group(1))
        match = re.search(r'X-Tidal-Token"\s*,\s*"([A-Za-z0-9_-]+)"', js)
        return match.group(1) if match else None
    except Exception as exc:
        print(f"[Tidal] Could not re-scrape the API token: {exc}")
        return None


def _fetch_html(url: str) -> str:
    req = urllib.request.Request(url, headers=_HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:  # nosec B310 - http(s) only, and the matcher pinned the host
            return resp.read().decode("utf-8", errors="ignore")
    except urllib.error.HTTPError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Tidal embed returned HTTP {exc.code}. The playlist may be private or deleted.",
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Failed to fetch Tidal embed page: {exc}")


def _extract_playlist_name(html: str) -> str:
    # <h1 class="media-album" title="Album: Indie Party Hits">
    match = re.search(r'<h1[^>]+class="media-album"[^>]+title="Album:\s*([^"]+)"', html)
    if match:
        return match.group(1).strip()

    # Fallback: og:title or <title>
    og = re.search(r'property="og:title"\s+content="([^"]+)"', html)
    if og:
        return og.group(1).strip()

    return "Tidal Playlist"


def _extract_tracks(html: str) -> list[str]:
    # Each track is wrapped in a <list-item product-type="track"> block
    blocks = re.findall(
        r'<list-item[^>]*product-type="track"[^>]*>(.*?)</list-item>',
        html,
        re.DOTALL,
    )

    tracks = []
    for block in blocks:
        title_m = re.search(r'slot="title">([^<]+)<', block)
        # Artist may be a plain text node or wrapped in an <a> tag
        artist_m = re.search(r'slot="artist">(?:<[^>]+>)?([^<]+)<', block)
        if title_m and artist_m:
            title = title_m.group(1).strip()
            artist = artist_m.group(1).strip()
            if artist and title:
                tracks.append(f"{artist} - {title}")

    return tracks


# Monochrome lives here too: its playlist shares, and the older of its two
# album catalogues, are Tidal ids on Monochrome's own host, so the same embed
# reads them.

_UUID_RE = re.compile(r'([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})', re.IGNORECASE)
# Both tidal.com/browse/playlist/UUID and tidal.com/playlist/UUID.
_PLAYLIST_RE = re.compile(r'https?://tidal\.com/(?:browse/)?playlist/([0-9a-f-]{36})', re.IGNORECASE)
# Tidal albums, both tidal.com/album/<id> and tidal.com/browse/album/<id>,
# mirroring how the playlist path accepts both shapes.
_ALBUM_RE = re.compile(
    r'^https?://(?:www\.)?tidal\.com/(?:browse/)?album/(\d+)(?:[/?#].*)?$',
    re.IGNORECASE,
)
# Monochrome playlist shares are Tidal playlist UUIDs behind Monochrome's
# own host; monochrome.st may also spell them /playlist/t/UUID. Its tracks
# catalogue has no playlists, so there is no second kind to tell apart.
_MONOCHROME_PLAYLIST_RE = re.compile(
    r'https?://(?:www\.)?(?:monochrome\.tf|monochrome\.st|monochrome\.samidy\.com|indiachrome\.pages\.dev)/playlist/(?:t/|t:)?([0-9a-f-]{36})(?:[/?#].*)?$',
    re.IGNORECASE,
)
# Monochrome album shares come in two catalogues. The old ones (monochrome.tf,
# or /album/t/ on monochrome.st) are Tidal album ids on Monochrome's host. The
# new monochrome.st ones are 17-20 digit ids from its own tracks catalogue,
# optionally spelt /album/tracks/, /mono/ or /monochrome/. Tidal ids are nine
# digits at most, so the length alone tells them apart, as Monochrome's own
# router does.
_MONOCHROME_ALBUM_RE = re.compile(
    r'^https?://(?:www\.)?(?:monochrome\.tf|monochrome\.st|monochrome\.samidy\.com|indiachrome\.pages\.dev)'
    r'/album/(?:(t|tracks|mono|monochrome)/|(t:|d:))?(\d+)(?:[/?#].*)?$',
    re.IGNORECASE,
)
_MONOCHROME_RELEASE_ID_RE = re.compile(r'^\d{17,20}$')


def _match_playlist(url: str) -> str | None:
    found = _PLAYLIST_RE.match(url)
    return found.group(1) if found else None


def _match_monochrome_playlist(url: str) -> str | None:
    found = _MONOCHROME_PLAYLIST_RE.match(url)
    return found.group(1) if found else None


def _read_playlist(url: str, user_id: str | None) -> PlaylistRead:
    # A Monochrome playlist share link is a Tidal playlist UUID wearing
    # Monochrome's hostname; the same embed-page scrape resolves both,
    # so there's no need for hifi-api (which increasingly means "down").
    found = _UUID_RE.search(url)
    if not found:
        raise HTTPException(status_code=400, detail="Invalid Tidal/Monochrome playlist URL: no UUID found")
    return read_scraped(fetch_tidal_playlist(found.group(1)))


def _name_tidal_album(album_id: str) -> dict:
    artist, album = None, None
    try:
        info = fetch_tidal_album_info(album_id)
        artist, album = info.get("artist"), info.get("album")
    except Exception as exc:
        print(f"Tidal album scrape failed for album {album_id}: {exc}")
    return {"id": album_id, "artist": artist, "album": album}


def _parse_album(url: str) -> dict | None:
    found = _ALBUM_RE.match(url)
    return _name_tidal_album(found.group(1)) if found else None


def _parse_monochrome_album(url: str) -> dict | None:
    found = _MONOCHROME_ALBUM_RE.match(url)
    if not found:
        return None
    prefix, provider, album_id = found.group(1), found.group(2), found.group(3)
    if provider == "d:":
        from toolkit import deezer
        try:
            album = deezer.album(album_id)
            return {"id": f"d:{album_id}", "artist": (album.get("artist") or {}).get("name"),
                    "album": album.get("title")}
        except Exception as exc:
            print(f"Indiachrome Deezer album lookup failed for {album_id}: {exc}")
            return {"id": f"d:{album_id}", "artist": None, "album": None}
    own_catalogue = (prefix or "").lower() in ("tracks", "mono", "monochrome") or (
        not prefix and not provider and _MONOCHROME_RELEASE_ID_RE.match(album_id)
    )
    if not own_catalogue:
        return _name_tidal_album(album_id)
    # A monochrome.st album from its own catalogue, named by the tracks API.
    # Imported here, so a broken tracks client cannot take Tidal down with it.
    from toolkit import monochrome_tracks

    artist, album = None, None
    try:
        info = monochrome_tracks.fetch_release_info(album_id)
        artist, album = info.get("artist"), info.get("album")
    except Exception as exc:
        print(f"Monochrome release lookup failed for {album_id}: {exc}")
    return {"id": album_id, "artist": artist, "album": album}


PLATFORMS = (
    Platform("monochrome", match_playlist=_match_monochrome_playlist, read_playlist=_read_playlist,
             parse_album=_parse_monochrome_album),
    Platform("tidal", match_playlist=_match_playlist, read_playlist=_read_playlist, parse_album=_parse_album),
)
