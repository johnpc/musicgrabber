"""
MusicGrabber - Statistics routes

The Stats tab, and the mismatch log of downloads whose tags disagreed with what
was asked for.
"""

import sqlite3
import uuid

from fastapi import APIRouter, HTTPException, Request

from core.constants import SEARCH_SLOT_WAIT_AUTOMATED
from core.db import db_conn, cleanup_stale_jobs
from core.settings import get_setting_bool, get_singles_dir, get_playlists_dir
from core.utils import hash_track, spawn_daemon_thread
from downloads.worker_slskd import process_slskd_download
from downloads.worker_ytdlp import process_download
from library.audio_provenance import prioritise_over_audio_audit
from library.library_scans import snapshots, scan_storage
from routes.common import _is_peon
from search.engine import search_all
import sources


router = APIRouter()


@router.get("/api/stats")
@prioritise_over_audio_audit
def get_stats(http_request: Request):
    """Return download statistics for the dashboard.

    Admins see every account, legacy single-user rows included. A standard user
    sees only their own jobs and searches; the legacy rows are the admin's
    history, not theirs. Peons get no Stats tab, so no Stats either.
    """
    is_admin = bool(http_request.state.is_admin)
    if _is_peon(http_request):
        raise HTTPException(status_code=403, detail="Stats are not available to this account")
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


@router.delete("/api/stats")
def reset_stats(http_request: Request, confirm: bool = False):
    """Reset dashboard stats without touching active queue items."""
    if not http_request.state.is_admin:
        raise HTTPException(status_code=403, detail="Admin access required")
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


@router.get("/api/mismatches")
def get_mismatches(http_request: Request, limit: int = 200):
    """Return recent watched-track match mismatches for investigation."""
    if not http_request.state.is_admin:
        raise HTTPException(status_code=403, detail="Admin access required")
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """SELECT m.id, m.job_id, m.playlist_id, m.expected_artist, m.expected_title,
                      m.actual_artist, m.actual_title, m.exp_normalised, m.got_normalised,
                      m.created_at, wp.name AS playlist_name
               FROM watched_match_mismatches m
               LEFT JOIN watched_playlists wp ON wp.id = m.playlist_id
               ORDER BY m.created_at DESC
               LIMIT ?""",
            (min(limit, 500),),
        ).fetchall()
    return {"mismatches": [dict(r) for r in rows]}


@router.delete("/api/mismatches")
def clear_mismatches(http_request: Request):
    """Clear the mismatch log."""
    if not http_request.state.is_admin:
        raise HTTPException(status_code=403, detail="Admin access required")
    with db_conn() as conn:
        deleted = conn.execute("DELETE FROM watched_match_mismatches").rowcount
        conn.commit()
    return {"deleted": deleted}


