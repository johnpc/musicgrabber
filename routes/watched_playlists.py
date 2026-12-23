"""
MusicGrabber - Watched playlist routes

Adding, editing and refreshing watched playlists, their tracks and missing
tracks, orphaned files, and the playlist comment tag.
"""

import os
import sqlite3
import uuid
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request

from core.constants import (
    MAX_AUTO_ACQUISITION_CYCLES, MUSIC_DIR, WATCHED_PLAYLIST_CHECK_HOURS, SEARCH_SLOT_WAIT_INTERACTIVE,
)
from core.db import db_conn
from core.models import (
    WatchedPlaylistRequest, WatchedPlaylistUpdate, RetryMissingTrackRequest,
    QueueMissingTrackCandidateRequest, OrphanMoveRequest, LibraryMatchRequest,
)
from core.settings import get_setting, get_setting_bool
from core.utils import (
    authoritative_audio_file, hash_track, sanitize_filename, sanitize_playlist_name, spawn_daemon_thread,
)
from downloads.acquisition_cycle import process_acquisition_cycle
from downloads.jobs import insert_job, new_job_id
from downloads.m3u import (
    rebuild_watched_playlist_m3u, rebuild_watched_playlist_m3u_soon, watched_playlist_m3u_path,
)
from ingest.acquisition import (
    attach_job_to_acquisition, begin_acquisition_cycle, ensure_acquisition_target,
)
from ingest.bulk_import import start_bulk_import_for_tracks, request_bulk_import_cancellation
from ingest.job_control import set_watched_track_ignored
from ingest.watch_scheduler import refresh_all_due
from library import playlist_files
from ingest.watched_playlists import (
    detect_playlist_platform, fetch_playlist_tracks, refresh_watched_playlist,
    lb_name_parts, fetch_listenbrainz_createdfor, wake_scheduler,
)
import platforms
from platforms.base import read_lengths
from routes.common import (
    bin_library_file, _enforce_peon_format, _expose_conversion_intent, _is_peon, _job_source_url, _user_scope,
    _may_read_playlist, _require_admin,
)
from search.engine import search_all


router = APIRouter()

# Downloaded once, but the last refresh could not find the file anywhere and the
# missing-file policy is leaving it alone (migration v30). The card counts these
# and the Missing panel lists them; both must use this, or they argue again.
_FILE_GONE_SQL = "wpt.downloaded_at IS NOT NULL AND wpt.file_missing_at IS NOT NULL"


