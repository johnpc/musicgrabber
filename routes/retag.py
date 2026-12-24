"""
MusicGrabber - Retag routes

Applying a MusicBrainz release to an album folder already in the library
(GitLab #114 part 3), to one file of it, or to several files picked together:
what the folder or file says about itself, the albums a recording is on, the
pressings of a release group to choose from, the release's front cover, the
old-against-new preview, and the apply. The work itself is metadata.retag;
this is who may ask, and about which folder or files.
"""

import re
import threading
from contextlib import nullcontext
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request, Response

from core.constants import AUDIO_EXTENSIONS, MUSIC_DIR
from core.db import db_conn
from core.models import _UUID_RE, RetagDefaultsRequest, RetagRequest
from core.settings import (
    _is_env_override, get_albums_dir, get_setting, get_singles_dir, set_setting, set_user_setting,
)
from core.utils import authoritative_audio_file, spawn_daemon_thread
from downloads.finish import retag_download_destinations
from downloads.media_servers import trigger_jellyfin_scan, trigger_navidrome_scan, trigger_plex_scan
from library import library_index
from metadata import retag
from metadata.coverart import fetch_release_cover, folder_cover_files, replace_folder_cover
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
_DEFAULTS_KEY = "retag_default_policy"
# A pasted musicbrainz.org/recording/<mbid> link, or the bare ID.
_RECORDING_LINK_RE = re.compile(
    r'^(?:https?://(?:[a-z]+\.)?musicbrainz\.org/recording/)?([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})(?:[/?#].*)?$',
    re.IGNORECASE,
)


def _saved_defaults(user_id: str | None) -> tuple[dict, str]:
    """(this account's retag defaults, why the saved ones could not be used, or "").

    Broken defaults, most likely a typo in RETAG_DEFAULT_POLICY, fall back to
    the built-in ones and say so, rather than refusing every retag."""
    try:
        return retag.parse_defaults(get_setting(_DEFAULTS_KEY, "", user_id=user_id),
                                    saved_in_app=not _is_env_override(_DEFAULTS_KEY, user_id)), ""
    except ValueError as exc:
        where = "RETAG_DEFAULT_POLICY" if _is_env_override(_DEFAULTS_KEY, user_id) else "The saved defaults"
        return retag.builtin_defaults(), f"{where} could not be used ({exc}), so the built-in defaults apply."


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


def _resolve_target(user_id: str | None, body: RetagRequest) -> tuple[Path | None, list[Path], str]:
    """(the folder, the files to plan for, and the mode: folder, single, or selected).

    Selected files are vetted one by one, exactly as a single is; their folder
    is None unless they all share one.
    """
    if body.file:
        path = _single_file(user_id, body.file)
        return path.parent, [path], "single"
    if body.files:
        files = list(dict.fromkeys(_single_file(user_id, name) for name in body.files))
        parents = {path.parent for path in files}
        return (parents.pop() if len(parents) == 1 else None), files, "selected"
    path, files = _album_folder(user_id, body.folder or "")
    return path, files, "folder"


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


def _cover_art(release: dict) -> tuple[bytes, str, str] | None:
    summary = retag.release_summary(release)
    return fetch_release_cover(summary["release_mbid"], summary["artist"], summary["title"])


def _plan(body: RetagRequest, user_id: str | None, folder: Path | None, files: list[Path],
          mode: str, release: dict) -> dict:
    defaults, defaults_error = _saved_defaults(user_id)
    cover = body.cover or defaults["cover"]
    art = _cover_art(release) if cover == "replace" else None
    try:
        plan = retag.build_plan(files, release, body.policy, single=mode == "single",
                                selected=mode == "selected", track_mbid=body.track_mbid, disc=body.disc,
                                position=body.position, cover=cover, art=art,
                                names=body.names or defaults["names"], base_policy=defaults["policy"],
                                recording_mbid=body.recording_mbid if mode == "single" else None,
                                shared_folder=mode == "folder" and _in_singles_folder(folder, user_id))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if defaults_error:
        plan["warnings"].insert(0, defaults_error)
    # A whole album folder keeps cover.jpg and folder.jpg as well, which music
    # servers may prefer to the embedded picture. A shared folder's are nobody's.
    whole_album = mode == "folder" and not plan["mixed"]
    existing = [path.name for path in folder_cover_files(folder)] if whole_album else []
    plan["cover"]["folder_files"] = existing
    plan["cover"]["replaces_folder_files"] = whole_album and cover == "replace" and bool(art)
    if plan["cover"]["replaces_folder_files"]:
        ext = "png" if art[1].lower() == "image/png" else "jpg"
        plan["warnings"].append(f"The folder's cover.{ext} and folder.{ext} will be "
                                f"{'replaced' if existing else 'written'} too, so music servers that "
                                "prefer folder images show the new cover.")
    elif cover == "remove" and existing:
        plan["warnings"].append(f"{', '.join(existing)} stay in the folder, and music servers that prefer "
                                "folder images will go on showing them.")
    return plan


