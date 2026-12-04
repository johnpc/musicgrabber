"""
MusicGrabber - Statistics routes

The Stats tab, and the mismatch log of downloads whose tags disagreed with what
was asked for.
"""

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse

from core.constants import MUSIC_DIR
from core.db import db_conn, cleanup_stale_jobs
from core.paths import inside
from core.settings import get_setting, get_setting_bool, get_singles_dir, get_playlists_dir, get_trash_dir
from core.utils import (
    authoritative_audio_file, hash_track, move_to_trash, restore_from_trash, trash_restore_target,
)
from downloads.jobs import insert_job, new_job_id
from downloads.watched import _mark_watched_artist_track_downloaded, _mark_watched_track_downloaded
from library import year_review
from library.library_scans import snapshots, scan_storage
from routes.common import _AUDIO_MIME_TYPES, _forbid_peons, _require_admin
from routes.jobs import requeue_job


router = APIRouter()


@router.get("/api/stats")
def get_stats(http_request: Request):
    """Return download statistics for the dashboard.

    Admins see every account, legacy single-user rows included. A standard user
    sees only their own jobs and searches; the legacy rows are the admin's
    history, not theirs. Peons get no Stats tab, so no Stats either.
    """
    is_admin = bool(http_request.state.is_admin)
    _forbid_peons(http_request, "Stats are not available to this account")
    # "AND 1" rather than an empty string keeps every query below one shape.
    if is_admin:
        mine, mine_s, params = "1", "1", ()
    else:
        mine, mine_s, params = "user_id = ?", "s.user_id = ?", (http_request.state.user_id,)
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row

        # Overall counts by status
        rows = conn.execute(
            f"SELECT status, COUNT(*) as count FROM jobs WHERE {mine} GROUP BY status", params
        ).fetchall()
        status_counts = {r["status"]: r["count"] for r in rows}

        # Total completed tracks
        total = sum(status_counts.values())
        completed = status_counts.get("completed", 0) + status_counts.get("completed_with_errors", 0)
        failed = status_counts.get("failed", 0)

        # Source breakdown (youtube vs soulseek)
        source_rows = conn.execute(
            "SELECT COALESCE(source, 'youtube') as source, COUNT(*) as count "
            f"FROM jobs WHERE status IN ('completed', 'completed_with_errors') AND {mine} "
            "GROUP BY source", params
        ).fetchall()
        sources = {r["source"]: r["count"] for r in source_rows}

        # Downloads completed per day (last 30 days)
        daily_rows = conn.execute(
            "SELECT DATE(completed_at) as day, COUNT(*) as count "
            "FROM jobs WHERE status IN ('completed', 'completed_with_errors') "
            "AND completed_at IS NOT NULL "
            "AND completed_at >= DATE('now', '-30 days') "
            f"AND {mine} "
            "GROUP BY day ORDER BY day", params
        ).fetchall()
        daily = [{"day": r["day"], "count": r["count"]} for r in daily_rows]

        # Top artists (by completed downloads)  -  case-insensitive grouping,
        # display the most popular casing variant for each artist
        artist_rows = conn.execute(
            "SELECT artist, total_count as count FROM ("
            "  SELECT artist, "
            "    SUM(COUNT(*)) OVER (PARTITION BY LOWER(artist)) as total_count, "
            "    ROW_NUMBER() OVER (PARTITION BY LOWER(artist) ORDER BY COUNT(*) DESC) as rn "
            "  FROM jobs "
            "  WHERE status IN ('completed', 'completed_with_errors') "
            "  AND artist IS NOT NULL AND artist != '' "
            f"  AND {mine} "
            "  GROUP BY artist"
            ") WHERE rn = 1 "
            "ORDER BY count DESC LIMIT 10", params
        ).fetchall()
        top_artists = [{"artist": r["artist"], "count": r["count"]} for r in artist_rows]

        # Recent downloads (last 10 completed)
        recent_rows = conn.execute(
            "SELECT title, artist, source, completed_at "
            f"FROM jobs WHERE status IN ('completed', 'completed_with_errors') AND {mine} "
            "ORDER BY completed_at DESC LIMIT 10", params
        ).fetchall()
        recent = [
            {"title": r["title"], "artist": r["artist"], "source": r["source"], "completed_at": r["completed_at"]}
            for r in recent_rows
        ]

        # Search history stats
        search_summary = conn.execute(
            "SELECT COUNT(*) as total_searches, "
            "SUM(CASE WHEN result_count > 0 THEN 1 ELSE 0 END) as successful_searches "
            f"FROM search_logs WHERE {mine}", params
        ).fetchone()
        total_searches = int(search_summary["total_searches"] or 0)
        successful_searches = int(search_summary["successful_searches"] or 0)

        # Case-insensitive grouping  -  display the most popular casing variant
        searched_artist_rows = conn.execute(
            "SELECT artist, total_count as count, total_successful as successful_searches FROM ("
            "  SELECT artist, "
            "    SUM(COUNT(*)) OVER (PARTITION BY LOWER(artist)) as total_count, "
            "    SUM(SUM(CASE WHEN result_count > 0 THEN 1 ELSE 0 END)) OVER (PARTITION BY LOWER(artist)) as total_successful, "
            "    ROW_NUMBER() OVER (PARTITION BY LOWER(artist) ORDER BY COUNT(*) DESC) as rn "
            "  FROM search_logs "
            "  WHERE artist IS NOT NULL AND artist != '' "
            f"  AND {mine} "
            "  GROUP BY artist"
            ") WHERE rn = 1 "
            "ORDER BY count DESC, artist ASC "
            "LIMIT 10", params
        ).fetchall()
        top_searched_artists = [
            {
                "artist": r["artist"],
                "count": int(r["count"]),
                "successful_searches": int(r["successful_searches"] or 0),
            }
            for r in searched_artist_rows
        ]

        search_to_download = conn.execute(
            "SELECT COUNT(*) as converted_searches "
            "FROM search_logs s "
            f"WHERE {mine_s} AND EXISTS ("
            "  SELECT 1 FROM jobs j "
            "  WHERE j.search_token = s.search_token "
            "  AND j.status IN ('completed', 'completed_with_errors')"
            ")", params
        ).fetchone()
        converted_searches = int(search_to_download["converted_searches"] or 0)

    # Release the DB connection before any filesystem work is scheduled. The
    # library on disk is everybody's, so only an admin gets its size; a user's
    # "own" share of a folder nobody owns is not a number anyone could act on.
    storage, scan_state = None, None
    if is_admin:
        directories = tuple(d for d in (get_singles_dir(), get_playlists_dir()) if d is not None)
        storage, scan_state = snapshots.get(
            ("storage", tuple(map(str, directories))), lambda: scan_storage(directories),
        )

    return {
        "scope": "all" if is_admin else "own",
        "total_jobs": total,
        "completed": completed,
        "failed": failed,
        "sources": sources,
        "daily": daily,
        "top_artists": top_artists,
        "total_searches": total_searches,
        "successful_searches": successful_searches,
        "converted_searches": converted_searches,
        "top_searched_artists": top_searched_artists,
        "recent": recent,
        "storage_bytes": storage["storage_bytes"] if storage is not None else None,
        "file_count": storage["file_count"] if storage is not None else None,
        "storage_scan_state": scan_state,
    }


