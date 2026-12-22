"""
MusicGrabber - Deezer lookups

A lookup, never a source: nothing is ever downloaded from it. All that is left
is playlist import (platforms/deezer.py) and naming Indiachrome's /album/d:ID
links. Deezer closes its public API in January 2027 and both go with it; the
rest moved to toolkit/apple_catalogue.py.
"""

import httpx

from core.constants import DEEZER_API_URL, TIMEOUT_DEEZER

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


def album(album_id) -> dict:
    """Full album detail, tracklist included."""
    return get(f"/album/{album_id}")