def _target(body: RetagRequest) -> dict:
    if body.file:
        return {"file": _clean_rel(body.file)}
    if body.files:
        return {"files": [_clean_rel(name) for name in body.files]}
    return {"folder": _clean_rel(body.folder)}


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
def retag_recordings(request: Request, file: str = "", artist: str = "", title: str = "", recording: str = ""):
    """The albums a recording is on, grouped by release group, studio albums first.

    Takes a file, whose recording ID, ISRC, or artist and title find the
    recording, or an artist and title, or a pasted MusicBrainz recording link
    (or bare ID), which wins over whatever the file carries. Picking a group
    then lists its pressings.
    """
    _forbid_peons(request, _NOT_FOR_PEONS)
    recording_mbid = isrc = ""
    if recording:
        found = _RECORDING_LINK_RE.match(recording.strip())
        if not found:
            raise HTTPException(status_code=400, detail="Paste a MusicBrainz recording link")
        recording_mbid = found.group(1).lower()
    elif file:
        info = retag.file_summary(_single_file(request.state.user_id, file))
        recording_mbid, isrc = info["recording_mbid"], info["isrc"]
        artist, title = artist or info["artist"], title or info["title"]
    artist, title = artist.strip()[:256], title.strip()[:256]
    if not (recording_mbid or isrc or (artist and title)):
        raise HTTPException(status_code=400, detail="Give a file, a recording link, or an artist and a title")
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


@router.get("/api/retag/cover")
def retag_cover(release_mbid: str, request: Request):
    """The front cover a retag would embed for this release, to show beside the
    current one. Cover Art Archive first, then Apple Music; 404 for none."""
    _forbid_peons(request, _NOT_FOR_PEONS)
    if not _UUID_RE.match(release_mbid.strip().lower()):
        raise HTTPException(status_code=400, detail="Invalid release")
    art = _cover_art(_release(release_mbid.strip().lower()))
    if not art:
        raise HTTPException(status_code=404, detail="No cover was found for this release")
    data, mime, source = art
    return Response(content=data, media_type=mime,
                    headers={"Cache-Control": "private, max-age=3600", "X-Cover-Source": source})


@router.get("/api/retag/defaults")
def retag_defaults(request: Request):
    """This account's retag defaults, every field filled in, and whether
    RETAG_DEFAULT_POLICY has locked them."""
    _forbid_peons(request, _NOT_FOR_PEONS)
    user_id = request.state.user_id
    defaults, error = _saved_defaults(user_id)
    return {**defaults, "locked": _is_env_override(_DEFAULTS_KEY, user_id),
            "saved": bool(get_setting(_DEFAULTS_KEY, "", user_id=user_id).strip()), "error": error}


def _save_defaults(request: Request, text: str) -> dict:
    user_id = request.state.user_id
    if _is_env_override(_DEFAULTS_KEY, user_id):
        raise HTTPException(status_code=409, detail="RETAG_DEFAULT_POLICY sets these; change it there")
    if user_id:
        set_user_setting(user_id, _DEFAULTS_KEY, text)
    else:
        set_setting(_DEFAULTS_KEY, text)
    return retag_defaults(request)


@router.put("/api/retag/defaults")
def save_retag_defaults(body: RetagDefaultsRequest, request: Request):
    """Save the field policies, cover choice, and name choice as this account's defaults."""
    _forbid_peons(request, _NOT_FOR_PEONS)
    try:
        text = retag.dump_defaults(body.policy, body.cover, body.names)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return _save_defaults(request, text)