@router.get("/api/year-in-review")
def get_year_in_review(http_request: Request, year: int | None = None):
    """The signed-in account's calendar year, added up (library/year_review.py).

    Only ever the caller's own rows, admins included; an admin also gets the
    legacy rows from before accounts, which Stats already counts as theirs.
    """
    this_year = datetime.now(timezone.utc).year
    year = year_review.default_year() if year is None else year
    if not 2000 <= year <= this_year:
        raise HTTPException(status_code=400, detail="That year has not happened, or happened before MusicGrabber")
    return year_review.build(
        http_request.state.user_id, year, include_legacy=bool(http_request.state.is_admin),
    )


@router.delete("/api/stats")
def reset_stats(http_request: Request, confirm: bool = False):
    """Reset dashboard stats without touching active queue items."""
    _require_admin(http_request)
    if not confirm:
        raise HTTPException(status_code=400, detail="Confirmation required (use ?confirm=true)")

    # Keep active work intact, but clear historical job/search data used by stats
    cleanup_stale_jobs()

    with db_conn() as conn:
        deleted_jobs = conn.execute(
            "DELETE FROM jobs WHERE status IN ('completed', 'completed_with_errors', 'failed')"
        ).rowcount
        deleted_searches = conn.execute("DELETE FROM search_logs").rowcount
        conn.execute("DELETE FROM search_decisions")
        conn.commit()

    return {"deleted_jobs": deleted_jobs, "deleted_searches": deleted_searches}


