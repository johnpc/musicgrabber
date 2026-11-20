"""
MusicGrabber - Retag routes

Applying a MusicBrainz release to an album folder already in the library
(GitLab #114 part 3), or to one file of it: what the folder or file says about
itself, the albums a recording is on, the pressings of a release group to
choose from, the old-against-new preview, and the apply. The work itself is
metadata.retag; this is who may ask, and about which folder or file.
"""

import threading
from contextlib import nullcontext
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request

from core.constants import AUDIO_EXTENSIONS, MUSIC_DIR
from core.db import db_conn
from core.models import _UUID_RE, RetagRequest
from core.settings import get_albums_dir, get_setting, get_singles_dir
from core.utils import authoritative_audio_file, spawn_daemon_thread
from downloads.finish import retag_download_destination
from downloads.media_servers import trigger_jellyfin_scan, trigger_navidrome_scan, trigger_plex_scan
from library import library_index
from metadata import retag
from metadata.mbtags import fetch_release_for_tags
from metadata.musicbrainz import MusicBrainzUnavailable, recording_with_releases
from metadata.releases import browse_release_pressings, parse_musicbrainz_release_url
from routes.common import _forbid_peons
from routes.player import _clean_rel

router = APIRouter()

# An album, a box set at a push. Past this it is a library, not a folder.
_MAX_FILES = 300
# One apply at a time: two at once on one folder would each write half the other's plan.
_APPLY_LOCK = threading.Lock()
_NOT_FOR_PEONS = "Retagging the library is not available to this account"


def _library_path(user_id: str | None, rel: str) -> tuple[Path, Path]:
    """(music root, the vetted relative path beneath it). A 400 for one that tries anything."""
    root = Path(get_setting("music_dir", str(MUSIC_DIR), user_id=user_id))
    return root, root / _clean_rel(rel)


def _album_folder(user_id: str | None, folder: str) -> tuple[Path, list[Path]]:
    """The folder a request names and the audio files directly in it, each vetted.

    A 400 for a path that tries anything, a 404 for one that is not a folder in
    this user's library. Files that fail authoritative_audio_file (symlinks,
    anything resolving outside the library) are simply not part of the album.
    """
    root, path = _library_path(user_id, folder)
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


def _single_file(user_id: str | None, file: str) -> Path:
    """The one audio file a request names, vetted as hard as the folder's files.

    A 404 for anything that is not a real audio file in this user's library: a
    symlink, a file in a symlinked folder, one resolving outside, or one with an
    extension we do not deal in.
    """
    root, path = _library_path(user_id, file)
    missing = HTTPException(status_code=404, detail="That file is not in your library")
    try:
        # The configured root may itself be a symlink. Below it the requested
        # path must name the file directly, including every parent directory.
        if path.resolve(strict=True) != root.resolve(strict=True) / path.relative_to(root):
            raise missing
    except (OSError, RuntimeError):
        raise missing
    if not authoritative_audio_file(str(path), user_id=user_id):
        raise missing
    return path


def _resolve_target(user_id: str | None, folder: str | None, file: str | None) -> tuple[Path, list[Path], bool]:
    """(the folder, the files to plan for, whether it is one file on its own)."""
    if file:
        path = _single_file(user_id, file)
        return path.parent, [path], True
    path, files = _album_folder(user_id, folder or "")
    return path, files, False


def _in_singles_folder(folder: Path, user_id: str | None) -> bool:
    """Recognise a dedicated Singles tree even when every track has the same fallback album tag."""
    root = Path(get_setting("music_dir", str(MUSIC_DIR), user_id=user_id)).resolve()
    singles = get_singles_dir(user_id).resolve()
    albums = get_albums_dir(user_id).resolve()
    folder = folder.resolve()
    return (singles != root and singles != albums and folder.is_relative_to(singles)
            and not (albums.is_relative_to(singles) and folder.is_relative_to(albums)))


def _download_in_progress(folder: Path, file: Path | None = None) -> bool:
    """An album download still filling this folder would tag its newcomers from
    the old neighbours, half way through us changing them.

    For one file, only a job writing that very file counts: a queued single has
    no destination yet, so it cannot be this one, and another song by the same
    artist downloading into Singles is no reason to wait.
    """
    with db_conn() as conn:
        if file is not None:
            return conn.execute(
                "SELECT 1 FROM jobs WHERE final_path = ? AND status IN ('queued', 'downloading') LIMIT 1",
                (str(file),),
            ).fetchone() is not None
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


def _plan(body: RetagRequest, user_id: str | None, folder: Path, files: list[Path],
          single: bool, release: dict) -> dict:
    try:
        return retag.build_plan(files, release, body.policy, single=single,
                                track_mbid=body.track_mbid, disc=body.disc, position=body.position,
                                shared_folder=not single and _in_singles_folder(folder, user_id))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


