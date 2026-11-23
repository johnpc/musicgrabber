"""
MusicGrabber - Connection test routes

The Settings tab's "Test" buttons: slskd, Prowlarr, SABnzbd, Navidrome,
Jellyfin, Plex, Lidarr, ListenBrainz, cookies and notifications, each answering whether it can actually talk to the
thing it is configured for.
"""

import os
import subprocess
import tempfile
from pathlib import Path

from fastapi import APIRouter, Request
import httpx

from core.constants import COOKIES_FILE, TIMEOUT_YTDLP_INFO
from core.models import (
    TestSlskdRequest, TestProwlarrRequest, TestSabnzbdRequest, TestQbittorrentRequest, TestNavidromeRequest, TestJellyfinRequest, TestPlexRequest,
    TestLidarrRequest, TestYouTubeCookiesRequest, TestAppriseRequest, TestEmailRequest,
    TestSpotifyCookiesRequest, TestListenbrainzRequest,
)
from core.notifications import send_test_email
from core.settings import get_setting, _get_typed_setting, _is_env_override, set_account_settings
from routes.common import _forbid_peons, _require_admin
from core.utils import subsonic_auth_params
from downloads.media_servers import jellyfin_auth_headers
from library.scrobbles import listenbrainz_credentials
from toolkit import listenbrainz, prowlarr, qbittorrent, sabnzbd
from toolkit.ytdlp import (
    _has_valid_cookie_entries, _cookie_lines_for_domain_check, _is_ytdlp_403,
    get_cookies_expiry,
)


router = APIRouter()


@router.post("/api/settings/test/slskd")
def test_slskd_connection(http_request: Request, body: TestSlskdRequest = None):
    """Test connection to slskd server. Uses form values if provided, otherwise saved settings."""
    _require_admin(http_request)
    url = (body.url if body and body.url else None) or _get_typed_setting("slskd_url")
    user = (body.username if body and body.username else None) or _get_typed_setting("slskd_user")
    password = (body.password if body and body.password else None) or _get_typed_setting("slskd_pass")
    downloads_path = (body.downloads_path if body and body.downloads_path else None) or _get_typed_setting("slskd_downloads_path")

    if not url:
        return {"success": False, "message": "slskd URL not configured"}

    try:
        with httpx.Client(timeout=10) as client:
            auth_response = client.post(
                f"{url.rstrip('/')}/api/v0/session",
                json={"username": user, "password": password}
            )
            if auth_response.status_code == 200:
                if not downloads_path:
                    return {
                        "success": True,
                        "warning": True,
                        "message": "Connected to slskd. Search works. For downloads to import, slskd and MusicGrabber must point at the same folder on your server: mount slskd's completed-downloads directory into MusicGrabber at the same path, then enter that path in the field below. The Soulseek section of the guide has a step-by-step example.",
                    }
                path = Path(downloads_path).expanduser()
                if not path.exists():
                    return {
                        "success": True,
                        "warning": True,
                        "message": f"Connected to slskd, but downloads path is not visible to MusicGrabber: {downloads_path}",
                    }
                if not path.is_dir():
                    return {
                        "success": True,
                        "warning": True,
                        "message": f"Connected to slskd, but downloads path is not a directory: {downloads_path}",
                    }
                return {"success": True, "message": "Connected to slskd and downloads path is accessible"}
            else:
                return {"success": False, "message": f"Authentication failed: {auth_response.status_code}"}
    except httpx.TimeoutException:
        return {"success": False, "message": "Connection timed out"}
    except Exception as e:
        print(f"slskd connection test error: {type(e).__name__}: {e}")
        return {"success": False, "message": "Connection failed  -  check server logs for details"}


@router.post("/api/settings/test/prowlarr")
def test_prowlarr_connection(http_request: Request, body: TestProwlarrRequest = None):
    """Prowlarr reachable, key right, and with a Usenet client to send grabs to."""
    _require_admin(http_request)
    url = (body.url if body and body.url else None) or _get_typed_setting("prowlarr_url")
    api_key = (body.api_key if body and body.api_key else None) or _get_typed_setting("prowlarr_api_key")
    if not (url and api_key):
        return {"success": False, "message": "Prowlarr needs a URL and an API key (Settings, General, Security in Prowlarr)."}
    ok, message, warning = prowlarr.check_connection(url, api_key)
    return {"success": ok, "message": message, "warning": warning}