# ---------------------------------------------------------------------------
# Watch Mismatches: have a listen to the copy, then Restore it or Retry
# ---------------------------------------------------------------------------

def _mismatch_and_job(mismatch_id: int) -> tuple[dict, dict | None]:
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        mismatch = conn.execute(
            "SELECT * FROM watched_match_mismatches WHERE id = ?", (mismatch_id,)
        ).fetchone()
        if not mismatch:
            raise HTTPException(status_code=404, detail="Mismatch not found")
        job = conn.execute("SELECT * FROM jobs WHERE id = ?", (mismatch["job_id"],)).fetchone()
    return dict(mismatch), dict(job) if job else None


def _mismatch_copy(job: dict | None) -> tuple[str | None, Path | None]:
    """Where the copy that failed the name check lives now.

    ('trash', path) for today's downloads, which bin it on the spot and fail the
    job. ('library', path) for older ones that kept it and called the job
    complete with errors. (None, None) once it is gone, or once the job has been
    retried or restored and its final_path means something else. Always the
    job owner's library and bin, never whoever happens to be looking.
    """
    if not job or not job.get("final_path"):
        return None, None
    owner = job.get("user_id")
    if job["status"] == "completed_with_errors":
        copy = authoritative_audio_file(job["final_path"], owner)
        return ("library", copy) if copy is not None else (None, None)
    if job["status"] != "failed":
        return None, None
    music_dir = Path(get_setting("music_dir", str(MUSIC_DIR), user_id=owner))
    trash_dir = get_trash_dir(user_id=owner)
    try:
        trashed = trash_dir / Path(job["final_path"]).relative_to(music_dir)
    except ValueError:
        return None, None
    if not inside(trashed, trash_dir):
        return None, None
    if trashed.is_file() and not trashed.is_symlink():
        return "trash", trashed
    return None, None


@router.get("/api/mismatches")
def get_mismatches(http_request: Request, limit: int = 200):
    """Return recent watched-track match mismatches, and whether each copy can still be heard."""
    _require_admin(http_request)
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """SELECT m.id, m.job_id, m.playlist_id, m.expected_artist, m.expected_title,
                      m.actual_artist, m.actual_title, m.exp_normalised, m.got_normalised,
                      m.created_at, wp.name AS playlist_name,
                      j.status AS job_status, j.final_path AS job_final_path,
                      j.user_id AS job_user_id
               FROM watched_match_mismatches m
               LEFT JOIN watched_playlists wp ON wp.id = m.playlist_id
               LEFT JOIN jobs j ON j.id = m.job_id
               ORDER BY m.created_at DESC
               LIMIT ?""",
            (min(limit, 500),),
        ).fetchall()
    mismatches = []
    for row in rows:
        item = dict(row)
        job = {
            "status": item.pop("job_status"),
            "final_path": item.pop("job_final_path"),
            "user_id": item.pop("job_user_id"),
        }
        item["copy"] = _mismatch_copy(job if job["status"] else None)[0]
        mismatches.append(item)
    return {"mismatches": mismatches}


@router.delete("/api/mismatches")
def clear_mismatches(http_request: Request):
    """Clear the mismatch log."""
    _require_admin(http_request)
    with db_conn() as conn:
        deleted = conn.execute("DELETE FROM watched_match_mismatches").rowcount
        conn.commit()
    return {"deleted": deleted}


@router.get("/api/mismatches/{mismatch_id}/stream")
def stream_mismatch_copy(mismatch_id: int, http_request: Request):
    """Play the copy that failed the name check, from the bin or the library. Ears first."""
    _require_admin(http_request)
    _mismatch, job = _mismatch_and_job(mismatch_id)
    _where, copy = _mismatch_copy(job)
    if copy is None:
        raise HTTPException(status_code=404, detail="That copy is no longer around")
    mime = _AUDIO_MIME_TYPES.get(copy.suffix.lower(), "audio/mpeg")
    return FileResponse(path=str(copy), media_type=mime)


