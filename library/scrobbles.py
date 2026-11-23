"""
MusicGrabber - External scrobbling

Native's counted plays, passed on to ListenBrainz and Last.fm for the accounts
that have connected them. library/play_history.py decides what counts as a play
and keeps our own record; this only forwards what it recorded.

Nothing is sent from the request that reported the play. Each listen goes into
the `scrobble_queue` outbox, one row per connected service, and a single
background worker delivers it, so ListenBrainz having a bad week costs a few
rows of waiting rather than a lost listen or a stuck player. A listen that
cannot be delivered is retried on a widening schedule and dropped after
SCROBBLE_MAX_AGE_DAYS, the point past which Last.fm ignores scrobbles anyway.

Only plays from the moment an account connects are sent: the outbox is filled
when a play is recorded, never from the history.
"""

import json
import re
import threading
import time
from pathlib import Path

from core.constants import (
    SCROBBLE_BATCH_SIZE, SCROBBLE_MAX_AGE_DAYS, SCROBBLE_RETRY_SECONDS, SCROBBLE_TICK_SECONDS,
)
from core.db import db_conn
from core.settings import get_private_account_settings, get_setting
from core.utils import authoritative_audio_file, spawn_daemon_thread
from metadata.tags import read_musicbrainz_tags
from toolkit import lastfm, listenbrainz

SERVICES = ("listenbrainz", "lastfm")

_MBID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_MBID_SPLIT_RE = re.compile(r"[;/,\s]+")

_wake = threading.Event()
_start_lock = threading.Lock()
_started = False


# =============================================================================
# Who is connected to what
# =============================================================================

def lastfm_available() -> bool:
    """Whether the install has a Last.fm API key and secret, without which nobody connects."""
    return bool(get_setting("lastfm_api_key", "") and get_setting("lastfm_api_secret", ""))


def connected_services(user_id: str | None) -> list[str]:
    """The services this account sends listens to."""
    services = []
    if get_setting("listenbrainz_token", "", user_id=user_id):
        services.append("listenbrainz")
    if lastfm_available() and get_setting("lastfm_session_key", "", user_id=user_id):
        services.append("lastfm")
    return services


def listenbrainz_credentials(user_id: str | None) -> tuple[str, str]:
    """Read the token and server together so a save cannot mix two connections."""
    token, url = get_private_account_settings(user_id, "listenbrainz_token", "listenbrainz_url")
    return token, url


# =============================================================================
# Into the outbox
# =============================================================================

def _mbids(values) -> list[str]:
    """Valid MusicBrainz IDs from tag values, in order, without repeats.

    Taggers disagree about multiple artists in one field (separate values, or
    joined with "/" or ";"), and either service refuses a listen whose IDs are
    malformed, so anything that is not a lowercase UUID is left out."""
    found = []
    for value in values or []:
        for part in _MBID_SPLIT_RE.split(str(value).strip().lower()):
            if _MBID_RE.match(part) and part not in found:
                found.append(part)
    return found


def listen_item(track: dict, listened_seconds: float, tags: dict | None = None,
                now: float | None = None) -> dict:
    """What gets queued: the tags as they were when it played, the moment it
    started (both services want the start, and the report arrives part way
    through), and the MusicBrainz IDs the file carries, if any."""
    now = time.time() if now is None else now
    tags = tags or {}
    item = {
        "artist": (track.get("artist") or "").strip(),
        "title": (track.get("title") or "").strip(),
        "album": (track.get("album") or "").strip(),
        "duration": float(track.get("duration") or 0.0),
        "listened_at": int(now - max(0.0, float(listened_seconds))),
    }
    recording = _mbids(tags.get("musicbrainz_trackid"))
    release = _mbids(tags.get("musicbrainz_albumid"))
    artists = _mbids(tags.get("musicbrainz_artistid"))
    if recording:
        item["recording_mbid"] = recording[0]
    if release:
        item["release_mbid"] = release[0]
    if artists:
        item["artist_mbids"] = artists
    return item