@router.post("/api/settings/test/sabnzbd")
def test_sabnzbd_connection(http_request: Request, body: TestSabnzbdRequest = None):
    """SABnzbd reachable and the key right, then the completed folder visible
    and writable, since imported tracks are moved out of it."""
    _require_admin(http_request)
    url = (body.url if body and body.url else None) or _get_typed_setting("sabnzbd_url")
    api_key = (body.api_key if body and body.api_key else None) or _get_typed_setting("sabnzbd_api_key")
    downloads_path = (body.downloads_path if body and body.downloads_path else None) or _get_typed_setting("sabnzbd_downloads_path")
    if not (url and api_key):
        return {"success": False, "message": "SABnzbd needs a URL and an API key (Config, General in SABnzbd)."}
    ok, message = sabnzbd.check_connection(url, api_key)
    if not ok:
        return {"success": False, "message": message}
    warnings = []
    if not downloads_path:
        warnings.append("Now mount SABnzbd's completed folder into MusicGrabber and enter it below, or nothing can be imported.")
    elif not Path(downloads_path).is_dir():
        warnings.append(f"But MusicGrabber cannot see {downloads_path}; check the mount.")
    elif not os.access(downloads_path, os.R_OK | os.W_OK | os.X_OK):
        warnings.append(f"But MusicGrabber cannot write to {downloads_path}, so tracks cannot be moved out of it.")
    warnings += _categories_left_packed(url, api_key)
    if warnings:
        return {"success": True, "warning": True, "message": " ".join([message, *warnings])}
    return {"success": True, "message": f"{message} Completed folder visible and writable."}


def _categories_left_packed(url: str, api_key: str) -> list[str]:
    """A warning for each SABnzbd category Prowlarr sends to that is set not to
    unpack, so it is said before the first packed album rather than after it.
    Quiet when Prowlarr is not set up or will not answer: its own Test says so."""
    if not prowlarr.prowlarr_configured():
        return []
    try:
        verdicts = {
            category: sabnzbd.category_unpacks(category, url=url, api_key=api_key)
            for category in dict.fromkeys(prowlarr.usenet_categories())
        }
    except (httpx.HTTPError, RuntimeError):
        return []
    return [
        f"Prowlarr sends grabs to SABnzbd's \"{category or 'Default'}\" category, which is set not to unpack, "
        "so albums posted as archives cannot be imported. Set its Processing to +Unpack in SABnzbd (Config, Categories)."
        for category, unpacks in verdicts.items() if unpacks is False
    ]


@router.post("/api/settings/test/qbittorrent")
def test_qbittorrent_connection(http_request: Request, body: TestQbittorrentRequest = None):
    """qBittorrent reachable (logged in, if it wants a login), then its
    download folder visible. Readable is all it needs: tracks are copied out."""
    _require_admin(http_request)
    url = (body.url if body and body.url else None) or _get_typed_setting("qbittorrent_url")
    username = (body.username if body and body.username else None) or _get_typed_setting("qbittorrent_username") or ""
    password = (body.password if body and body.password else None) or _get_typed_setting("qbittorrent_password") or ""
    downloads_path = (body.downloads_path if body and body.downloads_path else None) or _get_typed_setting("qbittorrent_downloads_path")
    if not url:
        return {"success": False, "message": "qBittorrent needs its Web UI address (Tools, Options, Web UI in qBittorrent)."}
    ok, message = qbittorrent.check_connection(url, username, password)
    if not ok:
        return {"success": False, "message": message}
    if not downloads_path:
        return {"success": True, "warning": True, "message": f"{message} Now mount that folder into MusicGrabber (read-only is best) and enter it below, or nothing can be imported."}
    path = Path(downloads_path)
    if not (path.is_dir() and os.access(path, os.R_OK | os.X_OK)):
        return {"success": True, "warning": True, "message": f"{message} But MusicGrabber cannot read {downloads_path}; check the mount."}
    return {"success": True, "message": f"{message} Download folder visible; tracks are copied out, so seeding carries on."}


