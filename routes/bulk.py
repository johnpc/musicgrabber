"""
MusicGrabber - Bulk import routes

Starting, following and cancelling bulk imports, and fetching a playlist's
tracks to fill one.
"""

import re
import sqlite3
import uuid

from fastapi import APIRouter, HTTPException, Request, Response

import platforms
from core.db import db_conn
from core.models import PlaylistFetchRequest, AsyncBulkImportRequest
from core.utils import sanitize_playlist_name, spawn_daemon_thread
from ingest.acquisition import ensure_acquisition_target
from ingest.bulk_import import (
    clean_bulk_import_line, process_bulk_import_worker, request_bulk_import_cancellation,
)
from ingest.watched_playlists import detect_playlist_platform, fetch_playlist_tracks
from routes.common import _enforce_peon_format, _expose_conversion_intent, _forbid_peons, _user_scope
from toolkit.scoring import positive_seconds


router = APIRouter()


@router.post("/api/bulk-import-async")
def bulk_import_async(body: AsyncBulkImportRequest, http_request: Request):
    """Start an async bulk import job"""
    _enforce_peon_format(http_request, body)
    lines = body.songs.strip().split('\n')
    import_id = str(uuid.uuid4())[:8]
    user_id = http_request.state.user_id

    # Parse and validate all lines first
    tracks_to_import = []
    durations = body.playlist_durations or {}
    ratings = body.playlist_explicit or {}
    video_ids = body.original_youtube_video_ids or {}
    albums = body.track_albums or {}
    for line_num, line in enumerate(lines, 1):
        raw_line = line.strip()
        line = clean_bulk_import_line(line)

        if not line:
            continue

        if len(line) > 200:
            continue

        # Keep hyphens inside names such as Jay-Z. Still accept compact pasted lines.
        match = re.match(r'^(.+?)\s+[-\u2013\u2014]\s+(.+)$', line)
        if not match:
            match = re.match(r'^(.+?)\s*[-\u2013\u2014]\s*(.+)$', line)
        if not match:
            continue

        artist, song = match.groups()
        artist = artist.strip()
        song = song.strip()

        if not artist or not song:
            continue

        tracks_to_import.append({
            "line_num": line_num,
            "artist": artist,
            "song": song,
            "playlist_seconds": positive_seconds(durations.get(raw_line)),
            "playlist_explicit": ratings.get(raw_line),
            "original_youtube_video_id": video_ids.get(raw_line) or None,
            "stated_album": albums[raw_line].model_dump_json(exclude_none=True) if albums.get(raw_line) else None,
        })

    if not tracks_to_import:
        raise HTTPException(status_code=400, detail="No valid tracks found in input")

    # Normalise priority_source: empty / "any" / "all" all mean "no preference".
    _priority_source = (body.priority_source or "").strip().lower() or None
    if _priority_source in ("any", "all", "none"):
        _priority_source = None
    _preferred_sources = (body.preferred_sources or "all").strip().lower() or "all"
    if _preferred_sources in ("any", "none"):
        _preferred_sources = "all"
    _playlist_name = body.playlist_name
    if body.create_playlist:
        _playlist_name = sanitize_playlist_name(body.playlist_name, body.playlist_source_url or import_id)

    # Create bulk import record
    with db_conn() as conn:
        conn.execute(
            """INSERT INTO bulk_imports
               (id, status, total_tracks, create_playlist, playlist_name, convert_audio, use_playlists_dir, user_id, preferred_sources, priority_source)
               VALUES (?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?)""",
            (import_id, len(tracks_to_import), int(body.create_playlist),
             _playlist_name, int(body.convert_audio), int(body.use_playlists_dir), user_id, _preferred_sources, _priority_source)
        )

        # Insert all tracks
        for track in tracks_to_import:
            target_id = ensure_acquisition_target(
                owner_type="bulk_import",
                owner_key=f"{import_id}:{track['line_num']}",
                mode="automatic",
                artist=track["artist"],
                title=track["song"],
                user_id=user_id,
                allowed_sources=_preferred_sources,
                priority_source=_priority_source,
                convert_audio=body.convert_audio,
                destination={
                    "create_playlist": bool(body.create_playlist),
                    "playlist_name": _playlist_name,
                    "use_playlists_dir": bool(body.use_playlists_dir),
                },
                conn=conn,
            )
            conn.execute(
                """INSERT INTO bulk_import_tracks
                   (import_id, line_num, artist, song, status,
                    original_youtube_video_id, acquisition_target_id, playlist_seconds, playlist_explicit,
                    stated_album)
                   VALUES (?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?)""",
                (
                    import_id, track["line_num"], track["artist"],
                    track["song"],
                    track["original_youtube_video_id"],
                    target_id,
                    track["playlist_seconds"],
                    track["playlist_explicit"],
                    track["stated_album"],
                )
            )

        conn.commit()

    # Start background worker for this import
    spawn_daemon_thread(process_bulk_import_worker, import_id)

    return {
        "import_id": import_id,
        "total_tracks": len(tracks_to_import),
        "status": "pending"
    }


