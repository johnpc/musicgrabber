"""
MusicGrabber - Check my config

The Settings tab's "Check my config" button, and the smaller check Save runs on
whatever it just changed. Every saved connection gets the test its own Test
button runs. The sources say which connections they need, so a source switched
on with nothing behind it, or set up and switched off, is said out loud rather
than discovered at the first album. The music folder and the notification
channels are checked too, without downloading or sending anything.
"""

import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from fastapi import APIRouter, Request
import httpx

import sources
from core.constants import MUSIC_DIR, TIMEOUT_HTTP_REQUEST
from core.models import ConfigCheckRequest
from core.notifications import check_email_login
from core.settings import (
    _get_typed_setting, get_albums_dir, get_playlists_dir, get_setting, get_singles_dir,
)
from routes import connection_tests as tests
from downloads.staging import staging_refusal
from library import library_mount
from routes.basic import _is_volume_mounted
from routes.common import _forbid_peons
from search.servicecheck import health_snapshot


router = APIRouter()

# The DB pool holds eight connections; a check borrows one only to read a setting.
_MAX_WORKERS = 8

# Each connection the Settings tab can Test: its name, the saved settings that
# mean somebody has started setting it up, its Test handler (asked with no form
# values, so it tests what is saved), and whether it is an admin's to check.
_SERVICES = {
    "slskd": ("Soulseek (slskd)", ("slskd_url",), tests.test_slskd_connection, True),
    "prowlarr": ("Prowlarr", ("prowlarr_url", "prowlarr_api_key"), tests.test_prowlarr_connection, True),
    "sabnzbd": ("SABnzbd", ("sabnzbd_url", "sabnzbd_api_key"), tests.test_sabnzbd_connection, True),
    "qbittorrent": ("qBittorrent", ("qbittorrent_url",), tests.test_qbittorrent_connection, True),
    "navidrome": ("Navidrome", ("navidrome_url",), tests.test_navidrome_connection, False),
    "jellyfin": ("Jellyfin", ("jellyfin_url", "jellyfin_api_key"), tests.test_jellyfin_connection, False),
    "plex": ("Plex", ("plex_url", "plex_token"), tests.test_plex_connection, False),
    "lidarr": ("Lidarr", ("lidarr_url", "lidarr_api_key"), tests.test_lidarr_connection, False),
    "listenbrainz": ("ListenBrainz", ("listenbrainz_token",), tests.test_listenbrainz_connection, False),
    "youtube-cookies": ("YouTube cookies", ("youtube_cookies",), tests.test_youtube_cookies, False),
    "spotify-cookies": ("Spotify cookies", ("spotify_cookies",), tests.test_spotify_cookies, False),
}

_CHANNEL_KEYS = ("apprise_url", "telegram_webhook_url", "smtp_host", "webhook_url")


def _names(labels: list[str]) -> str:
    """'A', 'A and B', 'A, B, and C'."""
    if len(labels) < 3:
        return " and ".join(labels)
    return f"{', '.join(labels[:-1])}, and {labels[-1]}"


def _sentence(*parts: str) -> str:
    return " ".join(part.strip().rstrip(".") + "." for part in parts if part and part.strip())


def _writable(path: Path) -> bool:
    """Writable now, or creatable on first use from the nearest folder that exists."""
    while not path.exists() and path != path.parent:
        path = path.parent
    return os.access(path, os.W_OK | os.X_OK)


# ---------------------------------------------------------------------------
# The checks. Each returns {"status", "message", ...} or None for nothing to
# say. Status is ok, warn, error, or off (not set up, which is not a fault).
# ---------------------------------------------------------------------------

def _music(request: Request) -> dict:
    music_dir = Path(get_setting("music_dir", str(MUSIC_DIR)))
    if not music_dir.is_dir():
        return {"status": "error", "message": _sentence(
            f"{music_dir} does not exist inside the container",
            "Mount your music library there; see Installation in the guide")}
    if not os.access(music_dir, os.W_OK | os.X_OK):
        return {"status": "error", "message": _sentence(
            f"MusicGrabber runs as UID {os.getuid()} and cannot write to {music_dir}",
            "Set PUID and PGID to the library's owner, or fix the folder's permissions")}
    missing = library_mount.status(with_source=request.state.is_admin)
    if missing:
        return {"status": "error", "message": _sentence(
            missing["message"], "Downloads and watched refreshes wait until it is back",
            "If a network share mounted after the container started, restart the container")}
    stuck = staging_refusal(music_dir)
    if stuck:
        return {"status": "error", "message": _sentence(stuck)}
    if not _is_volume_mounted():
        return {"status": "warn", "message": _sentence(
            f"{music_dir} is inside the container rather than mounted from your server",
            "Downloads will vanish when the container is recreated")}
    return {"status": "ok", "message": f"{music_dir} is mounted and writable"}