@router.post("/api/settings/test/navidrome")
def test_navidrome_connection(http_request: Request, body: TestNavidromeRequest = None):
    """Test connection to Navidrome server. Uses form values if provided, otherwise saved settings."""
    user_id = http_request.state.user_id
    is_admin = http_request.state.is_admin
    # Non-admins can only test their saved settings, not probe arbitrary URLs
    url = (body.url if body and body.url and is_admin else None) or _get_typed_setting("navidrome_url", user_id=user_id)
    user = (body.username if body and body.username and is_admin else None) or _get_typed_setting("navidrome_user", user_id=user_id)
    password = (body.password if body and body.password and is_admin else None) or _get_typed_setting("navidrome_pass", user_id=user_id)

    if not url:
        return {"success": False, "message": "Navidrome URL not configured"}

    try:
        params = subsonic_auth_params(user, password)

        with httpx.Client(timeout=10) as client:
            response = client.get(
                f"{url.rstrip('/')}/rest/ping",
                params=params
            )
            if response.status_code != 200:
                return {"success": False, "message": f"Connection failed: {response.status_code}"}

            data = response.json()
            if data.get("subsonic-response", {}).get("status") != "ok":
                return {"success": False, "message": "Authentication failed"}

            # Ping succeeded  -  now check and auto-enable real paths via Navidrome's native API.
            # Navidrome returns synthetic paths by default (Artist/Album/Track.mp3), which are
            # useless for M3U playlist entries. We auto-flip any MusicGrabber player records we
            # find that have reportRealPath=false so users don't have to do it manually.
            real_path_enabled = False
            real_path_auto_fixed = False
            try:
                auth_resp = client.post(
                    f"{url.rstrip('/')}/auth/login",
                    json={"username": user, "password": password}
                )
                if auth_resp.status_code == 200:
                    token = auth_resp.json().get("token")
                    if token:
                        nd_headers = {"X-ND-Authorization": f"Bearer {token}"}
                        players_resp = client.get(
                            f"{url.rstrip('/')}/api/player",
                            headers=nd_headers
                        )
                        if players_resp.status_code == 200:
                            for player in players_resp.json():
                                if "musicgrabber" not in (player.get("client") or "").lower():
                                    continue
                                if player.get("reportRealPath"):
                                    real_path_enabled = True
                                else:
                                    # Auto-enable real paths for this player
                                    updated = {**player, "reportRealPath": True}
                                    put_resp = client.put(
                                        f"{url.rstrip('/')}/api/player/{player['id']}",
                                        json=updated,
                                        headers=nd_headers
                                    )
                                    if put_resp.status_code == 200:
                                        real_path_enabled = True
                                        real_path_auto_fixed = True
            except Exception as e:
                print(f"Navidrome real-path check failed: {type(e).__name__}: {e}")  # Non-critical

            if real_path_enabled:
                msg = ("Connected to Navidrome successfully. Real file paths auto-enabled for MusicGrabber."
                       if real_path_auto_fixed else "Connected to Navidrome successfully")
                return {
                    "success": True,
                    "message": msg,
                    "real_path": True
                }
            return {
                "success": True,
                "message": "Connected to Navidrome successfully",
                "real_path": False,
                "real_path_hint": (
                    "Real file paths could not be enabled automatically. Without them, Navidrome "
                    "duplicate detection still works but M3U playlist entries cannot be populated "
                    "for Navidrome-only tracks. To fix this manually, add "
                    "ND_SUBSONIC_DEFAULTREPORTREALPATH=true to your Navidrome docker-compose "
                    "environment, or enable \"Report real path\" for MusicGrabber in "
                    "Navidrome admin > Players."
                )
            }
    except httpx.TimeoutException:
        return {"success": False, "message": "Connection timed out"}
    except Exception as e:
        print(f"Navidrome connection test error: {type(e).__name__}: {e}")
        return {"success": False, "message": "Connection failed  -  check server logs for details"}


