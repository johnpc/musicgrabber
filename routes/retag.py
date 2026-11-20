"""
MusicGrabber - Retag routes

Applying a MusicBrainz release to an album folder already in the library
(GitLab #114 part 3): what the folder says about itself, the pressings of a
release group to choose from, the old-against-new preview, and the apply.
The work itself is metadata.retag; this is who may ask, and about which folder.
"""

import threading
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request

from core.constants import AUDIO_EXTENSIONS, MUSIC_DIR
from core.db import db_conn
from core.models import _UUID_RE, RetagRequest
from core.settings import get_setting
from core.utils import authoritative_audio_file, spawn_daemon_thread
from downloads.media_servers import trigger_jellyfin_scan, trigger_navidrome_scan, trigger_plex_scan
from library import library_index
from metadata import retag
from metadata.mbtags import fetch_release_for_tags
from metadata.musicbrainz import MusicBrainzUnavailable
from metadata.releases import browse_release_pressings, parse_musicbrainz_release_url
from routes.common import _forbid_peons
from routes.player import _clean_rel

router = APIRouter()

# An album, a box set at a push. Past this it is a library, not a folder.
_MAX_FILES = 300
# One apply at a time: two at once on one folder would each write half the other's plan.
_APPLY_LOCK = threading.Lock()
_NOT_FOR_PEONS = "Retagging the library is not available to this account"


def _album_folder(user_id: str | None, folder: str) -> tuple[Path, list[Path]]:
    """The folder a request names and the audio files directly in it, each vetted.

    A 400 for a path that tries anything, a 404 for one that is not a folder in
    this user's library. Files that fail authoritative_audio_file (symlinks,
    anything resolving outside the library) are simply not part of the album.
    """
    rel = _clean_rel(folder)
    root = Path(get_setting("music_dir", str(MUSIC_DIR), user_id=user_id))
    path = root / rel
    try:
        if path.is_symlink() or not path.is_dir() or root.resolve() not in path.resolve(strict=True).parents:
            raise HTTPException(status_code=404, detail="That folder is not in your library")
        names = sorted(p for p in path.iterdir() if p.suffix.lower() in AUDIO_EXTENSIONS)
    except OSError:
        raise HTTPException(status_code=404, detail="That folder is not in your library")
    files = [p for p in names if authoritative_audio_file(str(p), user_id=user_id)]
    if not files:
        raise HTTPException(status_code=400, detail="There are no audio files directly in that folder")
    if len(files) > _MAX_FILES:
        raise HTTPException(status_code=400, detail=f"That folder holds {len(files)} tracks; "
                                                    "apply a release to one album folder at a time")
    return path, files


def _download_in_progress(folder: Path) -> bool:
    """An album download still filling this folder would tag its newcomers from
    the old neighbours, half way through us changing them."""
    with db_conn() as conn:
        return conn.execute(
            """SELECT 1 FROM jobs WHERE override_dir = ? AND status IN ('queued', 'downloading')
               UNION ALL
               SELECT 1 FROM bulk_imports WHERE override_dir = ? AND status IN ('pending', 'processing')
               LIMIT 1""", (str(folder), str(folder)),
        ).fetchone() is not None


def _release(release_mbid: str) -> dict:
    if not release_mbid:
        raise HTTPException(status_code=400, detail="Choose a release first")
    release = fetch_release_for_tags(release_mbid)
    if not release:
        raise HTTPException(status_code=503, detail="MusicBrainz could not describe that release just now. "
                                                    "Try again in a moment.")
    return release


def _plan(body: RetagRequest, request: Request) -> tuple[Path, dict, dict]:
    folder, files = _album_folder(request.state.user_id, body.folder)
    release = _release(body.release_mbid)
    try:
        plan = retag.build_plan(files, release, body.policy)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return folder, release, plan


