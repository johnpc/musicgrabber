"""Monochrome's playback session: the "?s=" every audio request now carries.

Since 2026-12, monochrome.st asks for a Cloudflare Turnstile check before
playback and swaps the token for a twelve-hour session. Search needs nothing.
Our own browser (monochrome_auth) passes the check where Cloudflare allows; when
it is refused, a person shares the session their own browser was given, which
works from any address. One lock stops parallel downloads opening parallel
browsers, and the session is renewed near expiry, as monochrome.st does itself.
"""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import httpx

from core.constants import (
    DB_PATH, MONOCHROME_AUTH_BACKOFF, MONOCHROME_SESSION_HOSTS, MONOCHROME_SESSION_RENEW_SKEW,
    MONOCHROME_SESSION_URL, MONOCHROME_SITE_URL, MONOCHROME_VERIFY_TRACK_URL,
    TIMEOUT_MONOCHROME_AUTH, TIMEOUT_MONOCHROME_SEARCH,
)

_lock = threading.RLock()
_retry_at = 0.0  # no browser before this, after one was refused
_needs_person = False  # the automatic check failed; a person must step in
_SESSION_LIFETIME = 12 * 3600  # what monochrome.st issues, for a pasted bare session
_BARE_SESSION = re.compile(r"[A-Za-z0-9._~+/=-]{16,512}")
_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:120.0) Gecko/20100101 Firefox/120.0",
    "Origin": MONOCHROME_SITE_URL, "Referer": MONOCHROME_SITE_URL + "/",
}


class SessionUnavailable(RuntimeError):
    """No playback session, and none to be had just now; safe to show a person."""


def _state_path() -> Path:
    return DB_PATH.parent / "monochrome" / "playback-session.json"


def _load() -> dict:
    try:
        state = json.loads(_state_path().read_text())
        if isinstance(state, dict) and isinstance(state.get("session"), str):
            return state
    except (OSError, ValueError):
        pass
    return {}


def _save(state: dict) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.parent.chmod(0o700)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".session-")
    try:
        with os.fdopen(fd, "w") as file:
            json.dump(state, file)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _left(state: dict) -> float:
    try:
        return float(state.get("expires") or 0) - time.time()
    except (TypeError, ValueError):
        return 0.0


def _keep(session: str, expires: float) -> dict:
    global _needs_person, _retry_at
    state = {"session": session, "expires": float(expires)}
    _save(state)
    _needs_person = False
    _retry_at = 0.0
    return state


def _exchange(token: str) -> dict:
    response = httpx.post(MONOCHROME_SESSION_URL, json={"token": token}, headers=_HEADERS,
                          timeout=TIMEOUT_MONOCHROME_SEARCH)
    if response.status_code != 200:
        raise RuntimeError(f"Monochrome turned the playback check down (HTTP {response.status_code})")
    try:
        body = response.json()
        session, expires = str(body.get("session") or ""), float(body.get("expires") or 0)
    except (ValueError, TypeError, AttributeError):
        raise RuntimeError("Monochrome answered the playback check with nonsense") from None
    if not session or expires <= time.time():
        raise RuntimeError("Monochrome issued no usable playback session")
    return _keep(session, expires)


def _browser_said(stderr: str) -> str:
    lines = [re.sub(r"\w+://\S+", "<link>", line).strip() for line in (stderr or "").splitlines()]
    return " | ".join([line for line in lines if line][-4:])[:600]


def _browser_token() -> str:
    # SeleniumBase writes downloaded_files/ and lock files where it runs, and
    # Chrome needs a writable home (GitLab #113); the code directory is neither.
    with tempfile.TemporaryDirectory(prefix="musicgrabber-monochrome-auth-") as workdir:
        root = str(Path(__file__).resolve().parent.parent)
        env = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, (root, os.environ.get("PYTHONPATH", ""))))}
        if not os.access(env.get("HOME") or "/", os.W_OK):
            env["HOME"] = workdir
        process = subprocess.Popen(
            [sys.executable, "-m", "toolkit.monochrome_auth"],
            env=env, cwd=workdir, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, start_new_session=True,
        )
        try:
            stdout, stderr = process.communicate(timeout=TIMEOUT_MONOCHROME_AUTH)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            _stdout, stderr = process.communicate()
            print(f"Monochrome: the playback check browser never finished; it last said: {_browser_said(stderr) or 'nothing'}")
            raise RuntimeError("Monochrome's playback check timed out") from None
    reason = ""
    for line in reversed(stdout.splitlines()):
        try:
            result = json.loads(line)
        except ValueError:
            continue
        if isinstance(result, dict):
            if process.returncode == 0 and result.get("token"):
                return result["token"]
            reason = reason or str(result.get("reason") or "")
    print(f"Monochrome: playback check failed: {reason or 'no reason given'}; "
          f"the browser last said: {_browser_said(stderr) or 'nothing'}")
    raise RuntimeError("Monochrome's playback check failed")