@router.post("/api/settings/test/listenbrainz")
def test_listenbrainz_connection(http_request: Request, body: TestListenbrainzRequest = None):
    """Check a ListenBrainz token, and learn whose it is.

    Testing a different address requires an admin to supply a token for it.
    When what was tested is what is saved, the username is saved with it."""
    _forbid_peons(http_request)
    user_id = http_request.state.user_id
    saved_token, saved_url = listenbrainz_credentials(user_id)
    typed_token = body.token.strip() if body and body.token else ""
    url = body.url if body and body.url is not None else saved_url
    same_server = listenbrainz.api_root(url) == listenbrainz.api_root(saved_url)
    if not same_server:
        if not http_request.state.is_admin:
            return {"success": False, "message": "Save the new ListenBrainz server address before testing it."}
        if not typed_token:
            return {"success": False, "message": "Enter the token for the new ListenBrainz server, or save the address before testing."}
    token = typed_token or saved_token

    if not token:
        return {"success": False, "message": "No ListenBrainz token yet. Yours is on listenbrainz.org under Settings, User token."}
    problem = listenbrainz.check_url(url)
    if problem:
        return {"success": False, "message": problem}

    server = "ListenBrainz" if not (url or "").strip() else listenbrainz.api_root(url)
    state, detail = listenbrainz.validate(token, url)
    if state == "valid":
        saved = token == saved_token and same_server and (saved_token, saved_url) == listenbrainz_credentials(user_id)
        if saved and detail and not _is_env_override("listenbrainz_user", user_id):
            set_account_settings(user_id, {"listenbrainz_user": detail})
        who = f" as {detail}" if detail else ""
        return {"success": True, "message": f"Connected to {server}{who}", "user": detail, "saved": saved}
    if state == "unverifiable":
        return {"success": True, "warning": True, "message": detail}
    return {"success": False, "message": f"{server}: {detail}"}


@router.post("/api/settings/test/jellyfin")
def test_jellyfin_connection(http_request: Request, body: TestJellyfinRequest = None):
    """Test connection to Jellyfin server. Uses form values if provided, otherwise saved settings."""
    user_id = http_request.state.user_id
    is_admin = http_request.state.is_admin
    # Non-admins can only test their saved settings, not probe arbitrary URLs
    url = (body.url if body and body.url and is_admin else None) or _get_typed_setting("jellyfin_url", user_id=user_id)
    api_key = (body.api_key if body and body.api_key and is_admin else None) or _get_typed_setting("jellyfin_api_key", user_id=user_id)

    if not url:
        return {"success": False, "message": "Jellyfin URL not configured"}
    if not api_key:
        return {"success": False, "message": "Jellyfin API key not configured"}

    try:
        with httpx.Client(timeout=10) as client:
            response = client.get(
                f"{url.rstrip('/')}/System/Info",
                headers=jellyfin_auth_headers(api_key)
            )
            if response.status_code == 200:
                data = response.json()
                server_name = data.get("ServerName", "Jellyfin")
                return {"success": True, "message": f"Connected to {server_name} successfully"}
            elif response.status_code == 401:
                return {"success": False, "message": "Invalid API key"}
            else:
                return {"success": False, "message": f"Connection failed: {response.status_code}"}
    except httpx.TimeoutException:
        return {"success": False, "message": "Connection timed out"}
    except Exception as e:
        print(f"Jellyfin connection test error: {type(e).__name__}: {e}")
        return {"success": False, "message": "Connection failed  -  check server logs for details"}


@router.post("/api/settings/test/plex")
def test_plex_connection(http_request: Request, body: TestPlexRequest = None):
    """Test connection to Plex server. Uses form values if provided, otherwise saved settings."""
    user_id = http_request.state.user_id
    is_admin = http_request.state.is_admin
    # Non-admins can only test their saved settings, not probe arbitrary URLs
    url = (body.url if body and body.url and is_admin else None) or _get_typed_setting("plex_url", user_id=user_id)
    token = (body.token if body and body.token and is_admin else None) or _get_typed_setting("plex_token", user_id=user_id)

    if not url:
        return {"success": False, "message": "Plex URL not configured"}
    if not token:
        return {"success": False, "message": "Plex token not configured"}

    try:
        with httpx.Client(timeout=10) as client:
            response = client.get(
                f"{url.rstrip('/')}/library/sections",
                headers={"X-Plex-Token": token, "Accept": "application/json"}
            )
            if response.status_code == 200:
                sections = response.json().get("MediaContainer", {}).get("Directory", [])
                music_sections = [s.get("title", "Music") for s in sections if s.get("type") == "artist"]
                if music_sections:
                    plural = "y" if len(music_sections) == 1 else "ies"
                    return {
                        "success": True,
                        "message": f"Connected to Plex  -  found {len(music_sections)} music librar{plural}: {', '.join(music_sections)}"
                    }
                return {
                    "success": True,
                    "message": "Connected to Plex, but no music library was found. Rescans will have nothing to refresh until one exists.",
                    "warning": True,
                }
            elif response.status_code == 401:
                return {"success": False, "message": "Invalid Plex token"}
            else:
                return {"success": False, "message": f"Connection failed: {response.status_code}"}
    except httpx.TimeoutException:
        return {"success": False, "message": "Connection timed out"}
    except Exception as e:
        print(f"Plex connection test error: {type(e).__name__}: {e}")
        return {"success": False, "message": "Connection failed  -  check server logs for details"}


