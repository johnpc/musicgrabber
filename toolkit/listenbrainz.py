"""
MusicGrabber - ListenBrainz scrobbling client

Sends listens and checks tokens, for library/scrobbles.py. It talks to
listenbrainz.org unless an account names another server that speaks the same
API (Maloja, Koito, a private ListenBrainz), in which case the address given is
the API root: everything before `/1/submit-listens`.

Every send answers with an outcome the outbox can act on:
- "ok": delivered, forget it
- "retry": not now (offline, rate limited, a token or address that needs fixing),
  so keep it and try later
- "rejected": the server read it and refused this listen, so retrying the same
  bytes will never work

Messages carry status codes, never a response body: the address is typed by a
user, and whatever lives there should not get to speak through our Settings tab.
"""

from urllib.parse import quote, urlsplit

import httpx

from core.constants import LISTENBRAINZ_API_URL, TIMEOUT_LISTENBRAINZ, TIMEOUT_SCROBBLE, VERSION

_HEADERS = {"User-Agent": f"MusicGrabber/{VERSION}", "Accept": "application/json"}


def _client() -> httpx.Client:
    """One place to make the HTTP client, so the tests can swap in a fake."""
    return httpx.Client(timeout=TIMEOUT_SCROBBLE, headers=_HEADERS)


def api_root(url: str | None) -> str:
    """The API root to use: the account's own server, or listenbrainz.org."""
    return (url or "").strip().rstrip("/") or LISTENBRAINZ_API_URL


def check_url(url: str | None) -> str | None:
    """What is wrong with a server address, or None. Blank is fine: it means ours."""
    url = (url or "").strip()
    if not url:
        return None
    try:
        parts = urlsplit(url)
        parsed = httpx.URL(url)
        port = parts.port
    except (ValueError, httpx.InvalidURL):
        return "The ListenBrainz server address is invalid"
    if parsed.scheme not in ("http", "https") or not parsed.host or port == 0 or any(c.isspace() for c in parts.netloc):
        return "The ListenBrainz server must be an http:// or https:// address"
    if "?" in url or "#" in url or parts.username is not None:
        return "The ListenBrainz server address should be just the API root, with no login, query, or #"
    return None


def listen(item: dict) -> dict:
    """One outbox item as a ListenBrainz listen. IDs go in only when there are some."""
    meta = {"artist_name": item["artist"], "track_name": item["title"]}
    if item.get("album"):
        meta["release_name"] = item["album"]
    info = {
        "submission_client": "MusicGrabber",
        "submission_client_version": VERSION,
        "media_player": "MusicGrabber",
    }
    if item.get("duration"):
        info["duration_ms"] = int(round(float(item["duration"]) * 1000))
    if item.get("recording_mbid"):
        info["recording_mbid"] = item["recording_mbid"]
    if item.get("release_mbid"):
        info["release_mbid"] = item["release_mbid"]
    if item.get("artist_mbids"):
        info["artist_mbids"] = list(item["artist_mbids"])
    meta["additional_info"] = info
    return {"listened_at": int(item["listened_at"]), "track_metadata": meta}


def submit(token: str, items: list[dict], url: str | None = None) -> tuple[str, str]:
    """Send listens. Returns (outcome, message); see the module docstring."""
    body = {
        "listen_type": "single" if len(items) == 1 else "import",
        "payload": [listen(item) for item in items],
    }
    try:
        with _client() as client:
            response = client.post(
                f"{api_root(url)}/1/submit-listens", json=body,
                headers={"Authorization": f"Token {token}"},
            )
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        return "retry", f"Could not reach ListenBrainz ({type(exc).__name__})"
    code = response.status_code
    if code == 200:
        return "ok", ""
    if code in (401, 403):
        return "retry", "ListenBrainz refused the token. Check it in Settings, Connections."
    if code == 400:
        return "rejected", "ListenBrainz refused this listen (400)"
    if code == 404:
        return "retry", "No ListenBrainz API at that server address (404). Check it in Settings, Connections."
    return "retry", f"ListenBrainz answered {code}"


def validate(token: str, url: str | None = None) -> tuple[str, str]:
    """Check a token. Returns (state, detail):
    - ("valid", username)
    - ("invalid", why)
    - ("unverifiable", why): the server answered but cannot check tokens, which
      some compatible servers cannot; listens may well work all the same
    - ("unreachable", why)
    """
    try:
        with _client() as client:
            response = client.get(
                f"{api_root(url)}/1/validate-token",
                headers={"Authorization": f"Token {token}"},
            )
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        return "unreachable", f"Could not reach the ListenBrainz server ({type(exc).__name__})"
    code = response.status_code
    if code in (401, 403):
        return "invalid", "That token was refused"
    if code in (404, 405, 501):
        return "unverifiable", (
            "The server answered but cannot check tokens, so this one is untested. "
            "Listens may still be accepted; the status line below says if they are not."
        )
    if code != 200:
        return "unreachable", f"The ListenBrainz server answered {code}"
    try:
        data = response.json()
    except ValueError:
        return "unverifiable", "The server answered, but not in a way that says whether the token is good"
    if not isinstance(data, dict) or not isinstance(data.get("valid"), bool):
        return "unverifiable", "The server answered, but not in a way that says whether the token is good"
    if not data["valid"]:
        return "invalid", "That token was refused"
    name = data.get("user_name")
    return "valid", name.strip() if isinstance(name, str) else ""


def top_artists(username: str, count: int, stats_range: str = "week") -> list[tuple[str, int]]:
    """A user's most-listened artists over the last *stats_range*, from
    listenbrainz.org's own statistics: [(artist, listens), ...], busiest first.

    Only listenbrainz.org keeps these; a compatible server (Maloja, Koito) has
    no stats API to ask. A user whose stats have not been worked out yet gets
    204 and an empty list, which is a normal answer, not a failure.
    """
    username = (username or "").strip()
    if not username:
        return []
    response = httpx.get(
        f"{LISTENBRAINZ_API_URL}/1/stats/user/{quote(username, safe='')}/artists",
        params={"range": stats_range, "count": count},
        headers=_HEADERS, timeout=TIMEOUT_LISTENBRAINZ,
    )
    if response.status_code == 204:
        return []
    response.raise_for_status()
    artists = ((response.json() or {}).get("payload") or {}).get("artists") or []
    return [
        (str(a["artist_name"]).strip(), int(a.get("listen_count") or 0))
        for a in artists
        if isinstance(a, dict) and str(a.get("artist_name") or "").strip()
    ]