@router.delete("/api/retag/defaults")
def reset_retag_defaults(request: Request):
    """Back to the built-in defaults, or to the shared ones for a signed-in account."""
    _forbid_peons(request, _NOT_FOR_PEONS)
    return _save_defaults(request, "")


@router.post("/api/retag/preview")
def retag_preview(body: RetagRequest, request: Request):
    """What applying the release would do to every track, field by field.
    Writes nothing."""
    _forbid_peons(request, _NOT_FOR_PEONS)
    user_id = request.state.user_id
    folder, files, mode = _resolve_target(user_id, body)
    plan = _plan(body, user_id, folder, files, mode, _release(body.release_mbid))
    return {**_target(body), **retag.public_plan(plan)}


@router.post("/api/retag/apply")
def retag_apply(body: RetagRequest, request: Request):
    """Apply the release. The plan is worked out again here, never taken from the
    browser, and replacing IDs the files already carry needs confirm_replace_ids."""
    _forbid_peons(request, _NOT_FOR_PEONS)
    user_id = request.state.user_id
    if not _APPLY_LOCK.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="Another retag is still being written; try again when it finishes")
    busy = []
    try:
        folder, files, mode = _resolve_target(user_id, body)
        release = _release(body.release_mbid)
        guard = retag_download_destinations(files) if mode != "folder" else nullcontext(set())
        with guard as downloading:
            if mode == "selected":
                # One file still downloading waits; the rest need not.
                busy = [path for path in files if path in downloading or _download_in_progress(path.parent, path)]
                files = [path for path in files if path not in busy]
                if not files:
                    raise HTTPException(status_code=409, detail="Every selected file has a download in progress; "
                                                                "wait for them to finish before retagging")
            elif downloading or _download_in_progress(folder, files[0] if mode == "single" else None):
                what = "file" if mode == "single" else "album"
                raise HTTPException(status_code=409, detail=f"This {what} has a download in progress; "
                                                            "wait for it to finish before retagging it")
            plan = _plan(body, user_id, folder, files, mode, release)
            choice = plan.get("track_choice")
            if choice and choice["basis"] != "chosen":
                # The preview may guess which of two same-named tracks this is;
                # writing one's IDs on a guess is how the wrong song gets them.
                # And a file the release knows by no name at all waits to be told.
                what = ("No track on that release goes by this file's name or recording"
                        if choice.get("unmatched") else
                        f"That release has this track {len(choice['options'])} times")
                raise HTTPException(status_code=400, detail=f"{what}; say which with track_mbid, "
                                                            "or disc and position")
            if plan["replaces_ids"] and not body.confirm_replace_ids:
                raise HTTPException(status_code=409, detail=f"{plan['replaces_ids']} file(s) already carry MusicBrainz IDs "
                                                            "this would replace or remove; confirm to go ahead")
            result = retag.apply_plan(plan)
            cover_files = (plan["cover"]["replaces_folder_files"]
                           and replace_folder_cover(folder, *plan["_art"]))
    finally:
        _APPLY_LOCK.release()

    # The index read these files before their tags changed; read them again.
    for path in result["written"]:
        library_index.remove_file(path)
        library_index.index_file(path)
    albuminfo = False
    if result["written"] and mode == "folder" and not plan["mixed"]:
        albuminfo = retag.update_albuminfo(folder, release)
    if result["written"] or cover_files:
        spawn_daemon_thread(trigger_navidrome_scan, user_id=user_id)
        spawn_daemon_thread(trigger_jellyfin_scan, user_id=user_id)
        spawn_daemon_thread(trigger_plex_scan, user_id=user_id)
    return {
        **_target(body),
        "success": not result["failed"],
        "written": len(result["written"]),
        "unchanged": result["unchanged"],
        "failed": result["failed"],
        "skipped": result["skipped"] + [{"name": path.name, "reason": "A download is writing this file"}
                                        for path in busy],
        "cover_files_replaced": bool(cover_files),
        "albuminfo_updated": albuminfo,
        "release": plan["release"],
    }