def _folders(request: Request) -> dict:
    user_id = request.state.user_id
    folders = [("Singles", get_singles_dir(user_id)), ("Albums", get_albums_dir(user_id))]
    playlists = get_playlists_dir(user_id)
    if playlists:
        folders.append(("Playlists", playlists))
    stuck = [f"{name} ({path})" for name, path in folders if not _writable(path)]
    if stuck:
        return {"status": "error", "message": f"MusicGrabber cannot write to {_names(stuck)}"}
    return {"status": "ok", "message": f"{_names([name for name, _ in folders])} folders are writable"}


def _auto_import(request: Request) -> dict | None:
    value = (get_setting("auto_import_dir", "", user_id=request.state.user_id) or "").strip()
    if not value:
        return None
    if not Path(value).is_dir():
        return {"status": "error", "message": f"{value} is not visible inside the container; check the mount"}
    if not os.access(value, os.W_OK | os.X_OK):
        return {"status": "error", "message": f"MusicGrabber cannot write to {value}"}
    return {"status": "ok", "message": f"Finished downloads are copied to {value}"}


def _sources(_request: Request) -> dict:
    switched_on = [entry for entry in health_snapshot() if entry["enabled"]]
    unwell = [entry for entry in switched_on if entry["healthy"] is False or not entry["available"]]
    if not unwell:
        return {"status": "ok", "message": f"All {len(switched_on)} switched-on sources are answering"}
    parked = "; ".join(f"{entry['label']}: {entry['reason'] or 'parked'}" for entry in unwell)
    return {"status": "warn", "message": _sentence(
        parked, "Parked sources are re-checked on their own, and Re-check on the Tracks tab tries now")}


def _service(service_id: str, request: Request) -> dict:
    label, keys, test, admin_only = _SERVICES[service_id]
    user_id = None if admin_only else request.state.user_id
    needed_by = [source for source in sources.SOURCES.values() if service_id in source.services]
    switched_on = [source.label for source in needed_by if source.enabled()]
    is_are = "is" if len(switched_on) == 1 else "are"

    if not any(get_setting(key, "", user_id=user_id) for key in keys):
        if switched_on:
            return {"status": "error", "message": _sentence(
                f"{_names(switched_on)} {is_are} switched on in Search Sources, but {label} is not set up",
                "Nothing can download that way until it is")}
        return {"status": "off", "message": "Not set up"}

    result = test(request)
    status = "error" if not result.get("success") else "warn" if result.get("warning") else "ok"
    message = result.get("message", "")
    extra = {}
    if service_id == "navidrome":
        # Passed on as the Test button gets them, so the page shows the hint the same way.
        extra = {"real_path": result.get("real_path"), "real_path_hint": result.get("real_path_hint")}
        if status == "ok" and result.get("real_path") is False:
            status = "warn"
    if service_id == "listenbrainz" and result.get("saved"):
        extra = {"user": result["user"], "saved": True}
    if needed_by and not switched_on:
        unused = [source.label for source in needed_by]
        message = _sentence(message, f"But {_names(unused)} {'is' if len(unused) == 1 else 'are'} "
                                     "switched off in Search Sources, so nothing uses it")
        if status == "ok":
            status = "warn"
    return {"status": status, "message": message, **extra}


def _apprise(request: Request) -> dict:
    url = get_setting("apprise_url", "", user_id=request.state.user_id)
    if not url:
        return {"status": "off", "message": "Not set up"}
    try:
        import apprise
    except ImportError:
        return {"status": "error", "message": "The Apprise library is missing; rebuild the image"}
    notifier = apprise.Apprise()
    if not notifier.add(url):
        return {"status": "error", "message": "Apprise does not recognise that URL; check it against Apprise's documentation"}
    service = getattr(notifier[0], "service_name", "") or "a service it knows"
    return {"status": "ok", "message": f"Apprise recognises it as {service}. Nothing was sent; Test Apprise sends a real one"}


def _telegram(request: Request) -> dict:
    url = get_setting("telegram_webhook_url", "", user_id=request.state.user_id)
    if not url:
        return {"status": "off", "message": "Not set up"}
    parts = urlsplit(url)
    bot = re.match(r"^/bot([^/]+)/", parts.path)
    chat_id = parse_qs(parts.query).get("chat_id", [""])[0]
    if parts.scheme not in ("http", "https") or not bot:
        return {"status": "warn", "message": _sentence(
            "That does not look like https://api.telegram.org/bot<token>/sendMessage?chat_id=<id>",
            "It cannot be checked without sending to it")}
    if not chat_id:
        return {"status": "error", "message": "The URL has no chat_id, so Telegram will not know where to send"}
    try:
        resp = httpx.get(f"{parts.scheme}://{parts.netloc}/bot{bot.group(1)}/getChat",
                         params={"chat_id": chat_id}, timeout=TIMEOUT_HTTP_REQUEST)
        data = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        return {"status": "error", "message": f"Could not reach Telegram ({type(exc).__name__})"}
    if data.get("ok"):
        chat = data.get("result") or {}
        name = chat.get("title") or chat.get("username") or chat.get("first_name") or chat_id
        return {"status": "ok", "message": f"The bot can reach {name}. Nothing was sent"}
    if resp.status_code == 401:
        return {"status": "error", "message": "Telegram rejected the bot token"}
    if "chat not found" in (data.get("description") or "").lower():
        return {"status": "error", "message": "The bot cannot see that chat; send the bot a message first, then check the chat_id"}
    return {"status": "error", "message": f"Telegram said: {data.get('description') or resp.status_code}"}


