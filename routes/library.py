"""
MusicGrabber - Library routes

Pickers and editors over what is on disk: the subfolder picker, the playlist
list (watched and physical .m3u files), the M3U editor on the Watched tab, and
the library file search behind it.
"""

import os
import sqlite3
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request

from core.constants import MUSIC_DIR
from core.db import db_conn
from core.models import AlbumFillRequest, LibraryBinRequest, M3uSaveRequest, M3uCreateRequest
from core.paths import clean_relative, resolve_inside
from core.settings import get_setting, get_playlists_dir
from ingest import album_gaps
from library import library_bin, library_mount, playlist_files
from library.library_scans import snapshots, scan_playlists
from routes.common import _forbid_peons, _user_scope, _require_admin


router = APIRouter()


# =============================================================================
# Music directory listing (for subfolder picker)
# =============================================================================

@router.get("/api/music-dirs")
def list_music_dirs(path: str = "", recursive: bool = False, max_depth: int | None = None):
    """List subdirectories of MUSIC_DIR (or a subpath) for the subfolder picker.

    Returns directory names/paths only  -  no hidden/system dirs, sorted alphabetically.
    Filters out dotfiles and @-prefixed system dirs (Synology, etc.).
    The path parameter lets users browse deeper into the tree.
    Set recursive=true to list descendants as full paths relative to MUSIC_DIR.
    Optionally pass max_depth to cap recursive traversal depth.
    """
    # Sanitise: normalise separators, strip edges, reject traversal segments
    try:
        clean = clean_relative(path)
    except ValueError:
        raise HTTPException(status_code=400, detail="Path traversal not allowed")

    configured_music_dir = Path(get_setting("music_dir", str(MUSIC_DIR)))
    resolved = resolve_inside(configured_music_dir / clean, configured_music_dir)
    if resolved is None:
        raise HTTPException(status_code=400, detail="Path outside music directory")
    target, music_root = resolved

    if max_depth is not None and max_depth < 1:
        raise HTTPException(status_code=400, detail="max_depth must be >= 1")

    try:
        if recursive:
            dirs = []
            if target.is_dir():
                for dirpath, dirnames, _ in os.walk(target):
                    # Prune hidden/system directories at each level.
                    dirnames[:] = [
                        name for name in dirnames
                        if not name.startswith((".", "@"))
                    ]
                    directory = Path(dirpath)
                    rel_from_target = directory.relative_to(target)
                    depth = len(rel_from_target.parts)
                    if max_depth is not None and depth >= max_depth:
                        dirnames[:] = []
                    rel = directory.relative_to(music_root).as_posix()
                    if rel in {".", clean}:
                        continue
                    if max_depth is not None and depth > max_depth:
                        continue
                    dirs.append(rel)
            dirs.sort(key=str.casefold)
        else:
            dirs = sorted(
                [
                    d.name for d in target.iterdir()
                    if d.is_dir() and not d.name.startswith((".", "@"))
                ],
                key=str.casefold,
            )
    except FileNotFoundError:
        dirs = []

    return {
        "path": clean,
        "directories": dirs,
    }


# =============================================================================
# Playlist listing (watched + physical .m3u files)
# =============================================================================

@router.get("/api/playlists")
def list_playlists(http_request: Request):
    """List available playlists for the playlist routing selector.

    Returns watched playlists (from DB) and any physical .m3u files found in the
    Playlists directory. Watched playlists take priority if names collide.
    """
    user_id = getattr(http_request.state, "user_id", None)
    is_admin = getattr(http_request.state, "is_admin", False)
    results = {}

    # Physical .m3u files from Playlists dir (lowest priority)
    playlists_dir = get_playlists_dir(user_id=user_id)
    physical, scan_state = snapshots.get(
        ("playlists", user_id, str(playlists_dir)),
        lambda: scan_playlists(playlists_dir),
    )
    for name in physical or []:
        results[name] = {
            "name": name, "is_watched": False, "watched_id": None, "platform": None,
        }

    # Watched playlists from DB (higher priority  -  overwrite any same-named .m3u entry)
    _scope_frag, _scope_params = _user_scope(user_id, is_admin)
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            f"SELECT id, name, custom_name, platform, sync_mode FROM watched_playlists WHERE {_scope_frag} ORDER BY name COLLATE NOCASE",
            _scope_params
        ).fetchall()

    for row in rows:
        # A renamed playlist is still routed by its source name, which names its
        # folder, but shows the name it was given. Its M3U carries that name too,
        # so the scan above found it as a file; one entry is plenty.
        label = row["custom_name"] or row["name"]
        if label != row["name"] and not results.get(label, {}).get("is_watched"):
            results.pop(label, None)
        results[row["name"]] = {
            "name": row["name"],
            "label": label,
            "is_watched": True,
            "watched_id": row["id"],
            "platform": row["platform"],
            "sync_mode": row["sync_mode"] or "append",
        }

    return {"playlists": sorted(results.values(), key=lambda p: (p.get("label") or p["name"]).casefold()),
            "scan_state": scan_state, "scan_ready": physical is not None}