@router.get("/api/retag/folder")
def retag_folder(folder: str, request: Request):
    """What an album folder says about itself: its tracks, album and artist
    tags, the album IDs it carries, and the release to suggest."""
    _forbid_peons(request, _NOT_FOR_PEONS)
    path, files = _album_folder(request.state.user_id, folder)
    summary = retag.folder_summary(files, path)
    summary["folder"] = _clean_rel(folder)
    summary["suggested_release"] = None
    if summary["suggested_release_mbid"]:
        release = fetch_release_for_tags(summary["suggested_release_mbid"])
        if release:
            summary["suggested_release"] = retag.release_summary(release)
    return summary


@router.get("/api/retag/pressings")
def retag_pressings(request: Request, release_group: str = "", url: str = ""):
    """The pressings of a release group, oldest first.

    Takes a release group picked from a search, or a pasted MusicBrainz link: a
    release link lists its siblings with that release selected.
    """
    _forbid_peons(request, _NOT_FOR_PEONS)
    selected = None
    group = release_group.strip().lower()
    if not group:
        parsed = parse_musicbrainz_release_url(url)
        if not parsed:
            raise HTTPException(status_code=400, detail="Paste a MusicBrainz release or release-group link")
        kind, mbid = parsed
        if kind == "release-group":
            group = mbid
        else:
            release = _release(mbid)
            selected = mbid
            group = (release.get("release-group") or {}).get("id") or ""
            if not group:
                return {"release_group_mbid": "", "selected_release_mbid": selected,
                        "pressings": [retag.release_summary(release)]}
    if not _UUID_RE.match(group):
        raise HTTPException(status_code=400, detail="Invalid release group")
    try:
        releases = browse_release_pressings(group)
    except MusicBrainzUnavailable as exc:
        raise HTTPException(status_code=503, detail=f"MusicBrainz unreachable: {exc}. Try again in a moment.")
    return {"release_group_mbid": group, "selected_release_mbid": selected,
            "pressings": [retag.release_summary(r) for r in releases]}


@router.post("/api/retag/preview")
def retag_preview(body: RetagRequest, request: Request):
    """What applying the release would do to every track, field by field.
    Writes nothing."""
    _forbid_peons(request, _NOT_FOR_PEONS)
    _folder, _release_data, plan = _plan(body, request)
    return {"folder": _clean_rel(body.folder), **retag.public_plan(plan)}


@router.post("/api/retag/apply")
def retag_apply(body: RetagRequest, request: Request):
    """Apply the release. The plan is worked out again here, never taken from the
    browser, and replacing IDs the files already carry needs confirm_replace_ids."""
    _forbid_peons(request, _NOT_FOR_PEONS)
    user_id = request.state.user_id
    if not _APPLY_LOCK.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="Another retag is still being written; try again when it finishes")
    try:
        folder, release, plan = _plan(body, request)
        if _download_in_progress(folder):
            raise HTTPException(status_code=409, detail="This album has a download in progress; "
                                                        "wait for it to finish before retagging it")
        if plan["replaces_ids"] and not body.confirm_replace_ids:
            raise HTTPException(status_code=409, detail=f"{plan['replaces_ids']} file(s) already carry MusicBrainz IDs "
                                                        "this would replace or remove; confirm to go ahead")
        result = retag.apply_plan(plan)
    finally:
        _APPLY_LOCK.release()

    # The index read these files before their tags changed; read them again.
    for path in result["written"]:
        library_index.remove_file(path)
        library_index.index_file(path)
    albuminfo = retag.update_albuminfo(folder, release) if result["written"] else False
    if result["written"]:
        spawn_daemon_thread(trigger_navidrome_scan, user_id=user_id)
        spawn_daemon_thread(trigger_jellyfin_scan, user_id=user_id)
        spawn_daemon_thread(trigger_plex_scan, user_id=user_id)
    return {
        "success": not result["failed"],
        "written": len(result["written"]),
        "unchanged": result["unchanged"],
        "failed": result["failed"],
        "albuminfo_updated": albuminfo,
        "release": plan["release"],
    }