def _target(body: RetagRequest) -> dict:
    return {"file": _clean_rel(body.file)} if body.file else {"folder": _clean_rel(body.folder)}


@router.get("/api/retag/folder")
def retag_folder(folder: str, request: Request):
    """What an album folder says about itself: its tracks, album and artist
    tags, the album IDs it carries, and the release to suggest."""
    _forbid_peons(request, _NOT_FOR_PEONS)
    user_id = request.state.user_id
    path, files = _album_folder(user_id, folder)
    summary = retag.folder_summary(files, path, shared_folder=_in_singles_folder(path, user_id))
    summary["folder"] = _clean_rel(folder)
    summary["suggested_release"] = None
    if summary["suggested_release_mbid"]:
        release = fetch_release_for_tags(summary["suggested_release_mbid"])
        if release:
            summary["suggested_release"] = retag.release_summary(release)
    return summary


@router.get("/api/retag/file")
def retag_file(file: str, request: Request):
    """What one file says about itself: title, artist, album, and the IDs it
    carries, with the release its album ID names, if any."""
    _forbid_peons(request, _NOT_FOR_PEONS)
    path = _single_file(request.state.user_id, file)
    summary = retag.file_summary(path)
    summary["file"] = _clean_rel(file)
    summary["suggested_release"] = None
    if summary["suggested_release_mbid"]:
        release = fetch_release_for_tags(summary["suggested_release_mbid"])
        if release:
            summary["suggested_release"] = retag.release_summary(release)
    return summary


@router.get("/api/retag/recordings")
def retag_recordings(request: Request, file: str = "", artist: str = "", title: str = ""):
    """The albums a recording is on, grouped by release group, studio albums first.

    Takes a file, whose recording ID, ISRC, or artist and title find the
    recording, or an artist and title. Picking a group then lists its pressings.
    """
    _forbid_peons(request, _NOT_FOR_PEONS)
    recording_mbid = isrc = ""
    if file:
        info = retag.file_summary(_single_file(request.state.user_id, file))
        recording_mbid, isrc = info["recording_mbid"], info["isrc"]
        artist, title = artist or info["artist"], title or info["title"]
    artist, title = artist.strip()[:256], title.strip()[:256]
    if not (recording_mbid or isrc or (artist and title)):
        raise HTTPException(status_code=400, detail="Give a file, or an artist and a title")
    recording = recording_with_releases(recording_mbid, isrc, artist, title)
    if not recording:
        raise HTTPException(status_code=503, detail="MusicBrainz could not describe that recording just now. "
                                                    "Try again in a moment, or search for the album by name.")
    return {"recording_mbid": recording.get("id") or "", "title": recording.get("title") or "",
            "groups": retag.group_recording_releases(recording)}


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
    user_id = request.state.user_id
    folder, files, single = _resolve_target(user_id, body.folder, body.file)
    plan = _plan(body, user_id, folder, files, single, _release(body.release_mbid))
    return {**_target(body), **retag.public_plan(plan)}


@router.post("/api/retag/apply")
def retag_apply(body: RetagRequest, request: Request):
    """Apply the release. The plan is worked out again here, never taken from the
    browser, and replacing IDs the files already carry needs confirm_replace_ids."""
    _forbid_peons(request, _NOT_FOR_PEONS)
    user_id = request.state.user_id
    if not _APPLY_LOCK.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="Another retag is still being written; try again when it finishes")
    try:
        folder, files, single = _resolve_target(user_id, body.folder, body.file)
        release = _release(body.release_mbid)
        guard = retag_download_destination(files[0]) if single else nullcontext(False)
        with guard as downloading:
            if downloading or _download_in_progress(folder, files[0] if single else None):
                what = "file" if single else "album"
                raise HTTPException(status_code=409, detail=f"This {what} has a download in progress; "
                                                            "wait for it to finish before retagging it")
            plan = _plan(body, user_id, folder, files, single, release)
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
    albuminfo = False
    if result["written"] and not single and not plan["mixed"]:
        albuminfo = retag.update_albuminfo(folder, release)
    if result["written"]:
        spawn_daemon_thread(trigger_navidrome_scan, user_id=user_id)
        spawn_daemon_thread(trigger_jellyfin_scan, user_id=user_id)
        spawn_daemon_thread(trigger_plex_scan, user_id=user_id)
    return {
        **_target(body),
        "success": not result["failed"],
        "written": len(result["written"]),
        "unchanged": result["unchanged"],
        "failed": result["failed"],
        "albuminfo_updated": albuminfo,
        "release": plan["release"],
    }