def enqueue(user_id: str | None, track: dict, listened_seconds: float,
            file_path: Path | None = None, played_at: float | None = None) -> int:
    """Queue one counted play for every service this account has connected.
    Returns how many rows went in, which is usually none.

    played_at is when the play was reported, for one heard offline and sent
    later; both services then get the moment it really started."""
    services = connected_services(user_id)
    if not services:
        return 0
    # Neither service takes a listen without an artist and a title.
    if not ((track.get("artist") or "").strip() and (track.get("title") or "").strip()):
        return 0
    audio_file = authoritative_audio_file(str(file_path), user_id=user_id) if file_path else None
    tags = read_musicbrainz_tags(audio_file) if audio_file else {}
    payload = json.dumps(listen_item(track, listened_seconds, tags, now=played_at))
    with db_conn() as conn:
        conn.executemany(
            "INSERT INTO scrobble_queue (user_id, service, payload) VALUES (?, ?, ?)",
            [(user_id, service, payload) for service in services],
        )
        conn.commit()
    wake()
    return len(services)


def forget(user_id: str | None, service: str | None = None) -> int:
    """Drop an account's waiting listens, for one service or all of them."""
    with db_conn() as conn:
        if service:
            deleted = conn.execute(
                "DELETE FROM scrobble_queue WHERE user_id IS ? AND service = ?", (user_id, service)
            ).rowcount
        else:
            deleted = conn.execute("DELETE FROM scrobble_queue WHERE user_id IS ?", (user_id,)).rowcount
        conn.commit()
    return deleted


def status(user_id: str | None) -> dict:
    """What Settings shows: connected or not, as whom, and what is waiting."""
    with db_conn() as conn:
        pending = dict(conn.execute(
            "SELECT service, COUNT(*) FROM scrobble_queue WHERE user_id IS ? GROUP BY service", (user_id,)
        ).fetchall())
        errors = {}
        # Oldest first, so the newest error is the one left standing.
        for service, error in conn.execute(
            "SELECT service, last_error FROM scrobble_queue WHERE user_id IS ? AND last_error != '' ORDER BY id",
            (user_id,),
        ).fetchall():
            errors[service] = error
    return {
        "listenbrainz": {
            "connected": bool(get_setting("listenbrainz_token", "", user_id=user_id)),
            "user": get_setting("listenbrainz_user", "", user_id=user_id),
            "server": get_setting("listenbrainz_url", "", user_id=user_id),
            "pending": pending.get("listenbrainz", 0),
            "error": errors.get("listenbrainz", ""),
        },
        "lastfm": {
            "available": lastfm_available(),
            "connected": bool(get_setting("lastfm_session_key", "", user_id=user_id)),
            "user": get_setting("lastfm_user", "", user_id=user_id),
            "pending": pending.get("lastfm", 0),
            "error": errors.get("lastfm", ""),
        },
    }


# =============================================================================
# Out of the outbox
# =============================================================================

def _send(service: str, user_id: str | None, items: list[dict]) -> tuple[str, str]:
    """Deliver listens with the account's current credentials. "gone" means the
    account has since disconnected, so the listens are no longer wanted."""
    if service == "listenbrainz":
        token, url = listenbrainz_credentials(user_id)
        if not token:
            return "gone", ""
        problem = listenbrainz.check_url(url)
        if problem:
            return "retry", problem
        return listenbrainz.submit(token, items, url)
    if service == "lastfm":
        key, secret = get_setting("lastfm_api_key", ""), get_setting("lastfm_api_secret", "")
        session_key = get_setting("lastfm_session_key", "", user_id=user_id)
        if not session_key:
            return "gone", ""
        if not (key and secret):
            return "retry", "Last.fm is waiting for an admin to set its API key and shared secret."
        return lastfm.scrobble(key, secret, session_key, items)
    return "gone", ""