@router.post("/api/settings/test/lidarr")
def test_lidarr_connection(http_request: Request, body: TestLidarrRequest = None):
    """Test connection to Lidarr. Uses form values if provided, otherwise saved settings."""
    user_id = http_request.state.user_id
    is_admin = http_request.state.is_admin
    # Non-admins can only test their saved settings, not probe arbitrary URLs
    url = (body.url if body and body.url and is_admin else None) or _get_typed_setting("lidarr_url", user_id=user_id)
    api_key = (body.api_key if body and body.api_key and is_admin else None) or _get_typed_setting("lidarr_api_key", user_id=user_id)

    if not url:
        return {"success": False, "message": "Lidarr URL not configured"}
    if not api_key:
        return {"success": False, "message": "Lidarr API key not configured"}

    try:
        with httpx.Client(timeout=10) as client:
            response = client.get(
                f"{url.rstrip('/')}/api/v1/system/status",
                headers={"X-Api-Key": api_key}
            )
            if response.status_code == 200:
                data = response.json()
                version = data.get("version", "unknown")
                artist_resp = client.get(
                    f"{url.rstrip('/')}/api/v1/artist",
                    headers={"X-Api-Key": api_key}
                )
                artist_count = len(artist_resp.json()) if artist_resp.status_code == 200 else 0
                return {"success": True, "message": f"Connected to Lidarr v{version} ({artist_count} artists)"}
            elif response.status_code == 401:
                return {"success": False, "message": "Invalid API key"}
            else:
                return {"success": False, "message": f"Connection failed: {response.status_code}"}
    except httpx.TimeoutException:
        return {"success": False, "message": "Connection timed out"}
    except Exception as e:
        print(f"Lidarr connection test error: {type(e).__name__}: {e}")
        return {"success": False, "message": "Connection failed  -  check server logs for details"}


# Peons have no Settings, so nothing on this page is theirs to press.


def _same_setting(supplied, saved) -> bool:
    return str(supplied).strip().lower() == str(saved if saved is not None else "").strip().lower()