@router.get("/api/bulk-import/{import_id}/status")
def get_bulk_import_status(import_id: str, http_request: Request):
    """Get status of a bulk import job"""
    user_id = http_request.state.user_id
    is_admin = http_request.state.is_admin
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row

        _scope_frag, _scope_params = _user_scope(user_id, is_admin)
        cursor = conn.execute(
            f"SELECT * FROM bulk_imports WHERE id = ? AND {_scope_frag}",
            (import_id, *_scope_params)
        )
        import_row = cursor.fetchone()

        if not import_row:
            raise HTTPException(status_code=404, detail="Import not found")

        import_row = _expose_conversion_intent(dict(import_row))

        # Every track in input order, job_id included. The frontend uses job_id
        # to fetch the real job cards (GET /api/jobs?import_id=...) for anything
        # already queued, and falls back to a plain "searching" row for anything
        # that hasn't reached a job yet.
        cursor = conn.execute(
            """SELECT artist, song, status, error, job_id FROM bulk_import_tracks
               WHERE import_id = ?
               ORDER BY line_num ASC""",
            (import_id,)
        )
        tracks = [dict(row) for row in cursor.fetchall()]

        # Count download statuses by joining bulk_import_tracks with jobs.
        # dupe_skipped: completed jobs whose error field starts with "Already exists"
        # (the duplicate-skip path in process_download marks the job completed and
        # stuffs a human-readable reason into error). It's the only API-visible
        # signal that the library dupe check actually short-circuited the work.
        cursor = conn.execute(
            """SELECT
                   SUM(CASE WHEN j.status IN ('completed', 'completed_with_errors') THEN 1 ELSE 0 END) as completed,
                   SUM(CASE WHEN j.status = 'failed' THEN 1 ELSE 0 END) as download_failed,
                   SUM(CASE WHEN j.status IN ('queued', 'downloading') THEN 1 ELSE 0 END) as still_queued,
                   SUM(CASE WHEN j.status IN ('completed', 'completed_with_errors')
                             AND (j.error LIKE 'Already exists%' OR j.error LIKE 'Already exists in %')
                            THEN 1 ELSE 0 END) as dupe_skipped,
                   SUM(CASE WHEN j.status = 'unsure' THEN 1 ELSE 0 END) as unsure
               FROM bulk_import_tracks t
               JOIN jobs j ON t.job_id = j.id
               WHERE t.import_id = ?""",
            (import_id,)
        )
        row = cursor.fetchone()
        completed_count = row[0] or 0
        download_failed_count = row[1] or 0
        still_queued_count = row[2] or 0
        dupe_skipped_count = row[3] or 0
        unsure_count = row[4] or 0

    total_failed = import_row["failed"] + download_failed_count
    search_done = import_row["status"] in ("completed", "cancelled", "error")
    all_done = search_done and still_queued_count == 0

    return {
        "import_id": import_id,
        "status": import_row["status"],
        "total_tracks": import_row["total_tracks"],
        "searched": import_row["searched"],
        "queued": still_queued_count,
        "completed": completed_count,
        "failed": total_failed,
        "skipped": import_row["skipped"],
        "dupe_skipped": dupe_skipped_count,
        # Waiting in the Queue for a human to say whether the library's copy is
        # the track (GitLab #109). Settled as far as the import is concerned.
        "unsure": unsure_count,
        "rate_limited": import_row["rate_limited_until"] is not None,
        "error": import_row["error"],
        # What it is busy with before any track has a job (a Usenet download of
        # the whole album, say); None the rest of the time.
        "stage": import_row["stage"],
        "tracks": tracks,
        "complete": all_done
    }


