"""
MusicGrabber - Apple Music catalogue lookups

A lookup, never a source: nothing is downloaded from here but preview clips of
up to 90 seconds. Apple's own web player reads this catalogue with a token baked
into its JavaScript, no account needed, and so do we. platforms/apple.py uses
the same token to read playlists.

Took over from Deezer for Songs like this one, Made for you, Find New Artists,
and finding what to ask Monochrome for, because Deezer closes its public API in January 2027. Every song
arrives with its ISRC and preview, so there is no second lookup for either.

The token rotates, which is part of the game: the first request scrapes it, and
a 401 or 403 scrapes a fresh one.
"""

import base64
import json
import re
import threading
import time
from urllib.parse import urljoin

import httpx

from core.constants import APPLE_CATALOGUE_STOREFRONT, TIMEOUT_APPLE_CATALOGUE
from core.utils import artist_credit_match_score

WEB_ORIGIN = "https://music.apple.com"
API_ORIGIN = "https://amp-api.music.apple.com"
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-GB,en;q=0.9",
}
_REFUSED = (401, 403)
# After a scrape finds nothing that works, leave Apple alone for this long.
_SCRAPE_COOLDOWN = 300
# An artist answers to a name only when the whole credit matches.
_NAME_MATCH = 1.0
_ARTWORK_PIXELS = 300
# The most tracks Apple hands over in one page of an album.
_ALBUM_PAGE = 300

_lock = threading.Lock()
_token = ""
_scrape_after = 0.0


class AppleCatalogueError(RuntimeError):
    """Apple could not be asked, or refused every token we could find."""


# ── The web player's token ──────────────────────────────────────────────

def web_bundle_url(page_url: str, html: str) -> str:
    script_match = re.search(
        r'<script[^>]+type="module"[^>]+src="([^"]*assets/index[^"]+\.js)"',
        html,
    )
    if not script_match:
        raise RuntimeError("Could not find Apple Music web bundle URL")
    return urljoin(page_url, script_match.group(1))


def _jwt_issuer(token: str) -> str:
    """Return a JWT's `iss` claim, or "" if it will not decode.

    No signature checking; we only want to know which Apple service minted it
    so we can guess which one amp-api will actually answer to.
    """
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return str(json.loads(base64.urlsafe_b64decode(payload)).get("iss", ""))
    except Exception:
        return ""


def tokens_in(js: str) -> list[str]:
    """Return every plausible developer token in the bundle, best guess first.

    Apple ships several JWTs in that bundle and only some of them mean anything
    to amp-api. Taking the first one we found was the whole of GitLab #94: the
    one our regex happened to land on (`iss` M62YD85FTQ) answers every catalog
    request with a bare 401, while the web player's own (`iss` AMPWebPlay) and
    one other hand over the entire playlist quite happily. Nothing in the file
    says which is which, so we order by how likely each is to be the right one
    and let the caller try them in turn.
    """
    named = []
    for pattern in (r'developerToken:"([^"]+)"', r"developerToken:`([^`]+)`"):
        named.extend(re.findall(pattern, js))

    loose = re.findall(
        r'(eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})', js
    )
    # The web player's own token first among the unnamed ones. It is the one
    # the browser uses, so it is the one most likely to still work next month.
    web_player = [t for t in loose if _jwt_issuer(t) == "AMPWebPlay"]

    ordered = list(dict.fromkeys(t for t in [*named, *web_player, *loose] if t))
    if not ordered:
        raise RuntimeError("Could not extract Apple Music web token")
    return ordered


def _scrape_tokens() -> list[str]:
    def text(url: str) -> str:
        response = httpx.get(url, headers=_HEADERS, timeout=TIMEOUT_APPLE_CATALOGUE, follow_redirects=True)
        response.raise_for_status()
        return response.text

    return tokens_in(text(web_bundle_url(WEB_ORIGIN, text(WEB_ORIGIN))))


# ── Requests ────────────────────────────────────────────────────────────

def _ask(path: str, params: dict, token: str) -> httpx.Response:
    return httpx.get(
        f"{API_ORIGIN}/v1/catalog/{APPLE_CATALOGUE_STOREFRONT}{path}", params=params,
        headers={**_HEADERS, "Authorization": f"Bearer {token}", "Origin": WEB_ORIGIN},
        timeout=TIMEOUT_APPLE_CATALOGUE,
    )


def get(path: str, params: dict | None = None) -> dict:
    """One catalogue GET. {} when Apple has no such thing; raises on anything worse."""
    global _token, _scrape_after
    params = params or {}
    used = _token
    response = _ask(path, params, used) if used else None
    if response is None or response.status_code in _REFUSED:
        # One caller at a time goes looking; the rest find its answer waiting.
        with _lock:
            if _token and _token != used:
                response = _ask(path, params, _token)
            else:
                if time.monotonic() < _scrape_after:
                    raise AppleCatalogueError("Apple refused its web token a moment ago; waiting before trying again")
                try:
                    candidates = _scrape_tokens()
                except (httpx.HTTPError, RuntimeError) as exc:
                    _scrape_after = time.monotonic() + _SCRAPE_COOLDOWN
                    raise AppleCatalogueError(f"Could not find Apple's web token: {exc}") from exc
                for token in candidates:
                    response = _ask(path, params, token)
                    if response.status_code not in _REFUSED:
                        _token = token
                        break
                else:
                    _scrape_after = time.monotonic() + _SCRAPE_COOLDOWN
    if response.status_code == 404:
        return {}
    if response.status_code != 200:
        raise AppleCatalogueError(f"Apple HTTP {response.status_code} for {path}")
    body = response.json()
    return body if isinstance(body, dict) else {}


# ── Lookups ─────────────────────────────────────────────────────────────