@router.post("/api/settings/test/youtube-cookies")
def test_youtube_cookies(http_request: Request, body: TestYouTubeCookiesRequest = None):
    """Test YouTube cookies by fetching info for a known public video.
    Uses form value if provided, otherwise the saved cookies."""
    _forbid_peons(http_request)
    user_id = http_request.state.user_id
    cookies_text = (body.cookies if body and body.cookies else None)
    if cookies_text is None:
        cookies_text = get_setting("youtube_cookies", "", user_id=user_id)

    if not cookies_text.strip():
        return {"success": False, "message": "No cookies provided"}

    # Basic format validation
    if not _has_valid_cookie_entries(cookies_text):
        return {"success": False, "message": "No cookie entries found (only comments or blank lines)"}

    lines = _cookie_lines_for_domain_check(cookies_text)
    has_youtube_cookie = any(".youtube.com" in l or ".google.com" in l for l in lines)
    if not has_youtube_cookie:
        return {"success": False, "message": "No YouTube or Google cookies found. Export cookies from youtube.com."}

    # Write to a temp file and test with yt-dlp
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', suffix='.txt', delete=False) as f:
            f.write(cookies_text)
            tmp_path = f.name

        # Use the YouTube Music Charts page as the test target. It's public, globally
        # available, and yt-dlp extracts it as a flat playlist  -  so we get real output
        # to confirm yt-dlp + cookies are working together without needing age-restricted
        # content or account-specific URLs. If cookies are broken they'll cause a 403 here
        # too; if they're fine, we get tracks back and can report success confidently.
        # A plain public video would also work but gives no way to distinguish "cookies
        # loaded fine" from "cookies were silently ignored".
        TEST_URL = "https://music.youtube.com/playlist?list=PLFgquLnL59alCl_2TQvOiD5Vgm1hCaGSI"

        test_cmd = [
            "yt-dlp",
            "--cookies", tmp_path,
            "--flat-playlist",
            "--dump-json",
            "--no-warnings",
            "--playlist-items", "1",
            TEST_URL,
        ]

        result = subprocess.run(test_cmd, capture_output=True, text=True, timeout=TIMEOUT_YTDLP_INFO)
        stderr = result.stderr.lower()

        if result.returncode == 0 and result.stdout.strip():
            return {"success": True, "message": "Cookies loaded and working"}

        if _is_ytdlp_403(result.stderr):
            return {"success": False, "message": "Cookies rejected by YouTube (403). They may be expired  -  try re-exporting."}
        if "sign in" in stderr or "login" in stderr or "not logged in" in stderr:
            return {"success": False, "message": "Cookies rejected  -  YouTube says you're not logged in. Re-export cookies while logged in."}

        # Test playlist unavailable or yt-dlp returned nothing  -  not necessarily a cookie problem
        print(f"Cookie test: test URL failed or returned no output. stderr={result.stderr[:300]!r}")
        return {"success": True, "message": "Cookies loaded (test inconclusive  -  real-world auth untested)"}

    except subprocess.TimeoutExpired:
        return {"success": False, "message": "Test timed out"}
    except Exception as e:
        print(f"YouTube cookie test error: {type(e).__name__}: {e}")
        return {"success": False, "message": "Cookie test failed  -  check server logs for details"}
    finally:
        if tmp_path:
            Path(tmp_path).unlink(missing_ok=True)


@router.post("/api/settings/test/spotify-cookies")
def test_spotify_cookies(http_request: Request, body: TestSpotifyCookiesRequest = None):
    """Test Spotify cookies by hitting a known private-friendly endpoint.
    Uses the form value if provided, otherwise the saved cookies.
    """
    _forbid_peons(http_request)
    user_id = http_request.state.user_id
    cookies_text = (body.cookies if body and body.cookies else None)
    if cookies_text is None:
        cookies_text = get_setting("spotify_cookies", "", user_id=user_id)

    if not cookies_text.strip():
        return {"success": False, "message": "No cookies provided"}

    if not _has_valid_cookie_entries(cookies_text):
        return {"success": False, "message": "No cookie entries found (only comments or blank lines)"}

    lines = _cookie_lines_for_domain_check(cookies_text)
    sp_dc = next(
        (l.split("\t")[6].strip() for l in lines
         if not l.startswith("#") and len(l.split("\t")) >= 7 and l.split("\t")[5] == "sp_dc"),
        None
    )
    if not sp_dc:
        return {"success": False, "message": "No sp_dc cookie found. Export cookies from open.spotify.com while logged in."}

    # Test by fetching a small known public playlist embed with the cookie.
    # The embed endpoint is the same one used for real fetches, so if it works
    # here it'll work everywhere. Spotify's Varnish CDN blocks the internal
    # token exchange endpoint from non-browser origins, so the embed is the
    # reliable way to confirm the session is alive from a server context.
    # "Top 50 - Global" is stable, public, and always has tracks in the JSON blob.
    TEST_PLAYLIST_ID = "37i9dQZEVXbMDoHDwVN2tF"
    try:
        with httpx.Client(timeout=15, follow_redirects=True) as client:
            resp = client.get(
                f"https://open.spotify.com/embed/playlist/{TEST_PLAYLIST_ID}",
                cookies={"sp_dc": sp_dc},
                headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                }
            )
        if resp.status_code in (401, 403):
            return {"success": False, "message": "Cookies rejected by Spotify; they may have expired. Re-export from open.spotify.com."}
        if resp.status_code != 200:
            return {"success": False, "message": f"Spotify returned {resp.status_code}; cookies may be invalid"}

        # If the embed returned track data, the session is working
        import re as _re
        titles = _re.findall(r'"title":"([^"]+)"', resp.text)
        if len(titles) > 1:
            return {"success": True, "message": "Spotify cookies are valid and authenticated"}

        return {"success": False, "message": "Cookies loaded but Spotify returned no track data; they may be expired"}

    except Exception as e:
        print(f"Spotify cookie test error: {type(e).__name__}: {e}")
        return {"success": False, "message": "Cookie test failed; check server logs for details"}