@router.post("/api/mismatches/{mismatch_id}/restore")
def restore_mismatch(mismatch_id: int, http_request: Request):
    """Keep this copy after all.

    Back out of the bin if it was binned, the job completed, and the watched
    playlist told it has the track, M3U and all. The names still disagree;
    you listened, and you are the one who gets to overrule a string comparison.
    """
    _require_admin(http_request)
    mismatch, job = _mismatch_and_job(mismatch_id)
    where, copy = _mismatch_copy(job)
    if copy is None:
        raise HTTPException(status_code=404, detail="That copy is no longer around, so Retry is the way forward")
    if where == "trash":
        occupied = trash_restore_target(copy, user_id=job.get("user_id"))
        if occupied.exists() or occupied.is_symlink():
            raise HTTPException(
                status_code=409,
                detail=f"Not restored: {occupied.name} already exists in the library. "
                       "Delete or rename that one first if you want this copy back.",
            )
        copy = restore_from_trash(copy, user_id=job.get("user_id"))
        if copy is None:
            raise HTTPException(status_code=500, detail="Could not restore that copy from the Trash")

    job_id = job["id"]
    with db_conn() as conn:
        conn.execute(
            """UPDATE jobs
               SET status = 'completed', error = NULL, final_path = ?, file_deleted = 0,
                   progress_stage = NULL, completed_at = datetime('now')
               WHERE id = ?""",
            (str(copy), job_id),
        )
        # A playlist refresh may have pointed the track at a newer job since.
        # If that one has not delivered yet, this copy now answers for it.
        if mismatch["playlist_id"]:
            conn.execute(
                """UPDATE watched_playlist_tracks SET job_id = ?
                   WHERE playlist_id = ? AND track_hash = ? AND downloaded_at IS NULL""",
                (job_id, mismatch["playlist_id"],
                 hash_track(mismatch["expected_artist"] or "", mismatch["expected_title"] or "")),
            )
        conn.execute("DELETE FROM watched_match_mismatches WHERE job_id = ?", (job_id,))
        conn.commit()
    _mark_watched_track_downloaded(job_id, resolved_path=copy, skip_mismatch=True)
    _mark_watched_artist_track_downloaded(job_id, resolved_path=copy)
    return {"status": "restored", "job_id": job_id, "path": str(copy)}


@router.post("/api/mismatches/{mismatch_id}/retry")
def retry_mismatch(mismatch_id: int, http_request: Request):
    """Not that one. Bin the copy if it is still in the library, and find another.

    This is the ordinary Retry, name check and all, so if the next copy
    disagrees as well it turns up here again for another listen. The rejected
    copy goes to the bin first because the duplicate check would otherwise
    find it, decide the track is already here, and call the job done.
    """
    _require_admin(http_request)
    mismatch, job = _mismatch_and_job(mismatch_id)

    if job:
        if job["status"] not in ("failed", "completed", "completed_with_errors"):
            raise HTTPException(status_code=409, detail="That track is already being downloaded again")
        where, copy = _mismatch_copy(job)
        if where == "library" and move_to_trash(copy, user_id=job.get("user_id")) is None:
            raise HTTPException(status_code=500, detail="Could not move the rejected copy to the Trash")
        job_id, owner = job["id"], job.get("user_id")
    else:
        # Cleared from the Queue since, so start again from what the playlist
        # asked for, as the failed download it was, and retry that.
        artist = mismatch["expected_artist"] or ""
        title = mismatch["expected_title"] or ""
        job_id = new_job_id()
        with db_conn() as conn:
            owner_row = conn.execute(
                "SELECT user_id FROM watched_playlists WHERE id = ?", (mismatch["playlist_id"],)
            ).fetchone()
            owner = owner_row[0] if owner_row else http_request.state.user_id
            convert_audio = get_setting_bool("default_convert_audio", False, user_id=owner)
            insert_job(
                conn, job_id, user_id=owner,
                title=title, artist=artist, status="failed", download_type="single",
                source="youtube", convert_audio=int(convert_audio),
            )
            if mismatch["playlist_id"]:
                conn.execute(
                    """UPDATE watched_playlist_tracks SET job_id = ?
                       WHERE playlist_id = ? AND track_hash = ? AND downloaded_at IS NULL""",
                    (job_id, mismatch["playlist_id"], hash_track(artist, title)),
                )
            conn.commit()

    # As the owner: this list holds everyone's tracks, and an admin's Retry
    # only reaches their own Queue.
    result = requeue_job(job_id, owner or http_request.state.user_id)
    # Retry settles the job's own entries; a recreated job has a new id, so
    # this one goes by name.
    with db_conn() as conn:
        conn.execute("DELETE FROM watched_match_mismatches WHERE id = ?", (mismatch_id,))
        conn.commit()
    return result