def _email(request: Request) -> dict:
    user_id = request.state.user_id
    if not get_setting("smtp_host", "", user_id=user_id):
        return {"status": "off", "message": "Not set up"}
    ok, message = check_email_login(**{
        key: _get_typed_setting(key, user_id=user_id)
        for key in ("smtp_host", "smtp_port", "smtp_user", "smtp_pass", "smtp_from", "smtp_to", "smtp_tls")
    })
    return {"status": "ok" if ok else "error", "message": message}


def _webhook(request: Request) -> dict:
    url = get_setting("webhook_url", "", user_id=request.state.user_id)
    if not url:
        return {"status": "off", "message": "Not set up"}
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return {"status": "error", "message": "That is not an http:// or https:// URL"}
    return {"status": "ok", "message": _sentence(
        "Looks like a proper URL",
        "A webhook cannot be checked without sending to it, so the first real notification is its test")}


def _notify(request: Request) -> dict | None:
    user_id = request.state.user_id
    if not any(get_setting(key, "", user_id=user_id) for key in _CHANNEL_KEYS):
        return None
    notify_on = get_setting("notify_on", "playlists,bulk,errors", user_id=user_id) or ""
    ticked = [word.strip() for word in notify_on.split(",") if word.strip()]
    if not ticked:
        return {"status": "warn", "message": "A channel is set up, but nothing is ticked under Notify on, so nothing will ever be sent"}
    return {"status": "ok", "message": f"Notifying on {_names(ticked)}"}


# id -> (label, check, admin only, the setting keys whose saving re-runs it, by
# prefix), in the order the panel lists them. A connection is re-run by its own
# settings (slskd_url, slskd_pass...); a source's on/off switch re-runs the
# connections that source needs, which _checks_for works out from the source.
_CHECKS = {
    "music": ("Music folder", _music, False, ()),
    "folders": ("Library folders", _folders, False, ("singles_subdir", "playlists_subdir", "albums_subdir")),
    "auto-import": ("Music import folder", _auto_import, False, ("auto_import_dir",)),
    "sources": ("Sources", _sources, True, ()),
    **{sid: (label, partial(_service, sid), admin_only, (sid.replace("-", "_"),))
       for sid, (label, _keys, _test, admin_only) in _SERVICES.items()},
    "notify": ("Notification triggers", _notify, False, ("notify_on", *_CHANNEL_KEYS)),
    "apprise": ("Apprise", _apprise, False, ("apprise_url",)),
    "telegram": ("Telegram", _telegram, False, ("telegram_webhook_url",)),
    "email": ("Email", _email, False, ("smtp_",)),
    "webhook": ("Webhook", _webhook, False, ("webhook_url",)),
}


def _checks_for(changed: list[str]) -> set[str]:
    """The checks a Save of these setting keys should re-run."""
    wanted = {check_id for check_id, (*_rest, watches) in _CHECKS.items()
              if watches and any(key.startswith(watches) for key in changed)}
    for key in changed:
        if key.startswith("source_") and key.endswith("_enabled"):
            source = sources.get(key[len("source_"):-len("_enabled")])
            if source:
                wanted.update(source.services)
    return wanted


def _run(check_id: str, request: Request) -> dict | None:
    label, check, _admin_only, _watches = _CHECKS[check_id]
    try:
        found = check(request)
    except Exception as exc:
        print(f"Config check {check_id} failed: {type(exc).__name__}: {exc}")
        found = {"status": "error", "message": "The check itself failed; see the server logs"}
    return {"id": check_id, "label": label, **found} if found else None


@router.post("/api/settings/check")
def check_config(http_request: Request, body: ConfigCheckRequest = None):
    """Check my config: every saved setting that can be checked, all at once.
    Save sends `changed`, the keys it has just saved, and gets only their checks."""
    _forbid_peons(http_request)
    only = _checks_for(body.changed) if body and body.changed is not None else None
    wanted = [
        check_id for check_id, (_label, _check, admin_only, _watches) in _CHECKS.items()
        if (http_request.state.is_admin or not admin_only) and (only is None or check_id in only)
    ]
    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=_MAX_WORKERS) as pool:
        found = list(pool.map(lambda check_id: _run(check_id, http_request), wanted))
    return {
        "checks": [item for item in found if item],
        "elapsed": round(time.monotonic() - started, 1),
    }