@router.post("/api/settings/test/apprise")
def test_apprise_notification(http_request: Request, body: TestAppriseRequest = None):
    """Send a test notification via Apprise. Uses form URL if provided, otherwise saved setting.

    Whatever URL it is given, the server goes and calls it, so it is not for peons.
    """
    _forbid_peons(http_request)
    user_id = http_request.state.user_id
    url = (body.url if body and body.url else None) or get_setting("apprise_url", "", user_id=user_id)

    if not url:
        return {"success": False, "message": "Apprise URL not configured"}

    try:
        import apprise
        a = apprise.Apprise()
        if not a.add(url):
            return {"success": False, "message": "Invalid Apprise URL  -  could not parse the notification service"}
        result = a.notify(title="MusicGrabber", body="Test notification from MusicGrabber. If you can see this, it works!")
        if result:
            return {"success": True, "message": "Test notification sent successfully"}
        return {"success": False, "message": "Apprise returned failure  -  check the URL and service configuration"}
    except ImportError:
        return {"success": False, "message": "Apprise library not installed  -  rebuild the Docker image"}
    except Exception as e:
        print(f"Apprise test error: {type(e).__name__}: {e}")
        return {"success": False, "message": "Notification failed  -  check server logs for details"}


@router.post("/api/settings/test/email")
def test_email_notification(http_request: Request, body: TestEmailRequest = None):
    """Send a test email using current form values and saved secret fallbacks.

    The saved password goes only where the saved settings already send mail. Name
    a different server, login or recipient and the password has to be typed again;
    otherwise anyone signed in could aim this at a mail server of their own and
    be handed the real one.
    """
    _forbid_peons(http_request)
    user_id = http_request.state.user_id

    def supplied(key: str):
        return getattr(body, key, None) if body else None

    def supplied_or_saved(key: str):
        value = supplied(key)
        return value if value is not None else _get_typed_setting(key, user_id=user_id)

    saved_password = _get_typed_setting("smtp_pass", user_id=user_id)
    password = supplied("smtp_pass")
    if password is None:
        moved = any(
            supplied(key) is not None and not _same_setting(supplied(key), _get_typed_setting(key, user_id=user_id))
            for key in ("smtp_host", "smtp_port", "smtp_user", "smtp_to")
        )
        if moved and saved_password:
            return {
                "success": False,
                "message": "The mail server, login or recipient has changed, so type the password again. "
                           "The saved one is only used for the saved settings",
            }
        password = saved_password

    success, message = send_test_email(
        smtp_host=supplied_or_saved("smtp_host"),
        smtp_port=supplied_or_saved("smtp_port"),
        smtp_user=supplied_or_saved("smtp_user"),
        smtp_pass=password,
        smtp_from=supplied_or_saved("smtp_from"),
        smtp_to=supplied_or_saved("smtp_to"),
        smtp_tls=supplied_or_saved("smtp_tls"),
    )
    return {"success": success, "message": message}


@router.get("/api/settings/youtube-cookies/status")
def youtube_cookies_status(http_request: Request):
    """Return non-sensitive status for the cookies file."""
    user_id = http_request.state.user_id
    cookies_text = get_setting("youtube_cookies", "", user_id=user_id)
    has_setting = bool(cookies_text.strip())
    file_exists = COOKIES_FILE.exists()
    file_size = COOKIES_FILE.stat().st_size if file_exists else 0
    file_mtime = COOKIES_FILE.stat().st_mtime if file_exists else None
    expiry = get_cookies_expiry(cookies_text) if has_setting else None
    return {
        "has_setting": has_setting,
        "file_exists": file_exists,
        "file_size": file_size,
        "file_mtime": file_mtime,
        "file_has_valid_entries": _has_valid_cookie_entries(cookies_text) if has_setting else False,
        "auth_cookie_expiry": expiry,  # Unix timestamp of soonest auth cookie expiry, or null
    }
