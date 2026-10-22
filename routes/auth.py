"""
MusicGrabber - Auth and user routes

Logging in and out, short-lived download and stream tokens, passwords, and the
admin's user management.
"""

from fastapi import APIRouter, HTTPException, Request, Response

from core.auth import (
    verify_password, create_session, delete_session, get_user_by_username, get_user_by_id,
    list_users, create_user, update_password, delete_user, clear_failed_login,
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
from routes.common import _app_path, _user_scope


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
    if not user or not user.get("is_active") or not password_ok:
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
    if not request.state.is_admin:
        raise HTTPException(status_code=403, detail="Admin access required")
    return {"users": list_users()}


@router.post("/api/users")
def create_new_user(request: Request, body: CreateUserRequest):
    if not request.state.is_admin:
        raise HTTPException(status_code=403, detail="Admin access required")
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
    if not request.state.is_admin:
        raise HTTPException(status_code=403, detail="Admin access required")
    if user_id == request.state.user_id:
        raise HTTPException(status_code=400, detail="Cannot delete your own account")
    if not get_user_by_id(user_id):
        raise HTTPException(status_code=404, detail="User not found")
    delete_user(user_id)
    invalidate_users_cache()
    return {"ok": True}


@router.put("/api/users/{user_id}/password")
def admin_set_password(request: Request, user_id: str, body: SetUserPasswordRequest):
    if not request.state.is_admin:
        raise HTTPException(status_code=403, detail="Admin access required")
    if not get_user_by_id(user_id):
        raise HTTPException(status_code=404, detail="User not found")
    if not body.new_password or len(body.new_password) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters")
    update_password(user_id, body.new_password)
    return {"ok": True}


@router.put("/api/users/{user_id}/role")
def set_user_role(request: Request, user_id: str, body: SetUserRoleRequest):
    if not request.state.is_admin:
        raise HTTPException(status_code=403, detail="Admin access required")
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
    if not request.state.is_admin:
        raise HTTPException(status_code=403, detail="Admin access required")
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
