"""
MusicGrabber - Scrobbling routes

Settings, Connections: what each account sends to ListenBrainz and Last.fm, and
connecting Last.fm. ListenBrainz needs no route of its own beyond its Test
button (routes/connection_tests.py): its token is an ordinary setting.

Everything is the asking account's own. Peons have no Settings and are refused.
"""

from fastapi import APIRouter, HTTPException, Request

from core.models import LastfmFinishRequest
from core.settings import _is_env_override, get_setting, set_account_settings
from library import scrobbles
from routes.common import _forbid_peons
from toolkit import lastfm


router = APIRouter()


def _lastfm_app() -> tuple[str, str]:
    key, secret = get_setting("lastfm_api_key", ""), get_setting("lastfm_api_secret", "")
    if not (key and secret):
        raise HTTPException(
            status_code=409,
            detail="Last.fm needs an API key and secret first. An admin adds them in Settings, Connections, Last.fm.",
        )
    return key, secret


def _refuse_if_locked(user_id: str | None) -> None:
    if _is_env_override("lastfm_session_key", user_id) or _is_env_override("lastfm_user", user_id):
        raise HTTPException(status_code=409, detail="The Last.fm connection is set by environment variable")


@router.get("/api/scrobbling/status")
def scrobbling_status(http_request: Request):
    """Connected or not, as whom, and how many listens are waiting, per service."""
    _forbid_peons(http_request)
    return scrobbles.status(http_request.state.user_id)


@router.post("/api/scrobbling/lastfm/connect")
def lastfm_connect(http_request: Request):
    """Step one: a token for the listener to approve on last.fm, and where to do it."""
    _forbid_peons(http_request)
    _refuse_if_locked(http_request.state.user_id)
    key, secret = _lastfm_app()
    try:
        token = lastfm.get_token(key, secret)
    except lastfm.LastfmError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return {"url": lastfm.auth_url(key, token), "token": token}


@router.post("/api/scrobbling/lastfm/finish")
def lastfm_finish(body: LastfmFinishRequest, http_request: Request):
    """Step two: the approved token swapped for a session key, kept for this account."""
    _forbid_peons(http_request)
    user_id = http_request.state.user_id
    _refuse_if_locked(user_id)
    key, secret = _lastfm_app()
    try:
        session_key, name = lastfm.get_session(key, secret, body.token)
    except lastfm.LastfmError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    set_account_settings(user_id, {"lastfm_session_key": session_key, "lastfm_user": name})
    return scrobbles.status(user_id)["lastfm"]


@router.post("/api/scrobbling/lastfm/disconnect")
def lastfm_disconnect(http_request: Request):
    """Forget the session, and the listens still waiting to go with it."""
    _forbid_peons(http_request)
    user_id = http_request.state.user_id
    _refuse_if_locked(user_id)
    set_account_settings(user_id, {"lastfm_session_key": "", "lastfm_user": ""})
    scrobbles.forget(user_id, "lastfm")
    return scrobbles.status(user_id)["lastfm"]