def find_artist(name: str) -> dict | None:
    """The artist a name refers to, as {"id", "name"}, or None.

    Only a whole-name match will do, and the closest one wins; between equals,
    Apple's own order decides, and it lists the best known first. Searching for
    "Nirvana" gets the one you meant.
    """
    name = (name or "").strip()
    if not name:
        return None
    body = get("/search", {"term": name, "types": "artists", "limit": 10})
    best, best_score = None, 0.0
    for item in ((body.get("results") or {}).get("artists") or {}).get("data") or []:
        found = (item.get("attributes") or {}).get("name") or ""
        score = artist_credit_match_score(name, found)
        if item.get("id") and score >= _NAME_MATCH and score > best_score:
            best, best_score = {"id": item["id"], "name": found}, score
    return best


def similar_artists(artist_id: str, limit: int) -> list[dict]:
    """Artists like this one, closest first, as {"id", "name", "picture"}. Apple stops at 20."""
    body = get(f"/artists/{artist_id}/view/similar-artists", {"limit": limit})
    return [
        {"id": item["id"], "name": item["attributes"]["name"], "picture": _artwork(item["attributes"])}
        for item in body.get("data") or []
        if item.get("id") and (item.get("attributes") or {}).get("name")
    ]


def top_songs(artist_id: str, limit: int) -> list[dict]:
    """An artist's most played songs, best known first."""
    body = get(f"/artists/{artist_id}/view/top-songs", {"limit": limit})
    return [_song(item) for item in body.get("data") or [] if item.get("id")]


def search_songs(term: str, limit: int) -> list[dict]:
    """Songs for a free-text search, in Apple's order. Matching is the caller's job."""
    return [_song(item) for item in _search(term, "songs", limit)]


def search_albums(term: str, limit: int) -> list[dict]:
    """Albums for a free-text search, in Apple's order. Matching is the caller's job."""
    return [_album(item) for item in _search(term, "albums", limit)]


def songs_by_isrc(isrc: str) -> list[dict]:
    """Every release of one recording: the album's copy, the deluxe's, and so on."""
    isrc = (isrc or "").strip().upper()
    if not isrc:
        return []
    return [_song(item) for item in get("/songs", {"filter[isrc]": isrc}).get("data") or [] if item.get("id")]


def album_by_id(album_id: str) -> dict | None:
    """One album, whose "artist" is the album artist, or None if Apple has no such thing."""
    items = get(f"/albums/{album_id}").get("data") or []
    return _album(items[0]) if items and items[0].get("id") else None


def album_tracks(album_id: str) -> list[dict]:
    """Every song on an album, in order. Music videos are left out."""
    songs, offset, last = [], 0, None
    while True:
        body = get(f"/albums/{album_id}/tracks", {"limit": _ALBUM_PAGE, "offset": offset})
        items = body.get("data") or []
        if items == last:
            return songs  # the same page again, and it always would be
        songs += [_song(item) for item in items if item.get("id") and item.get("type") == "songs"]
        offset, last = offset + len(items), items
        if not items or not body.get("next"):
            return songs


def _search(term: str, kind: str, limit: int) -> list[dict]:
    term = (term or "").strip()
    if not term:
        return []
    body = get("/search", {"term": term, "types": kind, "limit": limit})
    found = ((body.get("results") or {}).get(kind) or {}).get("data") or []
    return [item for item in found if item.get("id")]


def _genre(attrs: dict) -> str | None:
    """The first genre that says something; Apple files everything under "Music" as well."""
    return next((g for g in attrs.get("genreNames") or [] if g and g != "Music"), None)


def _explicit(attrs: dict) -> bool | None:
    """True for explicit, False for the bleeped copy, None when Apple marks neither."""
    return {"explicit": True, "clean": False}.get(attrs.get("contentRating"))


def _album_id(attrs: dict) -> str | None:
    """The album a song's own web address sits under, which saves asking for it."""
    found = re.search(r"/album/(?:[^/?]+/)?(\d+)", attrs.get("url") or "")
    return found.group(1) if found else None


def _artwork(attrs: dict) -> str | None:
    """Apple's picture address with its size filled in, or None."""
    url = (attrs.get("artwork") or {}).get("url") or ""
    return url.replace("{w}", str(_ARTWORK_PIXELS)).replace("{h}", str(_ARTWORK_PIXELS)) or None


def _song(item: dict) -> dict:
    attrs = item.get("attributes") or {}
    millis = attrs.get("durationInMillis")
    return {
        "id": item["id"],
        "title": (attrs.get("name") or "").strip(),
        "artist": (attrs.get("artistName") or "").strip(),
        "album": attrs.get("albumName") or "",
        "duration": round(millis / 1000) if isinstance(millis, (int, float)) else None,
        "isrc": attrs.get("isrc") or None,
        "preview": next((p.get("url") for p in attrs.get("previews") or [] if p.get("url")), None),
        "cover": _artwork(attrs),
        "album_id": _album_id(attrs),
        "track_number": attrs.get("trackNumber"),
        "disc_number": attrs.get("discNumber"),
        "genre": _genre(attrs),
        "explicit": _explicit(attrs),
        # Can be the single's date; the album's own is on _album().
        "release_date": attrs.get("releaseDate") or None,
    }


def _album(item: dict) -> dict:
    attrs = item.get("attributes") or {}
    return {
        "id": item["id"],
        "title": (attrs.get("name") or "").strip(),
        "artist": (attrs.get("artistName") or "").strip(),
        "release_date": attrs.get("releaseDate") or None,
        "track_count": attrs.get("trackCount"),
        "is_single": bool(attrs.get("isSingle")),
        "is_compilation": bool(attrs.get("isCompilation")),
        "genre": _genre(attrs),
        "explicit": _explicit(attrs),
        "cover": _artwork(attrs),
    }