def _insert_watched_tracks(
    conn: sqlite3.Connection,
    playlist_id: str,
    tracks: list[tuple[str, str]],
    video_ids: list[str | None],
    lengths: list[float | None],
) -> list[int]:
    """Store the first occurrence of each track and return its index for queuing."""
    added_indices = []
    for index, (artist, title) in enumerate(tracks):
        inserted = conn.execute("""
            INSERT OR IGNORE INTO watched_playlist_tracks
            (playlist_id, track_hash, artist, title, original_youtube_video_id, playlist_seconds)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (playlist_id, hash_track(artist, title), artist, title, video_ids[index], lengths[index]))
        if inserted.rowcount:
            added_indices.append(index)
    return added_indices


@router.post("/api/watched-playlists")
def add_watched_playlist(body: WatchedPlaylistRequest, http_request: Request):
    """Add a new playlist to watch for new tracks"""
    _enforce_peon_format(http_request, body)
    platform, platform_id = detect_playlist_platform(body.url)
    _may_read_playlist(http_request, platforms.get(platform))
    if not getattr(platforms.get(platform), "watchable", True):
        raise HTTPException(
            status_code=400,
            detail=f"{platform.title()} playlists can be imported once in Bulk Import, but not watched yet.",
        )
    user_id = http_request.state.user_id

    # ListenBrainz username: fan out into one watched playlist per "Created for You" playlist
    if platform == "listenbrainz_user":
        lb_playlists = fetch_listenbrainz_createdfor(platform_id)

        # LB reissues these playlists, so mirror mode is the sensible default
        sync_mode = "mirror"

        created = []
        imports = []
        skipped = 0

        with db_conn() as conn:
            conn.row_factory = sqlite3.Row
            for lb in lb_playlists:
                existing = conn.execute(
                    "SELECT id FROM watched_playlists WHERE url = ? AND (user_id = ? OR (user_id IS NULL AND ? IS NULL))",
                    (lb["playlist_url"], user_id, user_id)
                ).fetchone()
                parts = lb_name_parts(lb["name"])
                if not existing and parts:
                    # LB reissues each playlist under a new UUID (weekly, or daily for Daily
                    # Jams), so an existing watch of the same family counts as this one.
                    # Compared in Python: usernames often hold "_", which LIKE treats as a wildcard.
                    rows = conn.execute(
                        """SELECT id, name FROM watched_playlists
                           WHERE lb_username = ? AND (user_id = ? OR (user_id IS NULL AND ? IS NULL))""",
                        (platform_id, user_id, user_id)
                    ).fetchall()
                    existing = next(
                        (row for row in rows if (theirs := lb_name_parts(row["name"])) and theirs[0] == parts[0]),
                        None,
                    )
                if existing:
                    skipped += 1
                    continue
                # Refresh no more often than LB reissues it: daily for Daily Jams, else weekly.
                daily = bool(parts) and not parts[3]
                refresh_hours = max(body.refresh_interval_hours, 24 if daily else 168)

                playlist_id = str(uuid.uuid4())[:8]
                _lb_priority = (body.priority_source or "").strip().lower() or None
                if _lb_priority in ("any", "all", "none"):
                    _lb_priority = None
                conn.execute("""
                    INSERT INTO watched_playlists
                    (id, url, name, platform, refresh_interval_hours, last_checked, convert_audio, make_m3u, use_playlists_dir, sync_mode, last_track_count, user_id, preferred_sources, priority_source, lb_username, custom_subdir, redownload_missing_files)
                    VALUES (?, ?, ?, ?, ?, datetime('now'), ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (playlist_id, lb["playlist_url"], lb["name"], "listenbrainz",
                      refresh_hours, int(body.convert_audio),
                      int(body.make_m3u), int(body.use_playlists_dir), sync_mode, len(lb["tracks"]), user_id,
                      body.preferred_sources or "all", _lb_priority, platform_id,
                      (body.custom_subdir or "").strip() or None,
                      None if body.redownload_missing_files is None else int(body.redownload_missing_files)))

                tracks, lengths = lb["tracks"], lb["track_seconds"]
                added_indices = _insert_watched_tracks(conn, playlist_id, tracks, [None] * len(tracks), lengths)
                if added_indices:
                    imports.append((playlist_id, [tracks[i] for i in added_indices], [lengths[i] for i in added_indices]))
                created.append({"id": playlist_id, "name": lb["name"], "track_count": len(lb["tracks"])})

            conn.commit()

        if not created:
            raise HTTPException(status_code=409, detail="All ListenBrainz 'Created for You' playlists are already being watched")

        # Kick off bulk imports in background for each new playlist
        for playlist_id, tracks, lengths in imports:
            start_bulk_import_for_tracks(
                tracks,
                body.convert_audio,
                watch_playlist_id=playlist_id,
                use_playlists_dir=body.use_playlists_dir,
                user_id=user_id,
                preferred_sources=body.preferred_sources or "all",
                priority_source=body.priority_source,
                custom_subdir=(body.custom_subdir or "").strip() or None,
                track_seconds=lengths,
            )

        wake_scheduler()

        return {
            "created": len(created),
            "skipped": skipped,
            "playlists": created,
            "message": f"Added {len(created)} ListenBrainz playlist(s)"
            + (f" ({skipped} already watched)" if skipped else ""),
        }

    with db_conn() as conn:
        # Check for duplicate
        conn.row_factory = sqlite3.Row

        existing = conn.execute(
            "SELECT id FROM watched_playlists WHERE url = ? AND (user_id = ? OR (user_id IS NULL AND ? IS NULL))",
            (body.url, user_id, user_id)
        ).fetchone()

        if existing:
            raise HTTPException(status_code=409, detail="This playlist is already being watched")

        # Fetch playlist to get name and initial tracks
        try:
            fetched = fetch_playlist_tracks(body.url, platform, user_id=user_id)
            tracks, playlist_name, fetch_warning = fetched[:3]
            original_video_ids = fetched[3] if len(fetched) > 3 else [None] * len(tracks)
            lengths = read_lengths(fetched)
            playlist_name = sanitize_playlist_name(playlist_name, body.url)
        except HTTPException:
            raise

        # Create playlist record
        playlist_id = str(uuid.uuid4())[:8]

        sync_mode = body.sync_mode if body.sync_mode in ("append", "mirror") else "append"
        if getattr(platforms.get(platform), "append_only", False):
            sync_mode = "append"
        _new_priority = (body.priority_source or "").strip().lower() or None
        if _new_priority in ("any", "all", "none"):
            _new_priority = None
        _platform_source = getattr(platforms.get(platform), "preferred_source", None)
        _new_preferred_sources = (
            _platform_source
            if _platform_source
            and (not body.preferred_sources or body.preferred_sources == "all")
            else (body.preferred_sources or "all")
        )
        conn.execute("""
            INSERT INTO watched_playlists
            (id, url, name, platform, refresh_interval_hours, last_checked, convert_audio, make_m3u, use_playlists_dir, sync_mode, last_track_count, user_id, preferred_sources, priority_source, custom_subdir, redownload_missing_files)
            VALUES (?, ?, ?, ?, ?, datetime('now'), ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (playlist_id, body.url, playlist_name, platform,
              body.refresh_interval_hours, int(body.convert_audio),
              int(body.make_m3u), int(body.use_playlists_dir), sync_mode, len(tracks), user_id,
              _new_preferred_sources,
              _new_priority,
              (body.custom_subdir or "").strip() or None,
              None if body.redownload_missing_files is None else int(body.redownload_missing_files)))

        added_indices = _insert_watched_tracks(conn, playlist_id, tracks, original_video_ids, lengths)

        conn.commit()

    import_id = None
    if added_indices:
        import_id = start_bulk_import_for_tracks(
            [tracks[index] for index in added_indices],
            body.convert_audio,
            watch_playlist_id=playlist_id,
            use_playlists_dir=body.use_playlists_dir,
            user_id=user_id,
            preferred_sources=_new_preferred_sources,
            priority_source=body.priority_source,
            custom_subdir=(body.custom_subdir or "").strip() or None,
            original_youtube_video_ids=[original_video_ids[index] for index in added_indices],
            track_seconds=[lengths[index] for index in added_indices],
        )

    resp = {
        "id": playlist_id,
        "name": playlist_name,
        "platform": platform,
        "track_count": len(tracks),
        "refresh_interval_hours": body.refresh_interval_hours,
        "import_id": import_id,
        "message": f"Now watching '{playlist_name}' with {len(added_indices)} tracks queued for download"
    }
    if fetch_warning:
        resp["warning"] = fetch_warning
    wake_scheduler()
    return resp


@router.get("/api/watched-playlists")
def list_watched_playlists(http_request: Request):
    """List all watched playlists"""
    user_id = http_request.state.user_id
    is_admin = http_request.state.is_admin
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row

        _scope_frag, _scope_params = _user_scope(user_id, is_admin)
        # Counts describe what the playlist contains NOW, not everything it has
        # ever contained. A 50-track chart that churns weekly used to report
        # hundreds of "tracks", which told the user nothing useful about either
        # the playlist or their library. Departed tracks are counted separately;
        # append mode keeps them, mirror mode has merely stopped listing them.
        playlists = conn.execute(f"""
            SELECT
                wp.*,
                (SELECT COUNT(*) FROM watched_playlist_tracks wpt
                  WHERE wpt.playlist_id = wp.id AND wpt.removed_at IS NULL) as tracked_count,
                (SELECT COUNT(*) FROM watched_playlist_tracks wpt
                  WHERE wpt.playlist_id = wp.id AND wpt.removed_at IS NULL
                    AND wpt.downloaded_at IS NOT NULL) as downloaded_count,
                (SELECT COUNT(*) FROM watched_playlist_tracks wpt
                  WHERE wpt.playlist_id = wp.id AND wpt.removed_at IS NOT NULL) as departed_count,
                (SELECT COUNT(*) FROM watched_playlist_tracks wpt
                  WHERE wpt.playlist_id = wp.id AND {_FILE_GONE_SQL}
                    AND (COALESCE(wp.sync_mode, 'append') != 'mirror'
                         OR wpt.removed_at IS NULL)) as files_gone_count
            FROM watched_playlists wp
            WHERE {_scope_frag}
            ORDER BY wp.created_at DESC
        """, _scope_params).fetchall()

    result = []
    for p in playlists:
        p = dict(p)
        # The stored column is the last refresh's count; this is the live one,
        # from the same rows the Missing panel lists, so relinking the last
        # track takes the warning away without waiting for a refresh.
        p["unresolved_tracks"] = p.pop("files_gone_count")
        p["m3u_file"] = _playable_m3u(p, user_id)
        p["append_only"] = bool(getattr(platforms.get(p.get("platform")), "append_only", False))
        result.append(_expose_conversion_intent(p))
    return {"playlists": result}


def _playable_m3u(playlist: dict, viewer_id: str | None) -> str | None:
    """The playlist's M3U beneath the music folder, if there is one to play.

    The player takes the same relative path the M3U editor lists. No file yet
    (M3U off, or nothing downloaded) means no Play button, not a broken one.
    Nor does an admin looking at somebody else's playlist get one: the player
    only reaches the viewer's own library.
    """
    if not playlist.get("make_m3u") or playlist.get("user_id") not in (None, viewer_id):
        return None
    try:
        path = watched_playlist_m3u_path(
            playlist["id"], playlist["name"], playlist.get("custom_name"),
            bool(playlist.get("use_playlists_dir")), playlist.get("custom_subdir"),
            user_id=playlist.get("user_id"),
        )
        root = Path(get_setting("music_dir", str(MUSIC_DIR), user_id=viewer_id))
        rel = path.relative_to(root).as_posix()
        # The same test the player applies when asked to open it.
        playlist_files.resolve_m3u(viewer_id, rel, writable=False)
        return rel
    except (OSError, ValueError, playlist_files.PlaylistFileError):
        return None


@router.get("/api/watched-playlists/schedule")
def get_watched_schedule():
    """Get the current watched playlist check schedule"""
    return {
        "check_interval_hours": WATCHED_PLAYLIST_CHECK_HOURS,
        "enabled": WATCHED_PLAYLIST_CHECK_HOURS > 0
    }


def _scoped_playlist_dicts(http_request: Request) -> list[dict]:
    """The caller's watched playlists as plain dicts (admins get the lot)."""
    user_id = http_request.state.user_id
    is_admin = http_request.state.is_admin
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        frag, params = _user_scope(user_id, is_admin)
        rows = conn.execute(
            f"""SELECT id, name, user_id, use_playlists_dir, custom_subdir, sync_mode
                FROM watched_playlists WHERE {frag}""",
            params,
        ).fetchall()
    return [dict(r) for r in rows]


@router.get("/api/watched-playlists/orphans")
def list_playlist_orphans(http_request: Request):
    """Audio files sitting in playlist folders that no watched playlist claims.

    Mirror-mode removals leave files behind by design; this rounds them up so the
    user can decide whether to rehome them in Singles. Read-only; nothing moves.
    """
    from ingest.watched_playlists import find_orphaned_playlist_files
    return {"orphans": find_orphaned_playlist_files(_scoped_playlist_dicts(http_request))}


@router.post("/api/watched-playlists/orphans/move")
def move_playlist_orphans(request: OrphanMoveRequest, http_request: Request):
    """Move selected orphaned playlist files into the Singles layout.

    Only files directly inside the caller's watched playlist folders are eligible;
    anything else is skipped, not errored, so a stale UI list can't cause drama.
    """
    if not request.files:
        raise HTTPException(status_code=400, detail="No files given")
    from ingest.watched_playlists import move_orphans_to_singles
    return move_orphans_to_singles(request.files, _scoped_playlist_dicts(http_request))


@router.get("/api/watched-playlists/{playlist_id}")
def get_watched_playlist(playlist_id: str, http_request: Request):
    """Get details of a watched playlist including track history"""
    user_id = http_request.state.user_id
    is_admin = http_request.state.is_admin
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row

        _scope_frag, _scope_params = _user_scope(user_id, is_admin)
        playlist = conn.execute(
            f"SELECT * FROM watched_playlists WHERE id = ? AND {_scope_frag}",
            (playlist_id, *_scope_params)
        ).fetchone()

        if not playlist:
            raise HTTPException(status_code=404, detail="Watched playlist not found")

        tracks = conn.execute("""
            SELECT * FROM watched_playlist_tracks
            WHERE playlist_id = ?
            ORDER BY first_seen DESC
        """, (playlist_id,)).fetchall()

    return {
        "playlist": _expose_conversion_intent(dict(playlist)),
        "tracks": [dict(t) for t in tracks]
    }


@router.put("/api/watched-playlists/{playlist_id}")
def update_watched_playlist(playlist_id: str, request: WatchedPlaylistUpdate, http_request: Request):
    """Update watched playlist settings"""
    if _is_peon(http_request):
        request.convert_audio = None  # Peons cannot change conversion setting
    user_id = http_request.state.user_id
    is_admin = http_request.state.is_admin
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row

        _scope_frag, _scope_params = _user_scope(user_id, is_admin)
        playlist = conn.execute(
            f"SELECT * FROM watched_playlists WHERE id = ? AND {_scope_frag}",
            (playlist_id, *_scope_params)
        ).fetchone()

        if not playlist:
            raise HTTPException(status_code=404, detail="Watched playlist not found")

        # Build update query
        updates = []
        params = []

        if request.refresh_interval_hours is not None:
            updates.append("refresh_interval_hours = ?")
            params.append(request.refresh_interval_hours)

        if request.enabled is not None:
            updates.append("enabled = ?")
            params.append(int(request.enabled))
            if request.enabled:
                # Resuming gives the playlist a clean slate: drop any auto-pause
                # note and reset the gone-strike counter so it isn't re-paused on
                # the next single hiccup.
                updates.append("auto_paused = 0")
                updates.append("pause_reason = NULL")
                updates.append("gone_strikes = 0")

        if request.convert_audio is not None:
            updates.append("convert_audio = ?")
            params.append(int(request.convert_audio))

        if request.make_m3u is not None:
            updates.append("make_m3u = ?")
            params.append(int(request.make_m3u))

        if request.use_playlists_dir is not None:
            updates.append("use_playlists_dir = ?")
            params.append(int(request.use_playlists_dir))

        if request.sync_mode is not None and request.sync_mode in ("append", "mirror"):
            if request.sync_mode == "mirror" and getattr(platforms.get(playlist["platform"]), "append_only", False):
                raise HTTPException(
                    status_code=400,
                    detail="A feed is always append: it drops old episodes, and mirror would drop their songs with them.",
                )
            updates.append("sync_mode = ?")
            params.append(request.sync_mode)

        if request.preferred_sources is not None:
            updates.append("preferred_sources = ?")
            params.append(request.preferred_sources or "all")

        if request.priority_source is not None:
            # Empty / "any" / "all" / "none" all clear the override.
            _p = (request.priority_source or "").strip().lower() or None
            if _p in ("any", "all", "none"):
                _p = None
            updates.append("priority_source = ?")
            params.append(_p)

        if request.custom_subdir is not None:
            updates.append("custom_subdir = ?")
            params.append((request.custom_subdir or "").strip() or None)

        if request.auto_move_orphans is not None:
            updates.append("auto_move_orphans = ?")
            params.append(int(request.auto_move_orphans))

        if "redownload_missing_files" in request.model_fields_set:
            updates.append("redownload_missing_files = ?")
            params.append(
                None if request.redownload_missing_files is None
                else int(request.redownload_missing_files)
            )

        moved_m3u = None
        if request.custom_name is not None:
            custom_name = request.custom_name.strip() or None
            if custom_name == playlist["name"]:
                custom_name = None  # Its own name back again is no rename at all
            if custom_name and not sanitize_filename(custom_name):
                raise HTTPException(status_code=400, detail="That name is nothing but characters a file name cannot hold")
            moved_m3u = _renamed_m3u(playlist, custom_name)
            updates.append("custom_name = ?")
            params.append(custom_name)

        if updates:
            params.append(playlist_id)
            conn.execute(
                f"UPDATE watched_playlists SET {', '.join(updates)} WHERE id = ?",
                params
            )
            conn.commit()

        # Fetch updated record
        updated = conn.execute(
            f"SELECT * FROM watched_playlists WHERE id = ? AND {_scope_frag}",
            (playlist_id, *_scope_params)
        ).fetchone()

    if moved_m3u:
        _move_renamed_m3u(playlist, *moved_m3u)
    wake_scheduler()
    return {"playlist": dict(updated)}


def _renamed_m3u(playlist, custom_name: str | None) -> tuple | None:
    """(old, new) M3U paths when a rename moves the playlist's file, else None.

    A file already at the new name is somebody else's, perhaps a playlist made
    by hand, and the next rebuild would flatten it, so the rename is refused.
    With "Create M3U" off nothing is written, so nothing needs to move.
    """
    if not playlist["make_m3u"]:
        return None
    paths = [
        watched_playlist_m3u_path(
            playlist["id"], playlist["name"], name, bool(playlist["use_playlists_dir"]),
            playlist["custom_subdir"], user_id=playlist["user_id"],
        )
        for name in (playlist["custom_name"], custom_name)
    ]
    old, new = paths
    if old == new:
        return None
    # A change of case only, on a filesystem that ignores case, is the same file.
    if new.exists() and not (old.exists() and os.path.samefile(old, new)):
        raise HTTPException(
            status_code=409,
            detail=f"There is already a playlist file called {new.name}; pick another name",
        )
    return old, new


def _move_renamed_m3u(playlist, old, new) -> None:
    """Carry a renamed playlist's M3U over to its new name.

    Its entries are relative to the folder it sits in, which does not change,
    so the file moves exactly as it is. Another watched playlist of the same
    name may share the old file (see _watched_playlist_m3u_disabled); that one
    keeps it, and ours is written afresh instead.
    """
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        others = conn.execute(
            """SELECT id, name, custom_name, use_playlists_dir, custom_subdir, user_id
               FROM watched_playlists
               WHERE id != ? AND user_id IS ? AND make_m3u = 1""",
            (playlist["id"], playlist["user_id"]),
        ).fetchall()
    shared = any(
        watched_playlist_m3u_path(
            row["id"], row["name"], row["custom_name"], bool(row["use_playlists_dir"]),
            row["custom_subdir"], user_id=row["user_id"],
        ) == old
        for row in others
    )
    try:
        if not shared and old.exists():
            os.replace(old, new)
            return
    except OSError as e:
        print(f"Watched playlist M3U rename failed ({old.name} -> {new.name}): {e}")
    rebuild_watched_playlist_m3u(
        playlist["id"], playlist["name"],
        use_playlists_dir=bool(playlist["use_playlists_dir"]),
        sync_mode=playlist["sync_mode"] or "append",
        user_id=playlist["user_id"],
        custom_subdir=playlist["custom_subdir"] or None,
    )


@router.delete("/api/watched-playlists/{playlist_id}")
def delete_watched_playlist(playlist_id: str, http_request: Request):
    """Remove a watched playlist and its track history"""
    user_id = http_request.state.user_id
    is_admin = http_request.state.is_admin
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row

        _scope_frag, _scope_params = _user_scope(user_id, is_admin)
        playlist = conn.execute(
            f"SELECT * FROM watched_playlists WHERE id = ? AND {_scope_frag}",
            (playlist_id, *_scope_params)
        ).fetchone()

        if not playlist:
            raise HTTPException(status_code=404, detail="Watched playlist not found")

        # Cancellation and deletion share this transaction. The worker can see
        # the cancellation flag before the playlist row disappears, so it may
        # finish its active files but cannot schedule the untouched tail.
        cancelled = request_bulk_import_cancellation(
            watch_playlist_id=playlist_id,
            conn=conn,
        )
        # Delete tracks first (FK constraint)
        conn.execute("DELETE FROM watched_playlist_tracks WHERE playlist_id = ?", (playlist_id,))
        conn.execute("DELETE FROM watched_playlists WHERE id = ?", (playlist_id,))
        conn.commit()

    wake_scheduler()
    return {
        "message": f"Deleted watched playlist '{playlist['name']}'",
        "cancelled_imports": cancelled["imports"],
        "cancelled_jobs": cancelled["jobs"],
    }


@router.get("/api/watched-playlists/{playlist_id}/missing")
def get_missing_watched_tracks(playlist_id: str, http_request: Request):
    """Return a watched playlist's tracks that have no file to show for themselves.

    A track is 'missing' if it has no downloaded_at timestamp and either has no job,
    or its job ended in failure or was cancelled. Tracks still actively queued or
    downloading are excluded, and so are ignored ones: nobody is missing a track they
    asked us to stop fetching. gave_up marks one the refreshes no longer retry.
    So is one downloaded once whose file the last refresh could not find (the card's
    "can no longer be found on disk" warning); those carry file_missing_at, so the
    panel can say which is which and From Library can point them at their new home.

    In mirror mode, a track that has left the upstream playlist is not missing, it
    is simply gone, so it is excluded; chasing it would be downloading something
    the playlist no longer asks for. Append mode still lists them, because there
    it is history it deliberately keeps and can still fill in.
    """
    user_id = http_request.state.user_id
    is_admin = http_request.state.is_admin
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row

        _scope_frag, _scope_params = _user_scope(user_id, is_admin)
        playlist = conn.execute(
            f"SELECT name, sync_mode FROM watched_playlists WHERE id = ? AND {_scope_frag}",
            (playlist_id, *_scope_params)
        ).fetchall()
        playlist = playlist[0] if playlist else None

        if not playlist:
            raise HTTPException(status_code=404, detail="Watched playlist not found")

        _departed_frag = (
            "AND wpt.removed_at IS NULL"
            if (playlist["sync_mode"] or "append") == "mirror" else ""
        )
        rows = conn.execute(
            f"""SELECT wpt.track_hash, wpt.artist, wpt.title, wpt.first_seen, wpt.removed_at,
                      wpt.file_missing_at, wpt.downloaded_at, j.status as job_status, at.cycle_count
               FROM watched_playlist_tracks wpt
               LEFT JOIN jobs j ON wpt.job_id = j.id
               LEFT JOIN acquisition_targets at
                 ON at.owner_type = 'watched_playlist'
                AND at.owner_key = wpt.playlist_id || ':' || wpt.track_hash
               WHERE wpt.playlist_id = ?
                 {_departed_frag}
                 AND wpt.ignored_at IS NULL
                 AND ((wpt.downloaded_at IS NULL
                       AND (j.status IS NULL OR j.status IN ('failed', 'completed_with_errors', 'cancelled')))
                      OR ({_FILE_GONE_SQL}))
               ORDER BY wpt.file_missing_at IS NOT NULL, COALESCE(wpt.position, 999999), wpt.first_seen""",
            (playlist_id,)
        ).fetchall()

    return {
        "playlist_name": playlist["name"],
        "missing": [_with_gave_up(dict(r)) for r in rows],
        "count": len(rows),
    }


def _with_gave_up(track: dict) -> dict:
    """Flag a track the refreshes have stopped retrying (MAX_AUTO_ACQUISITION_CYCLES)."""
    track["gave_up"] = (
        not track.get("downloaded_at")
        and track.get("job_status") not in ("queued", "downloading", "unsure")
        and (track.get("cycle_count") or 0) >= MAX_AUTO_ACQUISITION_CYCLES
    )
    return track


@router.get("/api/watched-playlists/{playlist_id}/tracks")
def get_watched_playlist_tracks(playlist_id: str, http_request: Request):
    """Return all tracks for a watched playlist with their download status.

    Each track includes its current job status so the UI can show downloaded,
    failed, pending, and departed tracks in one place. Every row is returned,
    but the summary counts describe current membership only, so they agree with
    the figures on the playlist card instead of quietly contradicting them.
    """
    user_id = http_request.state.user_id
    is_admin = http_request.state.is_admin
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row

        _scope_frag, _scope_params = _user_scope(user_id, is_admin)
        playlist = conn.execute(
            f"SELECT name, sync_mode FROM watched_playlists WHERE id = ? AND {_scope_frag}",
            (playlist_id, *_scope_params)
        ).fetchall()
        playlist = playlist[0] if playlist else None

        if not playlist:
            raise HTTPException(status_code=404, detail="Watched playlist not found")

        rows = conn.execute(
            """SELECT wpt.track_hash, wpt.artist, wpt.title, wpt.downloaded_at, wpt.job_id,
                      wpt.first_seen, wpt.removed_at, wpt.file_missing_at, wpt.ignored_at,
                      j.status as job_status, j.error as job_error, at.cycle_count
               FROM watched_playlist_tracks wpt
               LEFT JOIN jobs j ON wpt.job_id = j.id
               LEFT JOIN acquisition_targets at
                 ON at.owner_type = 'watched_playlist'
                AND at.owner_key = wpt.playlist_id || ':' || wpt.track_hash
               WHERE wpt.playlist_id = ?
               ORDER BY wpt.first_seen""",
            (playlist_id,)
        ).fetchall()

    tracks = [_with_gave_up(dict(r)) for r in rows]
    current = [t for t in tracks if not t["removed_at"]]
    downloaded = sum(1 for t in current if t["downloaded_at"])
    ignored = sum(1 for t in current if not t["downloaded_at"] and t["ignored_at"])
    failed = sum(
        1 for t in current
        if not t["downloaded_at"] and not t["ignored_at"]
        and t["job_status"] in ("failed", "completed_with_errors", "cancelled", None)
    )
    # Unsure counts as waiting: it is, for somebody to say same or different.
    pending = sum(1 for t in current if not t["downloaded_at"] and t["job_status"] in ("queued", "downloading", "unsure"))

    return {
        "playlist_name": playlist["name"],
        "sync_mode": playlist["sync_mode"] or "append",
        "tracks": tracks,
        "total": len(current),
        "downloaded": downloaded,
        "failed": failed,
        "pending": pending,
        "ignored": ignored,
        "departed": len(tracks) - len(current),
    }


def _set_playlist_track_ignored(playlist_id: str, track_hash: str, http_request: Request, ignored: bool) -> dict:
    with db_conn() as conn:
        _scope_frag, _scope_params = _user_scope(
            http_request.state.user_id, http_request.state.is_admin
        )
        owned = conn.execute(
            f"SELECT 1 FROM watched_playlists WHERE id = ? AND {_scope_frag}",
            (playlist_id, *_scope_params),
        ).fetchone()
        if not owned or not set_watched_track_ignored(
            conn, "watched_playlist", playlist_id, track_hash, ignored
        ):
            raise HTTPException(status_code=404, detail="Watched playlist track not found")
        conn.commit()
    return {"playlist_id": playlist_id, "track_hash": track_hash, "ignored": ignored}


@router.post("/api/watched-playlists/{playlist_id}/tracks/{track_hash}/ignore")
def ignore_watched_playlist_track(playlist_id: str, track_hash: str, http_request: Request):
    """Stop downloading this track: its active job is cancelled and refreshes skip it."""
    return _set_playlist_track_ignored(playlist_id, track_hash, http_request, True)


@router.post("/api/watched-playlists/{playlist_id}/tracks/{track_hash}/unignore")
def unignore_watched_playlist_track(playlist_id: str, track_hash: str, http_request: Request):
    """Let refreshes chase this track again."""
    return _set_playlist_track_ignored(playlist_id, track_hash, http_request, False)


@router.delete("/api/watched-playlists/{playlist_id}/tracks/{track_hash}/file")
def delete_watched_playlist_track_file(
    playlist_id: str,
    track_hash: str,
    http_request: Request,
):
    """Trash a watched track by its stable playlist identity.

    Queue rows are disposable history. A playlist track is not, so Replace must
    not depend on the job which happened to download its current file.
    """
    user_id = http_request.state.user_id
    is_admin = http_request.state.is_admin
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        _scope_frag, _scope_params = _user_scope(user_id, is_admin)
        track = conn.execute(
            f"""SELECT wpt.artist, wpt.title, wpt.resolved_path, wpt.job_id,
                       wp.id, wp.name, wp.make_m3u, wp.use_playlists_dir,
                       wp.sync_mode, wp.custom_subdir, wp.user_id
                FROM watched_playlist_tracks wpt
                JOIN watched_playlists wp ON wp.id = wpt.playlist_id
                WHERE wpt.playlist_id = ? AND wpt.track_hash = ?
                  AND {_scope_frag}""",
            (playlist_id, track_hash, *_scope_params),
        ).fetchone()

    if not track:
        raise HTTPException(status_code=404, detail="Watched playlist track not found")

    artist = track["artist"] or ""
    title = track["title"] or ""
    if not artist or not title:
        raise HTTPException(status_code=400, detail="Track has no artist/title metadata")

    # Only the path recorded for this track, and only if it still vets. Looking
    # the name up in the library instead would bin whatever now answers to it.
    recorded = track["resolved_path"]
    existing = authoritative_audio_file(recorded, user_id)
    if existing is None and recorded and os.path.lexists(recorded):
        raise HTTPException(
            status_code=409,
            detail="That file is no longer somewhere MusicGrabber can safely delete from, so it has been left alone",
        )

    # If the bin says no, so do we: the file stays and this is an error.
    trashed_files = bin_library_file(existing, user_id) if existing else []

    with db_conn() as conn:
        if track["job_id"]:
            _scope_frag, _scope_params = _user_scope(user_id, is_admin)
            conn.execute(
                f"UPDATE jobs SET file_deleted = 1 WHERE id = ? AND {_scope_frag}",
                (track["job_id"], *_scope_params),
            )
        conn.execute(
            """UPDATE watched_playlist_tracks
               SET downloaded_at = NULL, resolved_path = NULL, job_id = NULL
               WHERE playlist_id = ? AND track_hash = ?""",
            (playlist_id, track_hash),
        )
        conn.commit()

    if track["make_m3u"]:
        rebuild_watched_playlist_m3u(
            track["id"], track["name"],
            use_playlists_dir=bool(track["use_playlists_dir"]),
            sync_mode=track["sync_mode"] or "append",
            user_id=track["user_id"],
            custom_subdir=track["custom_subdir"] or None,
        )

    result = {
        "deleted": trashed_files,
        "playlist_id": playlist_id,
        "track_hash": track_hash,
        "trashed": bool(trashed_files),
    }
    if not trashed_files:
        result["message"] = "The file MusicGrabber downloaded is no longer there, so nothing was moved"
    return result


@router.post("/api/watched-playlists/{playlist_id}/tracks/{track_hash}/match")
def match_watched_track_to_library_file(
    playlist_id: str,
    track_hash: str,
    body: LibraryMatchRequest,
    http_request: Request,
):
    """Point a missing watched track at a file already in the library.

    For when the automatic match is wrong or absent and you know perfectly well
    you own the thing. The file must be a real audio file inside your music
    folder; whether it is the right song is your call, which is the point. It is
    recorded as the track's resolved path exactly as a download would be, so the
    M3U rebuild picks it up and the next refresh leaves it alone.

    Works for a track whose downloaded file has gone walkabout too: the new path
    clears its file_missing_at (migration v30's trigger), which is what takes it
    off the card's warning.

    The link is written before this returns; the M3U rebuild is not. A rebuild
    can take seconds on a large playlist (12 s measured on a 210-track one), so
    it runs in the background and several relinks in a row share one.
    """
    user_id = http_request.state.user_id
    is_admin = http_request.state.is_admin
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        _scope_frag, _scope_params = _user_scope(user_id, is_admin)
        track = conn.execute(
            f"""SELECT wp.id, wp.name, wp.make_m3u, wp.use_playlists_dir,
                       wp.sync_mode, wp.custom_subdir, wp.user_id
                FROM watched_playlist_tracks wpt
                JOIN watched_playlists wp ON wp.id = wpt.playlist_id
                WHERE wpt.playlist_id = ? AND wpt.track_hash = ?
                  AND {_scope_frag}""",
            (playlist_id, track_hash, *_scope_params),
        ).fetchone()

    if not track:
        raise HTTPException(status_code=404, detail="Watched playlist track not found")

    audio = authoritative_audio_file(body.path, track["user_id"])
    if audio is None:
        raise HTTPException(status_code=400, detail="That is not an audio file in your music library")

    with db_conn() as conn:
        conn.execute(
            """UPDATE watched_playlist_tracks
               SET downloaded_at = datetime('now'), resolved_path = ?
               WHERE playlist_id = ? AND track_hash = ?""",
            (str(audio), playlist_id, track_hash),
        )
        conn.commit()

    if track["make_m3u"]:
        rebuild_watched_playlist_m3u_soon(
            track["id"], track["name"],
            use_playlists_dir=bool(track["use_playlists_dir"]),
            sync_mode=track["sync_mode"] or "append",
            user_id=track["user_id"],
            custom_subdir=track["custom_subdir"] or None,
        )

    return {"playlist_id": playlist_id, "track_hash": track_hash, "path": str(audio)}


@router.post("/api/watched-playlists/{playlist_id}/retry-track")
def retry_missing_track(playlist_id: str, request: RetryMissingTrackRequest, http_request: Request):
    """Manually retry a single missing track for a watched playlist.

    Searches all sources for the best match and queues a download, routing the
    result back into the watched playlist's folder and M3U (if enabled).
    """
    user_id = http_request.state.user_id
    is_admin = http_request.state.is_admin
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        _scope_frag, _scope_params = _user_scope(user_id, is_admin)
        playlist = conn.execute(
            f"SELECT id, name, convert_audio, use_playlists_dir, preferred_sources, priority_source, custom_subdir FROM watched_playlists WHERE id = ? AND {_scope_frag}",
            (playlist_id, *_scope_params)
        ).fetchone()
        # The length the playlist gave when the track was last read, so a retry
        # is held to the same version as the automatic attempt was.
        stored = conn.execute(
            "SELECT playlist_seconds FROM watched_playlist_tracks WHERE playlist_id = ? AND track_hash = ?",
            (playlist_id, hash_track(request.artist, request.title)),
        ).fetchone() if playlist else None

    if not playlist:
        raise HTTPException(status_code=404, detail="Watched playlist not found")

    custom_subdir = (playlist["custom_subdir"] or "").strip() or None
    # Kick off a single-track bulk import linked to this watched playlist so the
    # M3U rebuild and watched_playlist_tracks update happen automatically on completion.
    import_id = start_bulk_import_for_tracks(
        tracks=[(request.artist, request.title)],
        convert_audio=bool(playlist["convert_audio"]),
        watch_playlist_id=playlist_id,
        use_playlists_dir=bool(playlist["use_playlists_dir"]),
        user_id=user_id,
        preferred_sources=playlist["preferred_sources"] or "all",
        priority_source=playlist["priority_source"],
        custom_subdir=custom_subdir,
        track_seconds=[stored["playlist_seconds"] if stored else None],
    )

    return {"import_id": import_id, "status": "queued", "message": f"Searching for {request.artist} - {request.title}"}


@router.get("/api/watched-playlists/{playlist_id}/track-candidates")
def get_watched_playlist_track_candidates(
    playlist_id: str,
    artist: str,
    title: str,
    http_request: Request,
    limit: int = 4,
):
    """Return top manual-pick candidates for a missing watched-playlist track."""
    user_id = http_request.state.user_id
    is_admin = http_request.state.is_admin
    artist = (artist or "").strip()
    title = (title or "").strip()
    if not artist or not title:
        raise HTTPException(status_code=400, detail="artist and title are required")

    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        _scope_frag, _scope_params = _user_scope(user_id, is_admin)
        playlist = conn.execute(
            f"""SELECT id, preferred_sources
                FROM watched_playlists
                WHERE id = ? AND {_scope_frag}""",
            (playlist_id, *_scope_params)
        ).fetchone()

    if not playlist:
        raise HTTPException(status_code=404, detail="Watched playlist not found")

    preferred_sources = playlist["preferred_sources"] or "all"
    allowed = None if preferred_sources == "all" else [s.strip() for s in preferred_sources.split(",") if s.strip()]
    query = f"{artist} - {title}".strip(" -")
    fetch_limit = max(1, min(limit, 10))
    # Someone is waiting on this list in the UI, so queue briefly rather than
    # making them stare at a spinner while a bulk import finishes its turn.
    results, _ = search_all(query, limit=fetch_limit, sources=allowed, include_slow=True,
                            slot_wait=SEARCH_SLOT_WAIT_INTERACTIVE)

    return {
        "query": query,
        "results": results[:fetch_limit],
    }


@router.post("/api/watched-playlists/{playlist_id}/queue-track-candidate")
def queue_watched_playlist_track_candidate(
    playlist_id: str,
    request: QueueMissingTrackCandidateRequest,
    http_request: Request,
):
    """Queue a specific candidate for a missing watched-playlist track."""
    user_id = http_request.state.user_id
    is_admin = http_request.state.is_admin
    source = (request.source or "youtube").strip().lower()
    artist = (request.artist or "").strip()
    title = (request.title or "").strip()
    if not artist or not title:
        raise HTTPException(status_code=400, detail="artist and title are required")

    try:
        source_url = _job_source_url(
            source, video_id=request.video_id, source_url=request.source_url,
            slskd_username=request.slskd_username, slskd_filename=request.slskd_filename,
            what="candidate",
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        _scope_frag, _scope_params = _user_scope(user_id, is_admin)
        playlist = conn.execute(
            f"""SELECT id, name, convert_audio, use_playlists_dir, custom_subdir,
                       preferred_sources, priority_source
                FROM watched_playlists
                WHERE id = ? AND {_scope_frag}""",
            (playlist_id, *_scope_params)
        ).fetchone()
        if not playlist:
            raise HTTPException(status_code=404, detail="Watched playlist not found")

        track_hash = hash_track(artist, title)
        track = conn.execute(
            "SELECT playlist_id FROM watched_playlist_tracks WHERE playlist_id = ? AND track_hash = ?",
            (playlist_id, track_hash),
        ).fetchone()
        if not track:
            raise HTTPException(status_code=404, detail="Watched playlist track not found")

        job_id = new_job_id()

        target_id = ensure_acquisition_target(
            owner_type="watched_playlist",
            owner_key=f"{playlist_id}:{track_hash}",
            mode="automatic",
            artist=artist,
            title=title,
            user_id=user_id,
            allowed_sources=playlist["preferred_sources"] or "all",
            priority_source=playlist["priority_source"],
            convert_audio=bool(playlist["convert_audio"]),
            destination={
                "watch_playlist_id": playlist_id,
                "use_playlists_dir": bool(playlist["use_playlists_dir"]),
                "custom_subdir": playlist["custom_subdir"],
            },
            conn=conn,
        )

        insert_job(
            conn, job_id, user_id=user_id,
            video_id=request.video_id, title=title, artist=artist, status="queued",
            download_type="single", source=source,
            slskd_username=request.slskd_username, slskd_filename=request.slskd_filename,
            slskd_size=request.slskd_size, convert_audio=int(bool(playlist["convert_audio"])),
            source_url=source_url, acquisition_target_id=target_id, user_chosen=1,
        )
        conn.execute(
            "UPDATE watched_playlist_tracks SET job_id = ?, downloaded_at = NULL WHERE playlist_id = ? AND track_hash = ?",
            (job_id, playlist_id, track_hash),
        )
        conn.commit()

    acquisition_cycle = begin_acquisition_cycle(target_id)
    attach_job_to_acquisition(job_id, target_id, acquisition_cycle)

    convert_audio = bool(playlist["convert_audio"])
    custom_subdir = (playlist["custom_subdir"] or "").strip() or None
    playlist_name = playlist["name"] if (playlist["use_playlists_dir"] or custom_subdir) else None
    use_playlists_dir = bool(playlist["use_playlists_dir"])

    selected_candidate = {
        "video_id": request.video_id,
        "title": title,
        "artist": artist,
        "channel": artist,
        "source": source,
        "source_url": source_url,
        "slskd_username": request.slskd_username,
        "slskd_filename": request.slskd_filename,
        "slskd_size": request.slskd_size,
    }
    spawn_daemon_thread(
        process_acquisition_cycle,
        job_id,
        selected_candidate,
        artist,
        title,
        convert_audio,
        target_id=target_id,
        cycle=acquisition_cycle,
        automatic=False,
        allowed_sources={source},
        priority_source=source,
        playlist_name=playlist_name,
        use_playlists_dir=use_playlists_dir,
        user_id=user_id,
        custom_subdir=custom_subdir,
    )

    return {"job_id": job_id, "status": "queued", "message": f"Queued {artist} - {title}"}


@router.post("/api/watched-playlists/{playlist_id}/refresh")
def refresh_single_playlist(playlist_id: str, http_request: Request):
    """Force an immediate refresh of a specific watched playlist"""
    user_id = http_request.state.user_id
    is_admin = http_request.state.is_admin
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row

        _scope_frag, _scope_params = _user_scope(user_id, is_admin)
        playlist = conn.execute(
            f"SELECT * FROM watched_playlists WHERE id = ? AND {_scope_frag}",
            (playlist_id, *_scope_params)
        ).fetchone()

        if not playlist:
            raise HTTPException(status_code=404, detail="Watched playlist not found")

    result = refresh_watched_playlist(playlist_id)
    return result


@router.post("/api/watched-playlists/check-all")
def check_all_watched_playlists(http_request: Request):
    """Check all playlists due for refresh (called by cron)"""
    _require_admin(http_request)
    results = refresh_all_due("watched_playlists", refresh_watched_playlist)
    if not results:
        return {"checked": 0, "message": "No playlists due for refresh", "results": []}

    total_new = sum(r.get("new_tracks", 0) for r in results)
    total_queued = sum(r.get("queued", 0) for r in results)

    return {
        "checked": len(results),
        "total_new_tracks": total_new,
        "total_queued": total_queued,
        "results": results
    }


@router.post("/api/watched-playlists/tag-all-playlists-comment")
def tag_all_playlists_comment(http_request: Request):
    """One-shot backfill: stamp playlist name(s) into COMMENT for every downloaded
    watched track, so an existing library catches up with the macOS Music feature.
    New downloads are tagged automatically at completion; this is for what came before.
    """
    _require_admin(http_request)
    if not get_setting_bool("playlist_comment_tagging", False):
        raise HTTPException(status_code=400, detail="Enable 'Tag playlist names in COMMENT' in Settings first")

    from metadata.tags import set_playlist_comment
    from downloads.m3u import _all_playlist_names_for_track

    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """SELECT DISTINCT wpt.artist, wpt.title, wpt.resolved_path, wp.user_id
               FROM watched_playlist_tracks wpt
               JOIN watched_playlists wp ON wp.id = wpt.playlist_id
               WHERE wpt.downloaded_at IS NOT NULL AND wpt.resolved_path IS NOT NULL"""
        ).fetchall()

    tagged = skipped = errors = 0
    for row in rows:
        # Vetted against the owner's music root; a stored path is not a licence
        # to write tags to whatever it happens to point at.
        audio_file = authoritative_audio_file(row["resolved_path"], row["user_id"])
        if audio_file is None:
            skipped += 1
            continue
        try:
            with db_conn() as conn2:
                conn2.row_factory = sqlite3.Row
                names = _all_playlist_names_for_track(conn2, row["artist"], row["title"])
            if names and set_playlist_comment(audio_file, names):
                tagged += 1
            else:
                skipped += 1
        except Exception as e:
            print(f"Tag-all COMMENT failed for {audio_file}: {e}")
            errors += 1

    return {"tagged": tagged, "skipped": skipped, "errors": errors}
