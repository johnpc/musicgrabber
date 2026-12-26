"""
MusicGrabber - Authentication & Rate Limiting Middleware
"""

import hmac
import ipaddress
import time
import threading
from collections import defaultdict

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from core.constants import (
    ALLOW_API_KEY_QUERY_PARAM,
    HSTS_MAX_AGE,
    HTTPS_ONLY,
    RATE_LIMIT_REQUESTS,
    RATE_LIMIT_WINDOW,
    STREAM_COOKIE_NAME,
    TRUSTED_PROXIES,
)
from core.settings import get_setting


CONTENT_SECURITY_POLICY = (
    "default-src 'none'; script-src 'self'; script-src-attr 'none'; "
    "style-src 'self' 'unsafe-inline' https://cdnjs.cloudflare.com; "
    "font-src 'self' https://cdnjs.cloudflare.com; img-src 'self' https: data:; "
    "media-src 'self' https: blob:; connect-src 'self'; "
    "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
)


# In-memory rate limiting store: {ip: [timestamps]}
_rate_limit_store: dict[str, list[float]] = defaultdict(list)
_rate_limit_lock = threading.Lock()
_rate_limit_last_cleanup = 0.0


def _parse_trusted_proxies(raw: str) -> list:
    """Turn "10.0.0.5, 172.18.0.0/16" into networks. Bad entries are logged and skipped."""
    networks = []
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        try:
            networks.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            print(f"[middleware] Ignoring invalid TRUSTED_PROXIES entry {entry!r}")
    return networks


# Only trust X-Forwarded-For / X-Forwarded-Proto from these direct connections
# (i.e. reverse proxies). Defaults to localhost; set TRUSTED_PROXIES for a proxy
# in another container.
_TRUSTED_PROXY_NETWORKS = (
    _parse_trusted_proxies(TRUSTED_PROXIES) or _parse_trusted_proxies("127.0.0.1,::1")
)

# Users-exist cache (avoid a DB hit on every single request)
_users_exist_cache: bool | None = None
_users_exist_cache_time: float = 0.0
_USERS_EXIST_CACHE_TTL = 30.0  # seconds


def _parse_ip(host: str | None):
    """An ipaddress object for `host`, or None if it is not an IP at all."""
    try:
        addr = ipaddress.ip_address((host or "").strip())
    except ValueError:
        return None
    if addr.version == 6 and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return addr


def _is_trusted_proxy(host: str | None) -> bool:
    addr = _parse_ip(host)
    return addr is not None and any(addr in net for net in _TRUSTED_PROXY_NETWORKS)


def _get_client_ip(request: Request) -> str:
    """Get client IP. Only trusts X-Forwarded-For when the direct connection is from a
    trusted reverse proxy (TRUSTED_PROXIES) - prevents external clients spoofing the
    header to bypass rate limiting or the login lockout.

    Reads the header from the right, skipping trusted proxies: a proxy that appends
    to whatever the client sent (nginx's $proxy_add_x_forwarded_for) leaves the
    client's own claim on the left, where it is worth exactly nothing."""
    direct_ip = request.client.host if request.client else None
    if _is_trusted_proxy(direct_ip):
        forwarded = request.headers.get("x-forwarded-for")
        hops = [h.strip() for h in (forwarded or "").split(",") if h.strip()]
        for hop in reversed(hops):
            if _is_trusted_proxy(hop):
                continue
            if _parse_ip(hop) is not None:
                return hop
            break
        else:
            if hops and _parse_ip(hops[0]) is not None:
                return hops[0]
    return direct_ip or "unknown"