@router.post("/api/bulk-import/{import_id}/cancel")
def cancel_bulk_import(import_id: str, http_request: Request):
    """Cancel untouched import work and retain completed files/Queue rows."""
    user_id = http_request.state.user_id
    is_admin = http_request.state.is_admin
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        scope_frag, scope_params = _user_scope(user_id, is_admin)
        import_row = conn.execute(
            f"SELECT id, status FROM bulk_imports WHERE id = ? AND {scope_frag}",
            (import_id, *scope_params),
        ).fetchone()
        if not import_row:
            raise HTTPException(status_code=404, detail="Import not found")
        if import_row["status"] in ("completed", "cancelled", "error"):
            return {"import_id": import_id, "status": import_row["status"], "already_finished": True}
        result = request_bulk_import_cancellation(import_id, conn=conn)
        status = conn.execute(
            "SELECT status FROM bulk_imports WHERE id = ?", (import_id,)
        ).fetchone()[0]
        conn.commit()
    return {"import_id": import_id, "status": status, **result}


@router.get("/api/bulk-imports")
def list_bulk_imports(limit: int = 10, http_request: Request = None):
    """List recent bulk imports"""
    user_id = http_request.state.user_id if http_request else None
    is_admin = http_request.state.is_admin if http_request else True
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row

        _scope_frag, _scope_params = _user_scope(user_id, is_admin)
        cursor = conn.execute(
            f"SELECT * FROM bulk_imports WHERE {_scope_frag} ORDER BY created_at DESC LIMIT ?",
            (*_scope_params, limit)
        )
        imports = [_expose_conversion_intent(dict(row)) for row in cursor.fetchall()]

    return {"imports": imports}


# =============================================================================
# Playlist Fetch API (Spotify, Amazon Music)
# =============================================================================

@router.post("/api/fetch-playlist")
@router.post("/api/spotify-playlist")  # Backwards compat
def fetch_playlist(request: Request, body: PlaylistFetchRequest):
    """Fetch track list from a supported public playlist URL."""
    url = body.url.strip()
    platform, _ = detect_playlist_platform(url)

    # fetch_playlist_tracks returns (artist, title) tuples - reformat to the
    # "Artist - Title" strings the bulk import UI expects, plus a playlist name.
    user_id = request.state.user_id
    fetched = fetch_playlist_tracks(url, platform, user_id=user_id, quick=body.quick)
    return _playlist_preview(fetched, platform, url)


@router.get("/api/bulk-import/youtube-music-library")
def youtube_music_library(request: Request, response: Response):
    """List the current account's saved YouTube Music items without queuing anything."""
    _forbid_peons(request)
    read_library = platforms.require("youtube").read_library
    if not read_library:
        raise HTTPException(503, "YouTube Music library browsing is unavailable in this build.")
    response.headers["Cache-Control"] = "no-store"
    return read_library(request.state.user_id)


@router.get("/api/bulk-import/youtube-music-library/{playlist_id}")
def youtube_music_library_tracks(playlist_id: str, request: Request, response: Response):
    """Preview tracks for a playlist or the Saved songs shelf."""
    _forbid_peons(request)
    platform = platforms.require("youtube")
    if not platform.read_library_tracks:
        raise HTTPException(503, "YouTube Music library browsing is unavailable in this build.")
    response.headers["Cache-Control"] = "no-store"
    fetched = platform.read_library_tracks(playlist_id, request.state.user_id)
    return _playlist_preview(fetched, platform.id, playlist_id)


def _playlist_preview(fetched, platform: str, source: str) -> dict:
    tracks_tuples, playlist_name, warning = fetched[:3]
    original_video_ids = fetched[3] if len(fetched) > 3 else [None] * len(tracks_tuples)
    playlist_name = sanitize_playlist_name(playlist_name, source)
    tracks = [f"{artist} - {title}" for artist, title in tracks_tuples]
    resp = {"tracks": tracks, "playlist_name": playlist_name, "count": len(tracks), "platform": platform}
    # What the source also knew about each track (length, Spotify id), where it
    # said; aligned with `tracks`. Clients that only want names ignore it.
    details = getattr(fetched, "details", None)
    if details and len(details) == len(tracks):
        resp["items"] = details
    if any(original_video_ids):
        resp["original_youtube_video_ids"] = original_video_ids
    if warning:
        resp["warning"] = warning
    if fetched[4] if len(fetched) > 4 else False:
        resp["partial"] = True  # the list is short of the playlist (a quick read, or a scroll that ran out of time)
    return resp