@router.post("/api/mismatches/{mismatch_id}/accept")
def accept_mismatch(mismatch_id: int, http_request: Request):
    """Force-accept a mismatched track: re-download it but skip the name comparison."""
    if not http_request.state.is_admin:
        raise HTTPException(status_code=403, detail="Admin access required")

    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        mismatch = conn.execute(
            "SELECT * FROM watched_match_mismatches WHERE id = ?", (mismatch_id,)
        ).fetchone()
        if not mismatch:
            raise HTTPException(status_code=404, detail="Mismatch not found")
        # A dict, not a Row: the routing lookup below asks it .get(), which a
        # Row does not have, and every Force Download died there for months.
        mismatch = dict(mismatch)

        job_id = mismatch["job_id"]
        job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        job = dict(job) if job else None

        user_id = (job.get("user_id") if job else None) or http_request.state.user_id

        if job:
            # Original job still exists, reset it with the skip flag
            conn.execute(
                "UPDATE jobs SET status = 'queued', error = NULL, completed_at = NULL, "
                "file_deleted = 0, skip_mismatch_check = 1, progress_at = datetime('now') "
                "WHERE id = ?",
                (job_id,)
            )
        else:
            # Job was cleaned up; create a fresh one from the mismatch record
            job_id = str(uuid.uuid4())[:8]
            artist = mismatch["expected_artist"] or ""
            title = mismatch["expected_title"] or ""
            convert_audio = get_setting_bool("default_convert_audio", False, user_id=user_id)
            conn.execute(
                """INSERT INTO jobs
                   (id, title, artist, status, download_type, source, convert_audio, skip_mismatch_check, user_id)
                   VALUES (?, ?, ?, 'queued', 'single', 'youtube', ?, 1, ?)""",
                (job_id, title, artist, int(convert_audio), user_id)
            )
            # Re-link the watched playlist track to this new job so the mismatch skip works
            if mismatch["playlist_id"]:
                track_hash = hash_track(artist, title)
                conn.execute(
                    "UPDATE watched_playlist_tracks SET job_id = ?, downloaded_at = NULL "
                    "WHERE playlist_id = ? AND track_hash = ?",
                    (job_id, mismatch["playlist_id"], track_hash)
                )
            job = dict(conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone())
        conn.commit()

    # Re-queue the download
    convert_audio = bool(job.get("convert_audio", 1))

    # Restore watched-playlist routing so the file lands in the right folder, not Singles.
    _pl_name, _use_pl_dir = None, False
    if mismatch.get("playlist_id"):
        with db_conn() as conn:
            conn.row_factory = sqlite3.Row
            pl_row = conn.execute(
                "SELECT name, use_playlists_dir FROM watched_playlists WHERE id = ?",
                (mismatch["playlist_id"],)
            ).fetchone()
            if pl_row and pl_row["use_playlists_dir"]:
                _pl_name = pl_row["name"]
                _use_pl_dir = True

    if sources.pipeline_of(job.get("source")) == "slskd" and job.get("slskd_username") and job.get("slskd_filename"):
        spawn_daemon_thread(
            process_slskd_download,
            job_id,
            job["slskd_username"],
            job["slskd_filename"],
            job.get("artist", ""),
            job.get("title", ""),
            convert_audio,
            user_id=user_id,
            override_dir=job.get("override_dir"),
            playlist_name=_pl_name,
            use_playlists_dir=_use_pl_dir,
            slskd_size=job.get("slskd_size"),
        )
    else:
        prior_id = job.get("video_id") or ""
        attempted = {prior_id} if prior_id else set()
        new_id = prior_id
        new_source_url = job.get("source_url")
        artist_hint = job.get("artist") or ""
        title_hint = job.get("title") or ""
        if artist_hint or title_hint:
            query = f"{artist_hint} - {title_hint}".strip(" -")
            try:
                for cand in search_all(query, limit=12,
                                       slot_wait=SEARCH_SLOT_WAIT_AUTOMATED)[0]:
                    cand_id = (cand.get("video_id") or "").strip()
                    if cand_id and cand_id not in attempted:
                        new_id = cand_id
                        new_source_url = cand.get("source_url")
                        break
            except Exception as e:
                print(f"Force-accept alternate search failed for job {job_id}: {e}")
        spawn_daemon_thread(
            process_download,
            job_id,
            new_id,
            convert_audio,
            source_url=new_source_url,
            playlist_name=_pl_name,
            use_playlists_dir=_use_pl_dir,
            user_id=user_id,
            override_dir=job.get("override_dir"),
            skip_dupe_check=bool(job.get("override_dir")),
            attempted_ids=attempted,
        )

    # Only now is it dealt with. Should anything above fall over, the entry
    # stays in the log to try again, rather than vanishing along with any
    # sign that the job was ever re-queued.
    with db_conn() as conn:
        conn.execute("DELETE FROM watched_match_mismatches WHERE id = ?", (mismatch_id,))
        conn.commit()

    return {"status": "queued", "job_id": job_id}