def _is_https_request(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    direct_ip = request.client.host if request.client else None
    if _is_trusted_proxy(direct_ip):
        forwarded_proto = request.headers.get("x-forwarded-proto", "")
        if forwarded_proto:
            return forwarded_proto.split(",")[0].strip().lower() == "https"
    return False


def _download_job_id_from_path(path: str) -> str | None:
    # Expected shape: /api/jobs/{job_id}/download
    parts = path.strip("/").split("/")
    if len(parts) == 4 and parts[0] == "api" and parts[1] == "jobs" and parts[3] == "download":
        return parts[2]
    return None


def _is_audio_stream_path(path: str) -> bool:
    """The endpoints an <audio> element points its src straight at.

    Deliberately exact rather than a tidy `endswith("/stream")`, because
    /api/search/stream is a very different animal and has no business
    accepting a playback token.
    """
    parts = path.strip("/").split("/")
    if parts == ["api", "trash", "stream"]:
        return True
    # The player's stream, and its cover art, which the lock screen fetches
    # with no more say over headers than an <audio> element has. Winamp's own
    # skins likewise: Webamp fetches the .wsz itself.
    if parts in (["api", "player", "stream"], ["api", "player", "art"], ["api", "player", "skin"]):
        return True
    return (
        len(parts) == 4
        and parts[0] == "api"
        and parts[1] in ("jobs", "mismatches", "preview")
        and parts[3] == "stream"
    )


def _apply_security_headers(request: Request, response):
    response.headers.setdefault(
        "Content-Security-Policy", CONTENT_SECURITY_POLICY,
    )
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    if _is_https_request(request):
        response.headers.setdefault(
            "Strict-Transport-Security",
            f"max-age={max(0, int(HSTS_MAX_AGE))}; includeSubDomains",
        )
    return response


def _secure_json_response(request: Request, status_code: int, content: dict, headers: dict | None = None):
    response = JSONResponse(status_code=status_code, content=content, headers=headers)
    return _apply_security_headers(request, response)


def _check_rate_limit(ip: str) -> tuple[bool, int]:
    """Check if IP is within rate limit. Returns (allowed, remaining)."""
    global _rate_limit_last_cleanup
    now = time.time()
    window_start = now - RATE_LIMIT_WINDOW

    with _rate_limit_lock:
        # Clean old entries
        _rate_limit_store[ip] = [t for t in _rate_limit_store[ip] if t > window_start]

        # Periodic cleanup of stale IPs to avoid unbounded growth
        if now - _rate_limit_last_cleanup > RATE_LIMIT_WINDOW:
            stale_ips = [
                addr for addr, timestamps in _rate_limit_store.items()
                if not timestamps or max(timestamps) <= window_start
            ]
            for addr in stale_ips:
                _rate_limit_store.pop(addr, None)
            _rate_limit_last_cleanup = now

        current_count = len(_rate_limit_store[ip])
        if current_count >= RATE_LIMIT_REQUESTS:
            return False, 0

        _rate_limit_store[ip].append(now)
        return True, RATE_LIMIT_REQUESTS - current_count - 1


def _check_users_exist() -> bool:
    """Check if multi-user mode is active (2+ accounts). Cached for 30s.

    A single account is treated the same as no accounts: no login required.
    The owner deleting all guest accounts returns cleanly to single-user mode.
    """
    global _users_exist_cache, _users_exist_cache_time
    now = time.time()
    if _users_exist_cache is not None and (now - _users_exist_cache_time) < _USERS_EXIST_CACHE_TTL:
        return _users_exist_cache
    try:
        from core.db import db_conn
        with db_conn() as conn:
            count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        _users_exist_cache = count >= 2
    except Exception:
        # Fail closed: a database having a bad day is no reason to drop the
        # login screen and make everyone admin. Keep the last answer we had,
        # and with none at all, assume the accounts are there.
        if _users_exist_cache is None:
            _users_exist_cache = True
    _users_exist_cache_time = now
    return _users_exist_cache


def invalidate_users_cache():
    """Call this after creating or deleting users so the cache refreshes promptly."""
    global _users_exist_cache_time
    # Expire rather than forget, so a failed re-check still has the last answer.
    _users_exist_cache_time = 0.0


# Pages and app furniture anyone may fetch; see dispatch() for why.
_PUBLIC_PAGES = (
    "/", "/player", "/player2", "/player2.webmanifest", "/player2-sw.js", "/docs", "/redoc",
    # Browsers ask for it unprompted, before anyone has logged in.
    "/favicon.ico",
)

# Public paths that never require auth
_PUBLIC_PATHS = {
    "/api/auth/login", "/api/config",
    # Single sign-on: the browser arrives without a session, and the callback's
    # handoff is collected before there is a token to send.
    "/api/auth/oidc/login", "/api/auth/oidc/callback", "/api/auth/oidc/session",
}

# All a temporary password buys: who am I, change it, or leave.
_PASSWORD_CHANGE_PATHS = {"/api/auth/me", "/api/auth/password", "/api/auth/logout"}


class AuthMiddleware(BaseHTTPMiddleware):

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        root_path = request.scope.get("root_path", "").rstrip("/")
        if root_path and path.startswith(root_path + "/"):
            path = path[len(root_path):]

        if HTTPS_ONLY and not _is_https_request(request):
            return _secure_json_response(
                request,
                status_code=400,
                content={"detail": "HTTPS is required"},
            )

        # Static files and the page shells are always public; what they
        # load from /api is not. The API viewers are shells too: their schema,
        # /openapi.json, still needs the login (B7, a browser cannot send one
        # from the address bar). The native player's manifest and service
        # worker are fetched by the browser itself, which sends no login, and
        # hold only addresses of static files.
        if path in _PUBLIC_PAGES or path.startswith("/static/"):
            return _apply_security_headers(request, await call_next(request))

        # Rate limiting on all API paths
        remaining = RATE_LIMIT_REQUESTS
        if path.startswith("/api"):
            client_ip = _get_client_ip(request)
            allowed, remaining = _check_rate_limit(client_ip)
            if not allowed:
                return _secure_json_response(
                    request,
                    status_code=429,
                    content={"detail": "Rate limit exceeded. Try again later."},
                    headers={
                        "Retry-After": str(RATE_LIMIT_WINDOW),
                        "X-RateLimit-Limit": str(RATE_LIMIT_REQUESTS),
                        "X-RateLimit-Remaining": "0",
                        "X-RateLimit-Reset": str(int(time.time() + RATE_LIMIT_WINDOW)),
                    }
                )

        # Public API paths need no auth. A cast link is its own credential (a speaker
        # cannot send one), checked by its route: an unknown or expired token is a 404.
        if path in _PUBLIC_PATHS or (request.method in ("GET", "HEAD") and path.startswith("/api/player/cast/")):
            response = await call_next(request)
            response.headers["X-RateLimit-Limit"] = str(RATE_LIMIT_REQUESTS)
            response.headers["X-RateLimit-Remaining"] = str(remaining)
            return _apply_security_headers(request, response)

        # Determine operating mode
        users_exist = _check_users_exist()

        user = None

        if users_exist:
            # Session mode: try Bearer token first
            auth_header = request.headers.get("Authorization", "")
            if auth_header.startswith("Bearer "):
                token = auth_header[7:].strip()
                if token:
                    from core.auth import get_session_user
                    user = get_session_user(token)

            # Single-use download token for browser file downloads.
            if user is None:
                download_token = request.query_params.get("download_token", "")
                job_id = _download_job_id_from_path(path)
                if download_token and job_id:
                    from core.auth import consume_download_token
                    user = consume_download_token(download_token, job_id)

            # The HttpOnly playback cookie is accepted only for audio reads.
            # Credentials in query strings are deliberately no longer accepted.
            if user is None and request.method in ("GET", "HEAD") and _is_audio_stream_path(path):
                stream_token = request.cookies.get(STREAM_COOKIE_NAME, "")
                if stream_token:
                    from core.auth import resolve_stream_token
                    user = resolve_stream_token(stream_token)

            # API key fallback for backwards compatibility with scripts
            if user is None:
                api_key = get_setting("api_key", "")
                if api_key:
                    request_key = request.headers.get("x-api-key")
                    if not request_key and ALLOW_API_KEY_QUERY_PARAM:
                        request_key = request.query_params.get("api_key", "")
                    if request_key and hmac.compare_digest(request_key, api_key):
                        user = {"id": None, "username": "api_key", "role": "admin",
                                "force_password_change": False}

            if user is None:
                return _secure_json_response(
                    request,
                    status_code=401,
                    content={"detail": "Authentication required"},
                    headers={"WWW-Authenticate": "Bearer"}
                )

            # The browser shows a flagged account the change-password screen;
            # this is the same rule for anything that skips the browser.
            if user.get("force_password_change") and path not in _PASSWORD_CHANGE_PATHS:
                return _secure_json_response(
                    request,
                    status_code=403,
                    content={"detail": "Password change required"},
                )
        else:
            # Single-user mode: check legacy API key if set, otherwise open access
            api_key = get_setting("api_key", "")
            if api_key and path != "/api/config":
                request_key = request.headers.get("x-api-key")
                if not request_key and ALLOW_API_KEY_QUERY_PARAM:
                    request_key = request.query_params.get("api_key", "")
                if not request_key or not hmac.compare_digest(request_key, api_key):
                    return _secure_json_response(
                        request,
                        status_code=401,
                        content={"detail": "Invalid or missing API key"},
                        headers={"WWW-Authenticate": "API-Key"}
                    )
            # Everyone is admin in single-user mode; no password shenanigans
            user = {"id": None, "username": "single_user", "role": "admin",
                    "force_password_change": False}

        # Attach user context to request state for route handlers
        request.state.user = user
        request.state.user_id = user.get("id")
        request.state.is_admin = user.get("role") == "admin"

        response = await call_next(request)
        response.headers["X-RateLimit-Limit"] = str(RATE_LIMIT_REQUESTS)
        response.headers["X-RateLimit-Remaining"] = str(remaining)
        return _apply_security_headers(request, response)