# =============================================================================
# M3U playlist files (the editor on the Watched tab's M3U Files pill)
# =============================================================================

def _m3u_call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except playlist_files.PlaylistFileError as e:
        raise HTTPException(status_code=e.status, detail=e.detail)


# The Playlists folder is often shared, and a peon is not trusted with
# anybody else's playlist, so the editor stays behind the same rope as Audit.
_NO_PLAYLISTS = "Playlist editing is not available to this account"


@router.get("/api/m3u")
def list_m3u_files(http_request: Request):
    """Every M3U in the Playlists folder (or Singles root), with entry and missing counts."""
    _forbid_peons(http_request, _NO_PLAYLISTS)
    user_id = http_request.state.user_id
    return {
        "playlists": _m3u_call(playlist_files.list_playlists, user_id),
        "default_dir": str(playlist_files.default_dir(user_id)),
    }


@router.get("/api/m3u/file")
def read_m3u_file(http_request: Request, path: str = ""):
    _forbid_peons(http_request, _NO_PLAYLISTS)
    return _m3u_call(playlist_files.read_playlist, http_request.state.user_id, path)


@router.put("/api/m3u/file")
def save_m3u_file(body: M3uSaveRequest, http_request: Request):
    _forbid_peons(http_request, _NO_PLAYLISTS)
    return _m3u_call(
        playlist_files.save_playlist, http_request.state.user_id, body.path, body.mtime_ns,
        [e.model_dump() for e in body.entries], keep_version=body.keep_version,
    )


@router.post("/api/m3u")
def create_m3u_file(body: M3uCreateRequest, http_request: Request):
    """A new empty playlist, or Save as copy when copy_from is given."""
    _forbid_peons(http_request, _NO_PLAYLISTS)
    return _m3u_call(
        playlist_files.create_playlist, http_request.state.user_id, body.name,
        copy_from=body.copy_from, mtime_ns=body.mtime_ns,
        entries=[e.model_dump() for e in body.entries] if body.entries is not None else None,
    )


@router.delete("/api/m3u/file")
def delete_m3u_file(http_request: Request, path: str = ""):
    """Bin the M3U. The tracks it lists stay exactly where they are."""
    _forbid_peons(http_request, _NO_PLAYLISTS)
    return _m3u_call(playlist_files.delete_playlist, http_request.state.user_id, path)


@router.post("/api/library/mount/accept")
def accept_library_mount(http_request: Request):
    """The library moved on purpose (new NAS, new disk): learn the new one.

    Until then, a music_dir that is not what it was holds every download and
    watched refresh (library/library_mount.py). Returns the check afterwards,
    which is null once the new library is learned."""
    _require_admin(http_request)
    library_mount.accept_current()
    return {"library": library_mount.status()}


@router.get("/api/library/search")
def search_library_files(http_request: Request, q: str = "", limit: int = 50):
    """The library-file picker: indexed files whose tags or path contain every word."""
    return playlist_files.search_library(http_request.state.user_id, q, limit=max(1, min(limit, 100)))


@router.post("/api/library/bin")
def bin_library_tracks(body: LibraryBinRequest, http_request: Request):
    """Move tracks of one album (or one artist's loose tracks) to the bin; never a delete.

    Paths are relative to the music root. 409 `mixed` when they span more than one
    album, 409 `watched` (with the owners) when a watched playlist or artist keeps
    them up and `watched` is not "ignore" or "refetch". Nothing moves unless every
    check passes; leftovers (cover art, album M3U) follow once the folder has no music left.
    """
    _forbid_peons(http_request, "Managing the library is not available to this account")
    try:
        return library_bin.bin_tracks(http_request.state.user_id, body.paths, body.watched)
    except library_bin.BinError as error:
        raise HTTPException(status_code=error.status, detail=error.detail) from error


_NO_LIBRARY = "Managing the library is not available to this account"


@router.get("/api/library/incomplete-albums")
def list_incomplete_albums(http_request: Request):
    """Albums at least half here with tracks missing, by the tracklists checked so far.

    `unchecked` albums await a check, `unidentified` have no MusicBrainz release to
    check against, and `running` with `done` of `to_do` follows a check in progress.
    """
    _forbid_peons(http_request, _NO_LIBRARY)
    return album_gaps.list_gaps(http_request.state.user_id)


@router.post("/api/library/incomplete-albums/check")
def check_incomplete_albums(http_request: Request):
    """Fetch the tracklists not seen yet, one a second, in the background. Downloads no music."""
    _forbid_peons(http_request, _NO_LIBRARY)
    return {"started": album_gaps.start_check(http_request.state.user_id)}


@router.post("/api/library/incomplete-albums/fill")
def fill_incomplete_album(body: AlbumFillRequest, http_request: Request):
    """Queue one album's missing tracks into the folder it already lives in."""
    _forbid_peons(http_request, _NO_LIBRARY)
    try:
        return album_gaps.fill_album(http_request.state.user_id, body.folder, body.album,
                                     include_extras=body.include_extras)
    except album_gaps.AlbumGapError as error:
        raise HTTPException(status_code=error.status, detail=error.detail) from error
