"""
MusicGrabber - Basic routes

The page itself, its favicon, the configuration the frontend boots with, and
the update check.
"""

import hmac
import os
from pathlib import Path

from downloads import name_templates
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, FileResponse

from core import oidc
from core.constants import VERSION, MUSIC_DIR
from core.db import db_conn
from core.middleware import CONTENT_SECURITY_POLICY
from core.settings import get_setting, get_setting_bool, get_singles_dir, get_playlists_dir
from core.updates import android_release, get_update_status
from routes.common import _app_path, _request_root_path


router = APIRouter()


def _static_cache_bust() -> str:
    """Cache-bust token for static assets.

    VERSION alone is not enough: within a (DEV) cycle the version stays put while
    the scripts and index.html change repeatedly, so the browser would happily
    serve a stale cached script against the same ?v=. We fold in the newest
    static-file mtime (set fresh by the Docker COPY on every build) so any change
    to the served files busts the cache, version bump or not.
    """
    try:
        static_dir = Path("static")
        files = [static_dir / "index.html", *static_dir.glob("**/*.js"), *static_dir.glob("**/*.mjs"), *static_dir.glob("**/*.css")]
        mtimes = [f.stat().st_mtime for f in files if f.exists()]
        stamp = int(max(mtimes)) if mtimes else 0
        return f"{VERSION}.{stamp}"
    except Exception:
        return VERSION


def page_shell(request: Request, name: str, headers: dict | None = None) -> HTMLResponse:
    """A page from static/ with its root path and cache-bust stamp filled in,
    so the browser fetches fresh files after an update."""
    html = Path("static", name).read_text(encoding="utf-8")
    html = html.replace("__ROOT_PATH__", _request_root_path(request))
    html = html.replace("__CACHE_BUST__", _static_cache_bust())
    return HTMLResponse(content=html, headers=headers)


@router.get("/", response_class=HTMLResponse)
def root(request: Request):
    """Serve the main UI"""
    return page_shell(request, "index.html")


# FastAPI's own viewer assets, kept on their major versions as FastAPI does.
_SWAGGER_JS = "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui-bundle.js"
_SWAGGER_CSS = "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui.css"
_REDOC_JS = "https://cdn.jsdelivr.net/npm/redoc@2/bundles/redoc.standalone.js"


def _api_docs_page(request: Request, viewer: str, bundle: str, stylesheet: str = "") -> HTMLResponse:
    """A public shell for an API viewer; the schema it shows is not public.

    A browser's address bar cannot send a login, so the page itself asks for
    nothing and static/js/api-docs.js fetches /openapi.json with whatever the
    main page signed in with, then hands the viewer the schema. Same idea as
    "/": the shell is public, what it loads from the API is not. No inline
    script, so the viewer's CDN is the only exception to the main policy, and
    it belongs to these two pages alone.
    """
    root = _request_root_path(request)
    style = f'<link rel="stylesheet" href="{stylesheet}">' if stylesheet else ""
    html = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Music Grabber - API</title>
<link rel="icon" href="{root}/static/favicon.png">
{style}
</head>
<body>
<div id="api-docs" data-viewer="{viewer}" data-openapi="{_app_path("/openapi.json", request)}" data-home="{root}/"></div>
<script src="{bundle}"></script>
<script src="{root}/static/js/api-docs.js?v={_static_cache_bust()}"></script>
</body>
</html>"""
    policy = CONTENT_SECURITY_POLICY.replace(
        "script-src 'self';", "script-src 'self' https://cdn.jsdelivr.net;",
    ).replace("https://cdnjs.cloudflare.com", "https://cdnjs.cloudflare.com https://cdn.jsdelivr.net")
    if viewer == "redoc":
        # ReDoc parses the schema in its own Blob worker. The main UI needs no workers.
        policy += "; worker-src blob:"
    return HTMLResponse(html, headers={"Content-Security-Policy": policy})


@router.get("/docs", include_in_schema=False)
def api_docs(request: Request):
    return _api_docs_page(request, "swagger", _SWAGGER_JS, _SWAGGER_CSS)


@router.get("/redoc", include_in_schema=False)
def redoc(request: Request):
    return _api_docs_page(request, "redoc", _REDOC_JS)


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
            user = get_session_user(token)
            if user:
                # /api/config is public, so auth middleware has not populated state.
                request.state.user_id = user["id"]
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
    singles_example += "/" + "/".join(name_templates.render(
        name_templates.singles_template(), name_templates.EXAMPLE_VALUES)) + ".flac"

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
        config = {
            "version": VERSION,
            "root_path": _request_root_path(request),
            "auth_required": bool(api_key),
            "auth_mode": "session",
            "users_exist": users_exist,
        }
        # The login screen is the only thing that reads these, and it cannot
        # render a working SSO button without them. Installs that never turned
        # SSO on must keep returning exactly the pre-login payload upstream does,
        # so the keys are added only when they mean something.
        if oidc.is_enabled():
            config["oidc_enabled"] = True
            config["oidc_button_label"] = oidc.button_label()
        return config

    default_convert_audio = get_setting_bool("default_convert_audio", False)
    config = {
        "version": VERSION,
        "listen_addr": os.getenv("LISTEN_ADDR") or "0.0.0.0",  # nosec B104 (reporting the default, not binding it)
        "player_type": get_setting("player_type", "native", user_id=getattr(request.state, "user_id", None)),
        "player_enabled": get_setting_bool("player_enabled", True, user_id=getattr(request.state, "user_id", None)),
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
    # Same rule as the pre-login payload: no oidc keys unless SSO is on.
    if oidc.is_enabled():
        config["oidc_enabled"] = True
        config["oidc_button_label"] = oidc.button_label()
    return config


@router.get("/api/update-check")
def update_check(android: bool = False):
    """Is there a newer release than the one running? Cached; see updates.py."""
    status = get_update_status()
    if android:
        status["android"] = android_release()
    return status
