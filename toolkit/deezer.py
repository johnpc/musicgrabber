"""
MusicGrabber - Deezer lookups

Deezer is a lookup service here, never a source: nothing is ever downloaded
from it. It identifies things (tracks with clean ISRCs, albums, artwork,
related artists) and the modules that ask decide what to make of the answer:

- Monochrome uses it to find what to ask its own catalogue for, and to pin a
  whole album to one release.
- metadata.py uses it to plug MusicBrainz's gaps on brand-new releases.
- coverart.py uses it when iTunes has no picture.
- discovery.py uses it for related artists and a taster of their top tracks.

Every Deezer request goes through get(), so a change of address, headers or
error shape is one edit here rather than four scattered ones. The judgement
calls (is this the same track, is this a real studio album) stay with the
callers, because they disagree about them on purpose.
"""

import httpx

from core.constants import DEEZER_API_URL, TIMEOUT_DEEZER
from toolkit.scoring import _parse_query_artist_title

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:120.0) Gecko/20100101 Firefox/120.0",
}


class DeezerError(RuntimeError):
    """Deezer could not be asked, or answered with an error payload.

    `code` is Deezer's own error code when it sent one (800 is "no data").
    """

    def __init__(self, message: str, code: int | None = None):
        super().__init__(message)
        self.code = code


def get(path: str, params: dict | None = None, timeout: float = TIMEOUT_DEEZER) -> dict:
    """One Deezer API GET. Raises DeezerError on a non-200 or an error payload.

    Transport failures (timeouts, DNS) propagate as httpx's own exceptions, so
    callers that only care whether they got an answer catch Exception.
    """
    resp = httpx.get(
        f"{DEEZER_API_URL}{path}",
        params=params or {},
        headers=_HEADERS,
        timeout=timeout,
        follow_redirects=True,
    )
    if resp.status_code != 200:
        raise DeezerError(f"Deezer HTTP {resp.status_code} for {path}")
    body = resp.json()
    if isinstance(body, dict) and body.get("error"):
        error = body["error"]
        code = error.get("code") if isinstance(error, dict) else None
        raise DeezerError(f"Deezer API error: {error}", code if isinstance(code, int) else None)
    return body if isinstance(body, dict) else {}


def data(path: str, params: dict | None = None, timeout: float = TIMEOUT_DEEZER) -> list[dict]:
    """The `data` list from a Deezer list endpoint (searches, related, top)."""
    return get(path, params, timeout).get("data") or []


def phrase(text: str) -> str:
    """Sanitise a field for a Deezer structured query phrase.

    Deezer wraps phrases in double quotes (artist:"x" track:"y"), so an embedded
    quote would slam the phrase shut early. We just swap them for spaces; nobody's
    artist name hinges on a literal double quote.
    """
    return (text or "").replace('"', " ").strip()


def search_tracks(query: str, limit: int | None = None,
                  timeout: float = TIMEOUT_DEEZER) -> list[dict]:
    """Raw Deezer track search. Raises on transport woes or an error payload."""
    params = {"q": query}
    if limit is not None:
        params["limit"] = max(1, min(limit, 50))
    return data("/search", params, timeout)


def search_albums(query: str, limit: int | None = None,
                  timeout: float = TIMEOUT_DEEZER) -> list[dict]:
    """Raw Deezer album search, same shape and manners as search_tracks."""
    params = {"q": query}
    if limit is not None:
        params["limit"] = max(1, min(limit, 50))
    return data("/search/album", params, timeout)


def search_track_candidates(query: str, limit: int) -> list[dict]:
    """Gather track candidates: freetext, plus structured field queries.

    Deezer's freetext relevance can bury an exact track under fuzzier noise (a
    real casualty: 'BUNT. - LIEBE' vanishing under a heap of 'Immer Liebe'),
    whereas an artist:"x" track:"y" query pins it at the top. So when the query
    splits cleanly into "Artist - Title" we fire the structured query in the
    proper order first. The transposed ordering (Title - Artist) is only worth
    trying when the proper order draws a blank, since reversing the fields
    otherwise just drags in funny matches; it's there to rescue a query the user
    typed back-to-front, not to second-guess a good one. Results are de-duplicated
    by Deezer id; callers de-duplicate by ISRC on top if they care.

    A variant that fails is logged and skipped rather than sinking the others.
    """
    raw_items: list[dict] = []
    seen_ids: set = set()

    def _absorb(items: list[dict]) -> None:
        for item in items:
            did = item.get("id")
            if did is not None and did in seen_ids:
                continue
            if did is not None:
                seen_ids.add(did)
            raw_items.append(item)

    def _search(q: str) -> list[dict]:
        try:
            return search_tracks(q, limit)
        except Exception as exc:
            print(f"Deezer: search variant {q!r} failed: {exc}")
            return []

    _absorb(_search(query))  # freetext primary

    artist, title = _parse_query_artist_title(query)
    if artist and title:
        forward = _search(f'artist:"{phrase(artist)}" track:"{phrase(title)}"')
        _absorb(forward)
        # Only reverse the fields if the proper order found nothing of its own.
        if not forward:
            _absorb(_search(f'artist:"{phrase(title)}" track:"{phrase(artist)}"'))

    return raw_items


def album(album_id) -> dict:
    """Full album detail, tracklist included (but no ISRCs; ask track() for those)."""
    return get(f"/album/{album_id}")


def track(track_id) -> dict:
    """Full track detail, ISRC included."""
    return get(f"/track/{track_id}")


def search_artists(name: str, limit: int) -> list[dict]:
    return data("/search/artist", {"q": name, "limit": limit})


def related_artists(artist_id) -> list[dict]:
    return data(f"/artist/{artist_id}/related")


def artist_top_tracks(artist_id, limit: int) -> list[dict]:
    return data(f"/artist/{artist_id}/top", {"limit": limit})


def artist_radio(artist_id, limit: int) -> list[dict]:
    """Deezer's artist radio: a mixed list of the artist and artists like them.

    Track objects as in a top-tracks list (id, title, duration, preview,
    artist, album), but no ISRC; ask track() for that.
    """
    return data(f"/artist/{artist_id}/radio", {"limit": limit})