def session() -> str:
    """A live playback session, passing the check with our own browser if need be."""
    global _retry_at, _needs_person
    with _lock:
        state = _load()
        left = _left(state)
        if left > MONOCHROME_SESSION_RENEW_SKEW:
            return state["session"]
        if time.time() < _retry_at:
            if left > 0:
                return state["session"]  # a failed renewal does not end a live session
            raise SessionUnavailable(
                "Monochrome needs a playback check that MusicGrabber's browser could not pass; "
                "choose Verify in Your Browser under Settings, Connections, Monochrome, or let other sources carry on")
        try:
            return _exchange(_browser_token())["session"]
        except Exception:
            _retry_at = time.time() + MONOCHROME_AUTH_BACKOFF
            _needs_person = True
            if left > 0:
                return state["session"]
            raise


def forget() -> None:
    """Monochrome said no to this session, however live it looked here."""
    with _lock:
        _state_path().unlink(missing_ok=True)


def signed(url: str) -> str:
    """The URL with the session added, for Monochrome's own hosts only."""
    parts = urlparse(url)
    if parts.hostname not in MONOCHROME_SESSION_HOSTS:
        return url
    query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if key != "s"]
    return urlunparse(parts._replace(query=urlencode(query + [("s", session())])))


def is_session_refusal(error: Exception) -> bool:
    """A 401 from Monochrome itself: the session is missing, expired, or revoked."""
    return (isinstance(error, httpx.HTTPStatusError) and error.response.status_code == 401
            and error.request.url.host in MONOCHROME_SESSION_HOSTS)


# ---------------------------------------------------------------------------
# Verification by hand (the sources.base.Verification contract)
# ---------------------------------------------------------------------------

def verification_status() -> dict:
    state = _load()
    live = _left(state) > 0
    return {
        "verified": live,
        "expires_at": (datetime.fromtimestamp(float(state["expires"]), timezone.utc).isoformat()
                       if live else None),
        "cooling_down": time.time() < _retry_at,
        "needs_person": _needs_person and not live,
    }


def start_verification() -> dict:
    """Open a track ready for the person to play in their own browser."""
    return {**verification_status(), "url": MONOCHROME_VERIFY_TRACK_URL}


def finish_verification(text: str) -> dict:
    """The browser's playback-session (its JSON, or the session alone), tried for real."""
    text = (text or "").strip()
    expires = time.time() + _SESSION_LIFETIME
    if text.startswith("{"):
        try:
            pasted = json.loads(text)
            text, expires = str(pasted["session"]), float(pasted.get("expires") or expires)
        except (ValueError, TypeError, KeyError):
            raise ValueError("That is not Monochrome's playback-session; copy its whole value") from None
    else:
        text = text.strip("'\"")
    if not _BARE_SESSION.fullmatch(text):
        raise ValueError("That does not look like a Monochrome playback session")
    if expires <= time.time():
        raise ValueError("That session has already expired. Play the track on Monochrome and run the bookmark again.")
    # Prove it on the probe recording before keeping it.
    from toolkit.monochrome_tracks import find_track
    track = find_track("GBAYE9200070", "Radiohead", "Creep")
    if not track:
        raise RuntimeError("Monochrome's catalogue did not answer, so the session could not be tried")
    url = track["_stream_url"]
    response = httpx.get(url, params={"s": text}, headers={**_HEADERS, "Range": "bytes=0-0"},
                         timeout=TIMEOUT_MONOCHROME_SEARCH, follow_redirects=True)
    if response.status_code == 401:
        raise ValueError("Monochrome did not accept that session. Play the track on Monochrome and run the bookmark again.")
    if response.status_code not in (200, 206):
        raise RuntimeError(f"Monochrome answered the session test with HTTP {response.status_code}")
    with _lock:
        _keep(text, expires)
    return verification_status()
