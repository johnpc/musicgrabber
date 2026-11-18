"""Zarz's published verification, HMAC, ticket, and refresh protocol.

No Mornye package or extension is loaded. A provider scope identifies the wire
contract, whilst our user-agent identifies MusicGrabber. One lock protects the
shared installation and stops parallel downloads opening parallel browsers.
"""

import base64
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
import re
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid

import httpx

from core.constants import (
    DB_PATH, VERSION, ZARZ_API_URL, ZARZ_SESSION_SCOPE, ZARZ_AUTH_BACKOFF,
    ZARZ_REFRESH_SKEW, TIMEOUT_ZARZ_AUTH, TIMEOUT_ZARZ_HTTP,
)

_lock = threading.RLock()
_retry_at = 0.0
_refresh_retry_at = 0.0
_HEADERS = {"Accept": "application/json", "User-Agent": f"MusicGrabber/{VERSION}"}


def _state_path():
    directory = DB_PATH.parent / "zarz"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory.chmod(0o700)
    return directory / "tidal-session.json"


def _save(state):
    path = _state_path()
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".session-")
    try:
        with os.fdopen(fd, "w") as file:
            json.dump(state, file)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _load():
    try:
        state = json.loads(_state_path().read_text())
        if isinstance(state, dict):
            return state
    except (OSError, ValueError):
        pass
    return {"install_id": str(uuid.uuid4())}


def _expires(state):
    try:
        return datetime.fromisoformat(state.get("expires_at", "").replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError, AttributeError):
        return 0


