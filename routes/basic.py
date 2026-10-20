"""
MusicGrabber - Basic routes

The page itself, its favicon, the configuration the frontend boots with, and
the update check.
"""

import hmac
import os
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, FileResponse

from core.constants import VERSION, MUSIC_DIR
from core.db import db_conn
from core.settings import get_setting, get_setting_bool, get_singles_dir, get_playlists_dir
from core.updates import get_update_status
from routes.common import _request_root_path


router = APIRouter()


def _static_cache_bust() -> str:
    """Cache-bust token for static assets.

    VERSION alone is not enough: within a (DEV) cycle the version stays put while
    app.js / index.html change repeatedly, so the browser would happily serve a
    stale cached app.js against the same ?v=. We fold in the newest static-file
    mtime (set fresh by the Docker COPY on every build) so any change to the
    served files busts the cache, version bump or not.
    """
    try:
        static_dir = Path("static")
        names = ("app.js", "index.html", "release-notes.js", "style.css", "quips.js")
        mtimes = [(static_dir / n).stat().st_mtime for n in names if (static_dir / n).exists()]
        stamp = int(max(mtimes)) if mtimes else 0
        return f"{VERSION}.{stamp}"
    except Exception:
        return VERSION


@router.get("/", response_class=HTMLResponse)
def root(request: Request):
    """Serve the main UI"""
    html = Path("static/index.html").read_text(encoding="utf-8")
    root_path = _request_root_path(request)
    html = html.replace("__ROOT_PATH__", root_path)
    # Cache-bust static assets so browser fetches fresh files after an update
    html = html.replace("__CACHE_BUST__", _static_cache_bust())
    return HTMLResponse(content=html)


@router.get("/favicon.ico", include_in_schema=False)
def favicon():
    return FileResponse("static/favicon.png", media_type="image/png")

def _is_volume_mounted() -> bool:
    """Check if the configured music directory appears to be a mounted volume.

    Compares device IDs: if the music dir is on a different device than /,
    it's likely a mounted volume. This helps detect misconfigured setups
    where users forgot to mount their music directory.
    """
    try:
        configured_music_dir = Path(get_setting("music_dir", str(MUSIC_DIR)))
        root_stat = os.stat("/")
        music_stat = os.stat(configured_music_dir)
        # Different device ID means it's a mount point
        return root_stat.st_dev != music_stat.st_dev
    except OSError:
        # Can't stat, assume it's fine
        return True


def _caller_is_authenticated(request: Request, api_key: str) -> bool:
    """A valid session token or API key on a route the middleware leaves public."""
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        token = auth_header[7:].strip()
        if token:
            from core.auth import get_session_user
            if get_session_user(token):
                return True
    request_key = request.headers.get("x-api-key", "")
    return bool(api_key and request_key and hmac.compare_digest(request_key, api_key))


@router.get("/api/config")
def get_config(request: Request):
    """Expose server configuration and version for the UI.

    Public, because the login screen needs it. Before login, on an install that
    asks for one, that means only what the login screen needs: not the music
    folder, not the listen address. The full payload follows once authenticated.
    """
    api_key = get_setting("api_key", "")
    organise_by_artist = get_setting_bool("organise_by_artist", True)
    configured_music_dir = Path(get_setting("music_dir", str(MUSIC_DIR)))
    singles_dir = get_singles_dir()
    playlists_dir = get_playlists_dir()

    # Build human-readable example paths relative to the music root so the
    # frontend can show the user exactly where their files will land.
    try:
        singles_example = str(singles_dir.relative_to(configured_music_dir))
    except ValueError:
        singles_example = str(singles_dir)
    if organise_by_artist:
        singles_example += "/Artist Name"
    singles_example += "/Track Title.flac"

    playlists_example = None
    if playlists_dir:
        try:
            pl_rel = str(playlists_dir.relative_to(configured_music_dir))
        except ValueError:
            pl_rel = str(playlists_dir)
        playlists_example = f"{pl_rel}/Playlist Name/Artist - Title.flac"

    with db_conn() as conn:
        user_count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    # Multi-user mode kicks in only when there are 2+ accounts. A single-user
    # install with one account (the owner) stays login-free, same as no-account mode.
    users_exist = user_count >= 2

    if (users_exist or api_key) and not _caller_is_authenticated(request, api_key):
        return {
            "version": VERSION,
            "root_path": _request_root_path(request),
            "auth_required": bool(api_key),
            "auth_mode": "session",
            "users_exist": users_exist,
        }

    default_convert_audio = get_setting_bool("default_convert_audio", False)
    return {
        "version": VERSION,
        "listen_addr": os.getenv("LISTEN_ADDR") or "0.0.0.0",
        "listen_port": int(os.getenv("LISTEN_PORT") or "8080"),
        "default_convert_audio": default_convert_audio,
        # Compatibility for pre-v4 browsers and API clients. The stored setting and
        # its column have both been renamed; this key is emitted purely so an older
        # cached frontend or a third-party script does not lose its footing.
        "default_convert_to_flac": default_convert_audio,
        "audio_format": get_setting("audio_format", "opus"),
        "playlists_subdir": get_setting("playlists_subdir", ""),
        "organise_by_artist": organise_by_artist,
        "singles_path_example": singles_example,
        "playlists_path_example": playlists_example,
        "music_dir": get_setting("music_dir", str(MUSIC_DIR)),
        "root_path": _request_root_path(request),
        "auth_required": bool(api_key),
        "auth_mode": "session",
        "users_exist": users_exist,
        "volume_mounted": _is_volume_mounted(),
        "singles_only_mode": get_setting_bool("singles_only_mode", False),
    }


@router.get("/api/update-check")
def update_check():
    """Is there a newer release than the one running? Cached; see updates.py."""
    return get_update_status()
