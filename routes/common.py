"""
MusicGrabber - Shared route helpers

Small things several areas of the API lean on: who is asking (and whether they
are a peon), scoping rows to them, the app's own URL prefix, checking a
requested job against how its source identifies results, showing a job's
conversion intent, and the MIME types audio is served with. No routes here.
"""

from pathlib import Path

from fastapi import HTTPException, Request

from core.constants import ROOT_PATH
from core.settings import get_setting_bool
from core.utils import is_valid_youtube_id
from search.source_urls import validate_source_url
import sources
from toolkit.slskd import slskd_handle
from toolkit.ytdlp import youtube_watch_url


def _job_source_url(source_id: str, *, video_id: str | None = None, source_url: str | None = None,
                    slskd_username: str | None = None, slskd_filename: str | None = None,
                    what: str = "download") -> str:
    """Check a requested job against how its source identifies results.

    Returns the source_url the job should record. Raises ValueError with a
    message fit for a 400. The caller picks both the source and the URL, so the
    two agreeing is something we check, not something we assume.
    """
    registered = sources.get(source_id)
    if registered is None:
        # A retired source (MP3Phoenix, most recently) can still turn up from a
        # browser tab opened before the upgrade.
        raise ValueError(f"Unknown source: {source_id}")
    if registered.identified_by == "video_id":
        if not video_id or not is_valid_youtube_id(video_id):
            raise ValueError("Invalid YouTube video ID")
        return youtube_watch_url(video_id)
    if registered.identified_by == "slskd":
        if not (slskd_username and slskd_filename):
            raise ValueError(f"{registered.label} {what} requires username and filename")
        return slskd_handle(slskd_username, slskd_filename)
    if not source_url:
        raise ValueError(f"{registered.label} {what} requires source_url")
    return validate_source_url(source_id, source_url)


def bin_library_file(path: Path, user_id: str | None) -> list[str]:
    """Move a vetted library file (and its lyrics) to the Trash. Returns the names binned.

    The caller vets `path` first (authoritative_audio_file). If the bin cannot take
    it, this is a 500 and the file stays exactly where it is: "moved to Trash" must
    never quietly turn into "gone".
    """
    from core.utils import move_to_trash
    trash_path = move_to_trash(path, user_id=user_id)
    if not trash_path:
        raise HTTPException(
            status_code=500,
            detail="Could not move the file to the bin, so it has been left where it is",
        )
    names = [path.name]
    lrc_trash = trash_path.with_suffix(".lrc")
    if lrc_trash.exists():
        names.append(lrc_trash.name)
    return names


def _request_root_path(request: Request | None = None) -> str:
    """Return the externally-visible app prefix, normalised like '/musicgrabber'."""
    raw = ""
    if request is not None:
        raw = (request.scope.get("root_path") or "").strip()
    raw = raw or ROOT_PATH
    if not raw or raw == "/":
        return ""
    return "/" + raw.strip("/")


def _app_path(path: str, request: Request | None = None) -> str:
    """Prefix an app-local path with the configured root path."""
    path = path if path.startswith("/") else f"/{path}"
    root_path = _request_root_path(request)
    return f"{root_path}{path}" if root_path else path


def _user_scope(user_id: str | None, is_admin: bool) -> tuple[str, tuple]:
    """Return a SQL WHERE fragment and params for scoping rows to the current user.

    Admins see their own rows plus legacy rows (user_id IS NULL) left over from
    single-user mode. Regular users see only their own rows; legacy rows are
    the admin's history, not theirs.

    Usage:
        frag, params = _user_scope(user_id, is_admin)
        conn.execute(f"SELECT ... FROM jobs WHERE {frag}", params)
    """
    if is_admin:
        return "(user_id = ? OR user_id IS NULL)", (user_id,)
    return "user_id = ?", (user_id,)


def _is_peon(request: Request) -> bool:
    user = getattr(request.state, "user", None) or {}
    return user.get("role") == "peon"


def _require_admin(request: Request) -> None:
    if not request.state.is_admin:
        raise HTTPException(status_code=403, detail="Admin access required")


def _may_read_playlist(request: Request, platform) -> None:
    """Admins only, for a playlist read through the server's own account."""
    if platform is not None and platform.admin_only:
        _require_admin(request)


def _forbid_peons(request: Request, detail: str = "Not available to this account") -> None:
    """For things the UI already hides from peons; this is the server agreeing."""
    if _is_peon(request):
        raise HTTPException(status_code=403, detail=detail)


def _enforce_peon_format(request: Request, body) -> None:
    """Peons cannot toggle conversion on or off. Force their requests onto whatever
    the admin has set globally for the default conversion mode. Belt to the UI's braces:
    the toggle is hidden, but a peon with the dev tools open could still try to send
    their own value, so we overwrite it server-side."""
    if not _is_peon(request):
        return
    if hasattr(body, "convert_audio"):
        body.convert_audio = get_setting_bool("default_convert_audio", False)


def _expose_conversion_intent(row: dict) -> dict:
    """Normalise the conversion flag and keep the pre-v4 field name alongside it.

    The column is honest now, so this exists only for clients written against the
    old name. Works for jobs, watched playlists and watched artists alike; they all
    carry the same flag under the same column.
    """
    convert_audio = bool(row.get("convert_audio", 0))
    row["convert_audio"] = convert_audio
    row["convert_to_flac"] = convert_audio
    return row


_AUDIO_MIME_TYPES = {
    ".flac": "audio/flac", ".opus": "audio/ogg", ".ogg": "audio/ogg",
    ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".webm": "audio/webm",
    ".aif": "audio/aiff", ".aiff": "audio/aiff",
}