def _settle(rows: list[tuple], outcome: str, message: str) -> None:
    """Act on an outcome for these (id, payload, attempts) rows."""
    ids = [row[0] for row in rows]
    with db_conn() as conn:
        if outcome == "retry":
            for row_id, _payload, attempts in rows:
                wait = SCROBBLE_RETRY_SECONDS[min(attempts, len(SCROBBLE_RETRY_SECONDS) - 1)]
                conn.execute(
                    """UPDATE scrobble_queue SET attempts = attempts + 1, last_error = ?,
                       next_attempt_at = datetime('now', ?) WHERE id = ?""",
                    (message, f"+{int(wait)} seconds", row_id),
                )
        else:  # ok, rejected, gone: none of them is coming back
            conn.executemany("DELETE FROM scrobble_queue WHERE id = ?", [(row_id,) for row_id in ids])
        conn.commit()
    if outcome == "rejected":
        print(f"Scrobbling: dropped {len(ids)} listen(s) the service refused: {message}")


def _send_group(user_id: str | None, service: str) -> int:
    """Deliver everything due for one account and service. Returns how many went."""
    delivered = 0
    while True:
        with db_conn() as conn:
            rows = conn.execute(
                """SELECT id, payload, attempts FROM scrobble_queue
                   WHERE user_id IS ? AND service = ? AND next_attempt_at <= datetime('now')
                   ORDER BY id LIMIT ?""",
                (user_id, service, SCROBBLE_BATCH_SIZE),
            ).fetchall()
        if not rows:
            return delivered
        outcome, message = _send(service, user_id, [json.loads(row[1]) for row in rows])
        if outcome == "rejected" and len(rows) > 1:
            # One bad listen should not sink the rest: send them one at a time.
            for index, row in enumerate(rows):
                single, single_message = _send(service, user_id, [json.loads(row[1])])
                _settle([row], single, single_message)
                delivered += single == "ok"
                if single == "retry":
                    # The service has stopped listening; the rest wait with this one.
                    _settle(rows[index + 1:], "retry", single_message)
                    return delivered
            continue
        _settle(rows, outcome, message)
        if outcome == "retry":
            return delivered
        delivered += len(rows) if outcome == "ok" else 0


def _drop_expired() -> int:
    with db_conn() as conn:
        dropped = conn.execute(
            "DELETE FROM scrobble_queue WHERE created_at < datetime('now', ?)",
            (f"-{int(SCROBBLE_MAX_AGE_DAYS)} days",),
        ).rowcount
        conn.commit()
    if dropped:
        print(f"Scrobbling: gave up on {dropped} listen(s) older than {SCROBBLE_MAX_AGE_DAYS} days")
    return dropped


def send_due() -> int:
    """One pass over the outbox: everything due, per account and service."""
    _drop_expired()
    with db_conn() as conn:
        groups = conn.execute(
            "SELECT DISTINCT user_id, service FROM scrobble_queue WHERE next_attempt_at <= datetime('now')"
        ).fetchall()
    delivered = 0
    for user_id, service in groups:
        try:
            delivered += _send_group(user_id, service)
        except Exception as exc:
            print(f"Scrobbling to {service} failed: {type(exc).__name__}: {exc}")
    return delivered


def wake() -> None:
    """Tell the worker there is something new, rather than waiting for its next tick."""
    _wake.set()


def _run() -> None:
    while True:
        # Cleared before the pass, so a listen queued during it wakes the next one.
        _wake.clear()
        try:
            send_due()
        except Exception as exc:
            print(f"Scrobbling pass failed: {type(exc).__name__}: {exc}")
        _wake.wait(SCROBBLE_TICK_SECONDS)


def start_worker() -> None:
    """Start the outbox worker, once."""
    global _started
    with _start_lock:
        if _started:
            return
        _started = True
    spawn_daemon_thread(_run)