def _sign(state, path, body):
    now = datetime.now(timezone.utc)
    stamp = now.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    nonce = secrets.token_hex(12)
    digest = hashlib.sha256(body).hexdigest()
    window = int(now.timestamp() // 300)
    derived = hmac.new(state["session_secret"].encode(),
                       f"{window}:{state['session_id']}".encode(), hashlib.sha256).digest()
    key = base64.urlsafe_b64encode(derived).rstrip(b"=")
    message = "\n".join(("ZARZ-HMAC-V1", "POST", "/v2" + path, "", digest,
                          stamp, nonce, state["session_id"], ZARZ_SESSION_SCOPE, "extension"))
    signature = base64.urlsafe_b64encode(hmac.new(key, message.encode(), hashlib.sha256).digest()).rstrip(b"=").decode()
    fields = {"Session": state["session_id"], "Timestamp": stamp, "Nonce": nonce,
              "Body-Sha256": digest, "Signature": signature,
              "App-Version": ZARZ_SESSION_SCOPE, "Platform": "extension"}
    return {"X-Zarz-" + key: value for key, value in fields.items()}


def _response(response):
    global _retry_at
    if response.status_code == 429:
        try:
            wait = max(ZARZ_AUTH_BACKOFF, int(response.headers.get("Retry-After", "300")))
        except ValueError:
            wait = ZARZ_AUTH_BACKOFF
        _retry_at = time.time() + wait
        raise RuntimeError(f"Zarz rate limit; waiting {wait} seconds before trying again")
    if response.status_code >= 400:
        # Do not include URLs, headers, or gateway payloads carrying live tokens.
        raise RuntimeError(f"Zarz refused the request (HTTP {response.status_code})")
    data = response.json()
    if not isinstance(data, dict):
        raise RuntimeError("Zarz returned an invalid response")
    return data


def _post(state, path, data, extra_headers=None):
    global _retry_at
    body = json.dumps(data, separators=(",", ":")).encode()
    headers = {**_HEADERS, **_sign(state, path, body),
               "Content-Type": "application/json", **(extra_headers or {})}
    response = httpx.post(ZARZ_API_URL + path, content=body, headers=headers,
                          timeout=TIMEOUT_ZARZ_HTTP)
    if response.status_code in (401, 428):
        try:
            error = response.json()
            code = str(error.get("code") or error.get("error") or "").lower()
        except (ValueError, AttributeError):
            code = ""
        if response.status_code == 428 or code in {
            "session_expired", "session_revoked", "invalid_session", "session_invalid",
            "session_not_found", "verification_required", "verify_required",
        }:
            _save({"install_id": state["install_id"]})
            _retry_at = max(_retry_at, time.time() + ZARZ_AUTH_BACKOFF)
    return _response(response)


def _browser_said(stderr):
    """The last few things the browser process complained about, for the log.

    Links are taken out first: one of them is the live verification page.
    """
    lines = [re.sub(r"\w+://\S+", "<link>", line).strip() for line in (stderr or "").splitlines()]
    return " | ".join([line for line in lines if line][-4:])[:600]


def _browser_grant(challenge_id):
    # SeleniumBase creates downloaded_files/ and lock files in its working
    # directory. Application code is read-only to the runtime user.
    with tempfile.TemporaryDirectory(prefix="musicgrabber-zarz-auth-") as workdir:
        root = str(Path(__file__).resolve().parent.parent)
        pythonpath = os.pathsep.join(filter(None, (root, os.environ.get("PYTHONPATH", ""))))
        env = {**os.environ, "ZARZ_CHALLENGE_ID": challenge_id, "PYTHONPATH": pythonpath}
        # Chrome dies on launch, silently, if it cannot write to its home
        # (GitLab #113: rootless Podman hands a user without an account the
        # read-only code directory). Lend it the scratch directory instead.
        if not os.access(env.get("HOME") or "/", os.W_OK):
            env["HOME"] = workdir
        process = subprocess.Popen(
            [sys.executable, "-m", "toolkit.zarz_auth"],
            env=env, cwd=workdir, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, start_new_session=True,
        )
        try:
            stdout, stderr = process.communicate(timeout=TIMEOUT_ZARZ_AUTH)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            _stdout, stderr = process.communicate()
            print(f"Zarz: the verification browser never finished; it last said: {_browser_said(stderr) or 'nothing'}")
            raise RuntimeError("Zarz browser verification timed out") from None
    reason = ""
    for line in reversed(stdout.splitlines()):
        try:
            result = json.loads(line)
        except ValueError:
            continue
        if not isinstance(result, dict):
            continue
        if process.returncode == 0 and result.get("grant"):
            return result["grant"]
        reason = reason or str(result.get("reason") or "")
    print(f"Zarz: browser verification failed: {reason or 'no reason given'}; "
          f"the browser last said: {_browser_said(stderr) or 'nothing'}")
    raise RuntimeError("Zarz browser verification failed; other sources can still be used")


def _session():
    global _retry_at, _refresh_retry_at
    if time.time() < _retry_at:
        raise RuntimeError("Zarz is cooling down after a failed verification or rate limit")
    state = _load()
    if state.get("session_secret") and state.get("session_id") and _expires(state) > time.time():
        if _expires(state) - time.time() < ZARZ_REFRESH_SKEW and time.time() >= _refresh_retry_at:
            try:
                refreshed = _post(state, "/session/refresh", {"install_id": state["install_id"]})
                state.update(refreshed)
                _save(state)
            except (httpx.HTTPError, RuntimeError, ValueError):
                _refresh_retry_at = time.time() + ZARZ_AUTH_BACKOFF
                if time.time() < _retry_at:
                    raise
                # An unsuccessful refresh does not invalidate the live session.
        return state
    try:
        _save({"install_id": state["install_id"]})
        bootstrap = _response(httpx.get(ZARZ_API_URL + "/bootstrap",
            params={"install_id": state["install_id"], "app_version": ZARZ_SESSION_SCOPE},
            headers=_HEADERS, timeout=TIMEOUT_ZARZ_HTTP))
        if not bootstrap.get("session_secret"):
            grant = _browser_grant(bootstrap["challenge_id"])
            bootstrap = _response(httpx.post(ZARZ_API_URL + "/session/exchange", json={
                "grant": grant, "install_id": state["install_id"],
                "app_version": ZARZ_SESSION_SCOPE, "platform": "extension",
            }, headers=_HEADERS, timeout=TIMEOUT_ZARZ_HTTP))
        if not all(bootstrap.get(key) for key in ("session_secret", "session_id", "expires_at")):
            raise RuntimeError("Zarz did not issue a usable session")
        state = {"install_id": state["install_id"], **bootstrap}
        _save(state)
        return state
    except Exception:
        _retry_at = max(_retry_at, time.time() + ZARZ_AUTH_BACKOFF)
        raise


def resolve_tidal(track_id):
    """One ticket, immediately used for the same track; never cached or reused."""
    with _lock:
        state = _session()
        ticket = _post(state, "/tickets", {
            "capability": "download_ticket", "provider": "tid",
            "resource_hash": hashlib.sha256(f"tid:track:{track_id}".encode()).hexdigest(),
        })
        ticket_id = ticket.get("ticket_id") or ticket.get("ticket")
        if not ticket_id:
            raise RuntimeError("Zarz did not issue a download ticket")
        return _post(state, "/dl/tid", {"id": str(track_id), "quality": "LOSSLESS"},
                     {"X-Zarz-Ticket": ticket_id})
