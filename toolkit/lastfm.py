"""
MusicGrabber - Last.fm scrobbling client

Connecting and scrobbling, for library/scrobbles.py and routes/scrobbling.py.
Every call is signed with the install's API key and secret, which an admin
registers at last.fm/api; each account then has its own session key.

Connecting is Last.fm's web flow, not a password: Connect asks for a token,
the listener approves it on last.fm, and Finish swaps it for a session key that
does not expire. Accounts that sign in to Last.fm with Google, Apple, or
Facebook have no password to give, and nobody's password touches this server.

`scrobble` answers with the same outcomes as toolkit/listenbrainz.py: "ok",
"retry" (keep it, try later), or "rejected" (this listen will never go).
"""

import hashlib
from urllib.parse import urlencode

import httpx

from core.constants import LASTFM_API_URL, LASTFM_AUTH_URL, TIMEOUT_SCROBBLE, VERSION

_HEADERS = {"User-Agent": f"MusicGrabber/{VERSION}", "Accept": "application/json"}

# Last.fm's error codes, as far as the outbox cares (last.fm/api/errorcodes).
_TRY_AGAIN = {8, 11, 16, 29}         # operation failed, offline, temporarily unavailable, rate limited
_ACCOUNT = {4, 9}                    # authentication failed, invalid session key
_INSTALL = {10, 13, 26}              # invalid API key, invalid signature, suspended key
_NOT_APPROVED = 14
_EXPIRED = 15


class LastfmError(Exception):
    """A Last.fm call that did not work, with something fit to show a person."""

    def __init__(self, message: str, code: int = 0):
        super().__init__(message)
        self.code = code


def _client() -> httpx.Client:
    """One place to make the HTTP client, so the tests can swap in a fake."""
    return httpx.Client(timeout=TIMEOUT_SCROBBLE, headers=_HEADERS)


def sign(params: dict, secret: str) -> str:
    """Last.fm's api_sig: every parameter but format and callback, sorted by
    name, names and values run together, the secret on the end, MD5'd. Not our
    choice of hash; it is a request signature, not a password store."""
    raw = "".join(f"{key}{params[key]}" for key in sorted(params) if key not in ("format", "callback"))
    return hashlib.md5((raw + secret).encode("utf-8"), usedforsecurity=False).hexdigest()


def _call(method: str, params: dict, api_key: str, secret: str) -> dict:
    """One signed POST. Returns the JSON answer, or raises LastfmError."""
    signed = {**{k: str(v) for k, v in params.items()}, "method": method, "api_key": api_key}
    signed["api_sig"] = sign(signed, secret)
    signed["format"] = "json"
    try:
        with _client() as client:
            response = client.post(LASTFM_API_URL, data=signed)
    except httpx.HTTPError as exc:
        raise LastfmError(f"Could not reach Last.fm ({type(exc).__name__})", 16)
    try:
        data = response.json()
    except ValueError:
        data = None
    if isinstance(data, dict) and "error" in data:
        try:
            code = int(data["error"])
        except (TypeError, ValueError):
            code = 0
        raise LastfmError(_explain(code, response.status_code), code)
    if response.status_code != 200 or not isinstance(data, dict):
        # A 5xx with no Last.fm error in it is the service having a moment.
        raise LastfmError(f"Last.fm answered {response.status_code}", 16 if response.status_code >= 500 else 0)
    return data


def _explain(code: int, status: int) -> str:
    if code in _ACCOUNT:
        return "Last.fm no longer accepts this connection. Disconnect and connect again in Settings, Connections."
    if code in _INSTALL:
        return "Last.fm refused the install's API key or secret. An admin needs to check them in Settings, Connections."
    if code == _NOT_APPROVED:
        return "Last.fm says it has not been approved yet. Approve MusicGrabber in the Last.fm tab, then try again."
    if code == _EXPIRED:
        return "That Last.fm approval expired. Press Connect to start again."
    if code == 29:
        return "Last.fm is rate limiting us for now"
    if code in _TRY_AGAIN:
        return f"Last.fm is having a moment (error {code})"
    return f"Last.fm refused the request (error {code}, HTTP {status})"


def get_token(api_key: str, secret: str) -> str:
    """A fresh token for the listener to approve. Raises LastfmError."""
    token = _call("auth.getToken", {}, api_key, secret).get("token")
    if not isinstance(token, str) or not token:
        raise LastfmError("Last.fm did not hand out a token")
    return token


def auth_url(api_key: str, token: str) -> str:
    """Where the listener approves the token."""
    return f"{LASTFM_AUTH_URL}?{urlencode({'api_key': api_key, 'token': token})}"


def get_session(api_key: str, secret: str, token: str) -> tuple[str, str]:
    """Swap an approved token for (session key, username). Raises LastfmError."""
    session = _call("auth.getSession", {"token": token}, api_key, secret).get("session")
    if not isinstance(session, dict):
        raise LastfmError("Last.fm did not hand out a session")
    key, name = session.get("key"), session.get("name")
    if not isinstance(key, str) or not key:
        raise LastfmError("Last.fm did not hand out a session")
    return key, name if isinstance(name, str) else ""


def scrobble_params(items: list[dict]) -> dict:
    """track.scrobble's indexed parameters for up to 50 listens."""
    params = {}
    for i, item in enumerate(items):
        params[f"artist[{i}]"] = item["artist"]
        params[f"track[{i}]"] = item["title"]
        params[f"timestamp[{i}]"] = int(item["listened_at"])
        if item.get("album"):
            params[f"album[{i}]"] = item["album"]
        if item.get("duration"):
            params[f"duration[{i}]"] = int(round(float(item["duration"])))
        if item.get("recording_mbid"):
            params[f"mbid[{i}]"] = item["recording_mbid"]
    return params


def scrobble(api_key: str, secret: str, session_key: str, items: list[dict]) -> tuple[str, str]:
    """Send up to 50 listens. Returns (outcome, message)."""
    try:
        data = _call("track.scrobble", {**scrobble_params(items), "sk": session_key}, api_key, secret)
    except LastfmError as exc:
        # Invalid parameters means something in this batch; the outbox splits it up.
        return ("rejected" if exc.code == 6 else "retry"), str(exc)
    scrobbles = data.get("scrobbles")
    attr = scrobbles.get("@attr") if isinstance(scrobbles, dict) else None
    if not isinstance(attr, dict) or "accepted" not in attr or "ignored" not in attr:
        return "retry", "Last.fm did not confirm that it received the listens."
    ignored = attr.get("ignored")
    if ignored and str(ignored) != "0":
        # Accepted the call, binned some listens (too old, a filtered artist name).
        # Sending them again would only be binned again.
        print(f"Last.fm ignored {ignored} of {len(items)} scrobble(s)")
    return "ok", ""
