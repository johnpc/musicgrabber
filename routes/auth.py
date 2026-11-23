"""
MusicGrabber - Auth and user routes

Logging in and out, short-lived download and stream tokens, passwords, and the
admin's user management.
"""

import hmac
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse

from core import oidc
from core.auth import (
    verify_password, create_session, delete_session, get_user_by_username, get_user_by_id,
    get_session_user, list_users, create_user, update_password, delete_user, clear_failed_login,
    create_download_token, create_stream_token, is_login_allowed, password_hash_for_timing,
    record_failed_login, revoke_stream_token,
)
from core.constants import DOWNLOAD_TOKEN_TTL_SECONDS, STREAM_COOKIE_NAME, STREAM_TOKEN_TTL_SECONDS
from core.db import db_conn
from core.middleware import _get_client_ip, _is_https_request, invalidate_users_cache
from core.models import (
    LoginRequest, ChangePasswordRequest, CreateUserRequest, SetUserPasswordRequest,
    SetUserRoleRequest, DownloadTokenRequest,
)
from routes.common import _app_path, _user_scope, _require_admin


router = APIRouter()


@router.post("/api/auth/login")
def login(body: LoginRequest, request: Request):
    client_ip = _get_client_ip(request)
    allowed, retry_after = is_login_allowed(body.username, client_ip)
    if not allowed:
        # Checked before the password is even looked at, so a locked-out caller
        # learns nothing about whether they had it right.
        minutes = max(1, -(-retry_after // 60))
        raise HTTPException(
            status_code=429,
            detail=f"Too many attempts, try again in {minutes} minute{'s' if minutes != 1 else ''}",
            headers={"Retry-After": str(retry_after)},
        )

    user = get_user_by_username(body.username)
    password_ok = verify_password(body.password, password_hash_for_timing(user))
    if not user or not password_ok:
        record_failed_login(body.username, client_ip)
        raise HTTPException(status_code=401, detail="Invalid username or password")

    clear_failed_login(body.username, client_ip)
    token = create_session(user["id"])
    return {
        "token": token,
        "user": {
            "id": user["id"],
            "username": user["username"],
            "role": user["role"],
            "force_password_change": bool(user["force_password_change"]),
        },
    }


@router.post("/api/auth/logout")
def logout(request: Request, response: Response):
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        token = auth_header[7:].strip()
        if token:
            delete_session(token)
    revoke_stream_token(request.cookies.get(STREAM_COOKIE_NAME, ""))
    response.delete_cookie(STREAM_COOKIE_NAME, path=_app_path("/api", request))
    response.headers["Cache-Control"] = "no-store"
    return {"ok": True}


@router.get("/api/auth/me")
def get_me(request: Request):
    if request.state.user_id is None:
        return {"id": None, "username": "admin", "role": "admin", "force_password_change": False}
    return request.state.user


# =============================================================================
# Single sign-on (OIDC)
# =============================================================================

OIDC_SESSION_HANDOFF = "mg_oidc_handoff"
OIDC_STATE_COOKIE = "mg_oidc_state"
OIDC_NEXT_COOKIE = "mg_oidc_next"
# Where a sign-in may come back to, besides the main app. A short list of our
# own pages, by name, so ?next= can never become an open redirect: anything
# not on it goes back to "/" as before.
OIDC_RETURN_PAGES = {"player2": "/player2"}


def _oidc_return_page(request: Request) -> str:
    """The page this sign-in started from: "/" unless it is on the list."""
    return OIDC_RETURN_PAGES.get(request.cookies.get(OIDC_NEXT_COOKIE, ""), "/")


def _oidc_base_url(request: Request) -> str:
    """scheme://host for this install, as the browser sees it.

    Behind a reverse proxy the app is reached over http on the inside and https on
    the outside, and the provider will only accept the registered https callback.
    X-Forwarded-Proto is what says so, but only from a proxy we trust: a client that
    spoofs it must not be able to choose the callback we send it to. Configure
    TRUSTED_PROXIES for the proxy, or set OIDC_REDIRECT_URI explicitly.
    """
    scheme = "https" if _is_https_request(request) else request.url.scheme
    host = request.url.netloc
    root_path = (request.scope.get("root_path") or "").rstrip("/")
    return f"{scheme}://{host}{root_path}"


def _clear_oidc_state(request: Request, response: Response) -> None:
    response.delete_cookie(OIDC_STATE_COOKIE, path=_app_path("/api/auth/oidc", request))
    response.delete_cookie(OIDC_NEXT_COOKIE, path=_app_path("/api/auth/oidc", request))


def _oidc_callback_error(request: Request, message: str, status_code: int = 401, page: str | None = None):
    """Refuse a callback, sending a browser back to the login screen.

    A page cannot read a JSON body from a navigation, so a browser gets a redirect
    carrying a short message. An API client that asked for JSON still gets a real
    status and the detail.
    """
    if "text/html" in (request.headers.get("accept") or "").lower():
        target = _app_path(page or _oidc_return_page(request), request) + "?sso_error=" + quote(message, safe="")
        response = RedirectResponse(target, status_code=303)
    else:
        response = JSONResponse({"detail": message}, status_code=status_code)
    _clear_oidc_state(request, response)
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/api/auth/oidc/login")
def oidc_login(request: Request, next: str = ""):
    """Send the browser off to the identity provider.

    next=player2 brings the browser back to the Native player instead of the
    main app; any other value is ignored."""
    if not oidc.is_enabled():
        raise HTTPException(status_code=404, detail="Single sign-on is not enabled")
    page = next if next in OIDC_RETURN_PAGES else ""
    base = _oidc_base_url(request)
    redirect = oidc.redirect_uri(base.split("://", 1)[0], base.split("://", 1)[1], "")
    try:
        target, state = oidc.begin_login(redirect)
    except oidc.OIDCError as exc:
        # A browser that clicked the button gets the login screen and a message,
        # not a bare JSON page; the helper keeps the 502 for API clients.
        return _oidc_callback_error(request, str(exc), 502, OIDC_RETURN_PAGES.get(page))
    response = RedirectResponse(target, status_code=302)
    _set_oidc_state(request, response, state, page)
    return response


def _set_oidc_state(request: Request, response: Response, state: str, page: str = "") -> None:
    # The state goes in the pending table and in this browser's cookie jar. The
    # callback needs both to match, so another client cannot finish a sign-in
    # that this browser never started.
    path = _app_path("/api/auth/oidc", request)
    flags = {"max_age": 600, "path": path, "httponly": True, "samesite": "lax", "secure": _is_https_request(request)}
    response.set_cookie(OIDC_STATE_COOKIE, state, **flags)
    if page:
        response.set_cookie(OIDC_NEXT_COOKIE, page, **flags)
    else:
        response.delete_cookie(OIDC_NEXT_COOKIE, path=path)
    response.headers["Cache-Control"] = "no-store"


@router.get("/api/auth/oidc/callback")
def oidc_callback(
    request: Request,
    code: str = "",
    state: str = "",
    error: str = "",
    error_description: str = "",
):
    """The provider's return leg: exchange the code, then hand the session over."""
    if not oidc.is_enabled():
        raise HTTPException(status_code=404, detail="Single sign-on is not enabled")
    if not state:
        return _oidc_callback_error(
            request, "The identity provider's reply was incomplete", 400
        )

    # Checked before anything else in the reply is believed, the provider's error
    # text included: the state cookie is what proves this browser started the
    # sign-in. Without it, anyone could link people to /callback?error_description=
    # and have the login screen read out whatever they liked.
    cookie_state = request.cookies.get(OIDC_STATE_COOKIE, "")
    if not cookie_state or not hmac.compare_digest(
        cookie_state.encode("utf-8"), state.encode("utf-8")
    ):
        return _oidc_callback_error(request, "This sign-in was not started in this browser.")

    if error:
        oidc.discard(state)
        return _oidc_callback_error(request, error_description or error)
    if not code:
        oidc.discard(state)
        return _oidc_callback_error(
            request, "The identity provider's reply was incomplete", 400
        )

    link_user_id = oidc.pending_link_target(state)
    try:
        claims = oidc.finish_login(code, state)
        if link_user_id:
            oidc.link_to_user(claims, link_user_id)
        else:
            user = oidc.resolve_local_user(claims)
    except oidc.OIDCError as exc:
        return _oidc_callback_error(request, str(exc))

    if link_user_id:
        # The browser already holds that account's session; there is nothing to
        # hand over, only a page to go back to.
        response = RedirectResponse(_app_path("/", request) + "?sso_linked=1", status_code=303)
        _clear_oidc_state(request, response)
        response.headers["Cache-Control"] = "no-store"
        return response

    # OIDC_AUTO_CREATE may just have added an account; let the users-exist check
    # notice now rather than whenever its cache next expires.
    invalidate_users_cache()
    token = create_session(user["id"])
    response = RedirectResponse(_app_path(_oidc_return_page(request), request) + "?sso=1", status_code=303)
    # Handed to the UI exactly once, then cleared by /api/auth/oidc/session.
    # HttpOnly, so nothing on the page can read it, and scoped to the OIDC routes
    # so it never rides along with an ordinary app request.
    response.set_cookie(
        OIDC_SESSION_HANDOFF, token, max_age=120,
        path=_app_path("/api/auth/oidc", request), httponly=True, samesite="lax",
        secure=_is_https_request(request),
    )
    _clear_oidc_state(request, response)
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/api/auth/oidc/session")
def oidc_session(request: Request):
    """Trade the callback's one-shot cookie for the Bearer token the UI stores."""
    # Checked before the cookie: with SSO off the whole group must look absent, as
    # /login and /callback already do, rather than answering 401 to a stranger.
    if not oidc.is_enabled():
        raise HTTPException(status_code=404, detail="Single sign-on is not enabled")
    token = request.cookies.get(OIDC_SESSION_HANDOFF, "")
    if not token:
        raise HTTPException(status_code=401, detail="No single sign-on session to collect")
    user = get_session_user(token)
    if not user:
        raise HTTPException(status_code=401, detail="That single sign-on session has expired")

    response = JSONResponse({
        "token": token,
        "user": {
            "id": user["id"],
            "username": user["username"],
            "role": user["role"],
            "force_password_change": bool(user["force_password_change"]),
        },
    })
    response.delete_cookie(OIDC_SESSION_HANDOFF, path=_app_path("/api/auth/oidc", request))
    response.headers["Cache-Control"] = "no-store"
    return response


def _require_sso_account(request: Request) -> str:
    """The signed-in account for the link routes, or a reason there is none."""
    if not oidc.is_enabled():
        raise HTTPException(status_code=404, detail="Single sign-on is not enabled")
    if request.state.user_id is None:
        raise HTTPException(status_code=400, detail="Linking needs a signed-in account")
    return request.state.user_id


@router.get("/api/auth/oidc/link")
def oidc_link_status(request: Request):
    """Whether the signed-in account is linked to an identity."""
    return {"linked": oidc.is_linked(_require_sso_account(request))}


@router.post("/api/auth/oidc/link")
def oidc_link_start(request: Request):
    """Start linking the signed-in account to an identity at the provider.

    The safe way to tie an existing account to SSO: the caller has proved who they
    are here with a session, and the round trip proves who they are there. The
    page cannot navigate with a Bearer header, so this returns the provider URL
    for the page to follow, and sets the same state cookie a sign-in does.
    """
    user_id = _require_sso_account(request)
    base = _oidc_base_url(request)
    scheme, host = base.split("://", 1)
    try:
        target, state = oidc.begin_login(oidc.redirect_uri(scheme, host, ""), link_user_id=user_id)
    except oidc.OIDCError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    response = JSONResponse({"url": target})
    _set_oidc_state(request, response, state)
    return response


@router.delete("/api/auth/oidc/link")
def oidc_unlink_self(request: Request):
    """Unlink the signed-in account. Its password, if it has one, still works."""
    oidc.unlink_user(_require_sso_account(request))
    return {"ok": True}


@router.delete("/api/users/{user_id}/oidc")
def oidc_unlink_user(request: Request, user_id: str):
    """Admin: unlink someone's identity, say after it was recreated at the provider."""
    _require_admin(request)
    if not get_user_by_id(user_id):
        raise HTTPException(status_code=404, detail="User not found")
    oidc.unlink_user(user_id)
    return {"ok": True}


@router.post("/api/auth/download-token")
def issue_download_token(request: Request, body: DownloadTokenRequest):
    """Issue a short-lived single-use token for downloading one specific job."""
    job_id = (body.job_id or "").strip()
    if not job_id:
        raise HTTPException(status_code=400, detail="job_id is required")

    # Single-user mode has no session token in play; direct links are fine.
    if request.state.user_id is None:
        return {"url": _app_path(f"/api/jobs/{job_id}/download", request), "expires_in": 0}

    user_id = request.state.user_id
    is_admin = request.state.is_admin
    with db_conn() as conn:
        _scope_frag, _scope_params = _user_scope(user_id, is_admin)
        row = conn.execute(
            f"""SELECT 1 FROM jobs
                WHERE id = ?
                  AND status IN ('completed', 'completed_with_errors')
                  AND COALESCE(file_deleted, 0) = 0
                  AND {_scope_frag}
                LIMIT 1""",
            (job_id, *_scope_params),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Job not found")

    token = create_download_token(user_id, job_id)
    return {
        "url": _app_path(f"/api/jobs/{job_id}/download?download_token={token}", request),
        "expires_in": DOWNLOAD_TOKEN_TTL_SECONDS,
    }


@router.post("/api/auth/stream-token")
def issue_stream_token(request: Request, response: Response):
    """Set a short-lived HttpOnly cookie for headerless audio range requests."""
    response.headers["Cache-Control"] = "no-store"
    # Single-user mode has no session token in play; the endpoints are open anyway.
    if request.state.user_id is None:
        return {"expires_in": 0}

    token = create_stream_token(request.state.user_id)
    response.set_cookie(
        STREAM_COOKIE_NAME, token, max_age=STREAM_TOKEN_TTL_SECONDS,
        path=_app_path("/api", request), httponly=True, samesite="strict",
        secure=_is_https_request(request),
    )
    return {"expires_in": STREAM_TOKEN_TTL_SECONDS}


@router.put("/api/auth/password")
def change_own_password(request: Request, body: ChangePasswordRequest):
    if request.state.user_id is None:
        raise HTTPException(status_code=400, detail="Password change not available in single-user mode")
    user = get_user_by_id(request.state.user_id)
    if not user or not verify_password(body.current_password, user["password_hash"]):
        raise HTTPException(status_code=401, detail="Current password incorrect")
    if not body.new_password or len(body.new_password) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters")
    current_token = None
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        current_token = auth_header[7:].strip() or None
    update_password(request.state.user_id, body.new_password, keep_session_token=current_token)
    return {"ok": True}


@router.get("/api/users")
def get_users(request: Request):
    _require_admin(request)
    return {"users": list_users()}


@router.post("/api/users")
def create_new_user(request: Request, body: CreateUserRequest):
    _require_admin(request)
    if body.role not in ("admin", "user", "peon"):
        raise HTTPException(status_code=400, detail="Role must be 'admin', 'user', or 'peon'")
    if not body.username:
        raise HTTPException(status_code=400, detail="Username cannot be empty")
    if not body.password or len(body.password) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters")
    # First user must be admin; they inherit the single-user instance
    with db_conn() as conn:
        user_count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    if user_count == 0 and body.role != "admin":
        raise HTTPException(status_code=400, detail="The first account must be an admin")
    first_user = user_count == 0
    # Adding the 2nd account flips us from single-user to session-required mode.
    # The current admin has no session, so subsequent requests will 401; the
    # frontend uses this flag to bounce them to login instead of leaving the
    # user list stuck on the old single-user view.
    crosses_into_session_mode = user_count == 1
    try:
        new_id = create_user(body.username, body.password, body.role)
    except ValueError:
        raise HTTPException(status_code=409, detail="Username already exists")
    invalidate_users_cache()
    return {
        "ok": True,
        "user_id": new_id,
        "first_user": first_user,
        "requires_login": crosses_into_session_mode,
    }


@router.delete("/api/users/{user_id}")
def remove_user(request: Request, user_id: str):
    _require_admin(request)
    if user_id == request.state.user_id:
        raise HTTPException(status_code=400, detail="Cannot delete your own account")
    if not get_user_by_id(user_id):
        raise HTTPException(status_code=404, detail="User not found")
    delete_user(user_id)
    invalidate_users_cache()
    return {"ok": True}


@router.put("/api/users/{user_id}/password")
def admin_set_password(request: Request, user_id: str, body: SetUserPasswordRequest):
    _require_admin(request)
    if not get_user_by_id(user_id):
        raise HTTPException(status_code=404, detail="User not found")
    if not body.new_password or len(body.new_password) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters")
    update_password(user_id, body.new_password)
    return {"ok": True}


@router.put("/api/users/{user_id}/role")
def set_user_role(request: Request, user_id: str, body: SetUserRoleRequest):
    _require_admin(request)
    if body.role not in ("admin", "user", "peon"):
        raise HTTPException(status_code=400, detail="Role must be 'admin', 'user', or 'peon'")
    if not get_user_by_id(user_id):
        raise HTTPException(status_code=404, detail="User not found")
    if user_id == request.state.user_id:
        raise HTTPException(status_code=400, detail="Cannot change your own role")
    with db_conn() as conn:
        conn.execute("UPDATE users SET role = ? WHERE id = ?", (body.role, user_id))
        conn.commit()
    return {"ok": True}


@router.put("/api/users/{user_id}/force-password-change")
def flag_password_reset(request: Request, user_id: str):
    """Flag a user's account so they must set a new password on next login."""
    _require_admin(request)
    if user_id == request.state.user_id:
        raise HTTPException(status_code=400, detail="Cannot force-reset your own password")
    if not get_user_by_id(user_id):
        raise HTTPException(status_code=404, detail="User not found")
    with db_conn() as conn:
        conn.execute("UPDATE users SET force_password_change = 1 WHERE id = ?", (user_id,))
        # Also kill all their active sessions; they'll need to log in fresh and change immediately
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        conn.commit()
    return {"ok": True}
