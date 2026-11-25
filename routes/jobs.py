"""
MusicGrabber - Job routes

The Queue: listing and reading jobs, fetching and streaming their files,
retrying, deleting, editing tags, the MusicBrainz tag guess, the score
rationale, and clearing history.
"""

import json
import os
import sqlite3
import time
from pathlib import Path as _Path
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse

from core.constants import STALE_JOB_TIMEOUT, SEARCH_SLOT_WAIT_AUTOMATED
from core.db import db_conn, cleanup_stale_jobs
from core.models import PatchTagsRequest
from core.utils import (
    authoritative_audio_file, sanitize_filename, set_file_permissions, spawn_daemon_thread,
)
from downloads.jobs import get_job_source_allowlist
from downloads.m3u import rebuild_watched_playlist_m3u
from downloads.media_servers import trigger_navidrome_scan, trigger_jellyfin_scan, trigger_plex_scan
from downloads.worker_playlist import process_playlist_download
from downloads.worker_slskd import process_slskd_download
from downloads.worker_ytdlp import process_download
from ingest.job_control import cancel_job, set_watched_track_ignored, watched_track_of_job
from library import library_index
from metadata.musicbrainz import guess_musicbrainz_tags
from metadata.tagfields import (
    TagFieldError, check_pairs, clean_changes, describe_tag_fields, read_field_values, write_tag_fields,
)
from metadata.tags import MB_ALL_TAGS, apply_metadata_to_file, read_editable_tags, write_musicbrainz_tags
from routes.common import _AUDIO_MIME_TYPES, _expose_conversion_intent, _user_scope, bin_library_file
from search.engine import search_all
import sources


router = APIRouter()


@router.get("/api/jobs/{job_id}/score-rationale")
def get_score_rationale(job_id: str, http_request: Request):
    """Return the scoring rationale for an automated download decision.

    Shows why the scorer picked one candidate over its rivals, so users
    can debug bad picks without becoming intimate with Docker logs.
    """
    user_id = http_request.state.user_id
    is_admin = http_request.state.is_admin

    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        scope_frag, scope_params = _user_scope(user_id, is_admin)
        job = conn.execute(
            f"SELECT 1 FROM jobs WHERE id = ? AND {scope_frag}", (job_id, *scope_params),
        ).fetchone()
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")

        row = conn.execute(
            "SELECT query, decision_json, created_at FROM search_decisions WHERE job_id = ? LIMIT 1",
            (job_id,),
        ).fetchone()

    if not row:
        raise HTTPException(status_code=404, detail="No scoring data for this job")

    try:
        decision = json.loads(row["decision_json"])
    except (ValueError, TypeError):
        raise HTTPException(status_code=500, detail="Corrupt scoring data")

    return {
        "query": row["query"],
        "decision": decision,
        "created_at": row["created_at"],
    }


def _ensure_utc_suffix(timestamp: str | None) -> str | None:
    """Ensure timestamp has UTC indicator for proper JS parsing.

    SQLite's CURRENT_TIMESTAMP and datetime('now') return UTC but without
    timezone suffix. JavaScript's Date() treats such strings as local time.
    Appending 'Z' tells JS to interpret as UTC.
    """
    if not timestamp:
        return timestamp
    # Already has timezone info
    if timestamp.endswith('Z') or '+' in timestamp[-6:]:
        return timestamp
    # SQLite format uses space, ISO uses T
    return timestamp.replace(' ', 'T') + 'Z'


def _attach_acquisition_summaries(conn, jobs: list[dict]) -> None:
    """Attach durable retry history without turning the Queue query into N+1 SQL.

    A retry never resurrects a failed Queue row, it opens a new one for the next
    cycle and leaves the failed row standing as a record of what happened (see
    `_create_rescue_job`). Left unscoped, this function used to hand every job
    sharing a target the *target's* whole saga, so an old failed card could show
    a later cycle's "completed" line under its own permanently-red status, an
    outright contradiction. Each job now only sees its own cycle and earlier;
    if a later cycle for the same target went on to succeed, it gets a pointer
    to that job instead of a share of its history.
    """
    target_ids = sorted({
        job.get("acquisition_target_id") for job in jobs
        if job.get("acquisition_target_id")
    })
    if not target_ids:
        return
    placeholders = ",".join("?" * len(target_ids))
    target_rows = conn.execute(
        f"""SELECT at.id, at.mode, at.cycle_count, at.attempt_count, at.status,
                   at.last_attempt_at, at.last_error, at.owner_type,
                   COALESCE(wpt.ignored_at, wat.ignored_at) AS ignored_at
            FROM acquisition_targets at
            LEFT JOIN watched_playlist_tracks wpt
              ON at.owner_type = 'watched_playlist'
             AND wpt.playlist_id = substr(at.owner_key, 1, instr(at.owner_key, ':') - 1)
             AND wpt.track_hash = substr(at.owner_key, instr(at.owner_key, ':') + 1)
            LEFT JOIN watched_artist_tracks wat
              ON at.owner_type = 'watched_artist'
             AND wat.artist_id = substr(at.owner_key, 1, instr(at.owner_key, ':') - 1)
             AND wat.track_hash = substr(at.owner_key, instr(at.owner_key, ':') + 1)
            WHERE at.id IN ({placeholders})""",
        target_ids,
    ).fetchall()
    targets = {row["id"]: dict(row) for row in target_rows}
    attempt_rows = conn.execute(
        f"""SELECT target_id, cycle_number, sequence, source, candidate_id,
                   candidate_title, candidate_artist, candidate_quality,
                   status, error, started_at, completed_at
            FROM (
                SELECT target_id, cycle_number, sequence, source, candidate_id,
                       candidate_title, candidate_artist, candidate_quality,
                       status, error, started_at, completed_at,
                       ROW_NUMBER() OVER (
                           PARTITION BY target_id
                           ORDER BY cycle_number DESC, sequence DESC
                       ) AS recent_rank
                FROM acquisition_attempts
                WHERE target_id IN ({placeholders})
            )
            WHERE recent_rank <= 20
            ORDER BY target_id, cycle_number, sequence""",
        target_ids,
    ).fetchall()
    histories: dict[str, list[dict]] = {}
    for row in attempt_rows:
        history = histories.setdefault(row["target_id"], [])
        history.append(dict(row))

    # Later cycle, same target, actually landed: work out which job gets to
    # claim the win, so an earlier failed job can point to it by ID.
    completed_target_ids = [tid for tid, t in targets.items() if t["status"] == "completed"]
    winning_job_of_target: dict[str, str] = {}
    if completed_target_ids:
        placeholders2 = ",".join("?" * len(completed_target_ids))
        winner_rows = conn.execute(
            f"""SELECT acquisition_target_id, id FROM jobs
                WHERE acquisition_target_id IN ({placeholders2})
                  AND status IN ('completed', 'completed_with_errors')
                ORDER BY acquisition_cycle DESC""",
            completed_target_ids,
        ).fetchall()
        for row in winner_rows:
            winning_job_of_target.setdefault(row["acquisition_target_id"], row["id"])

    for job in jobs:
        target = targets.get(job.get("acquisition_target_id"))
        if not target:
            continue
        own_cycle = job.get("acquisition_cycle")
        full_history = histories.get(target["id"], [])
        history = (
            [a for a in full_history if int(a.get("cycle_number") or 0) <= int(own_cycle)]
            if own_cycle is not None else full_history
        )
        job["acquisition_mode"] = target["mode"]
        # Lets the card offer Ignore (or Unignore) only where a refresh would
        # otherwise come back for the track.
        job["watched_track"] = target["owner_type"] in ("watched_playlist", "watched_artist")
        job["watched_track_ignored"] = bool(target["ignored_at"])
        job["acquisition_cycle_count"] = int(own_cycle) if own_cycle is not None else int(target["cycle_count"] or 0)
        job["acquisition_attempt_count"] = len(history)
        job["acquisition_status"] = target["status"]
        scoped_last_attempt = max(
            (a.get("completed_at") or a.get("started_at") or "" for a in history), default=""
        )
        job["acquisition_last_attempt_at"] = _ensure_utc_suffix(scoped_last_attempt or target["last_attempt_at"])
        job["acquisition_last_error"] = target["last_error"]
        job["acquisition_attempts"] = [
            {
                **attempt,
                "started_at": _ensure_utc_suffix(attempt.get("started_at")),
                "completed_at": _ensure_utc_suffix(attempt.get("completed_at")),
            }
            for attempt in history
        ]
        winning_job_id = winning_job_of_target.get(target["id"])
        if (
            winning_job_id and winning_job_id != job["id"]
            and job.get("status") == "failed"
            and own_cycle is not None and int(own_cycle) < int(target["cycle_count"] or 0)
        ):
            job["acquisition_superseded_by"] = winning_job_id


# The Queue polls every 1.5s and used to stat every completed row each time, which on
# a NAS is a lot of knocking on doors that were open a moment ago. A file seen
# present is trusted for a minute; one seen missing is persisted as file_deleted
# and never statted again. Only the web UI notices the minute, and only if a file
# vanishes behind MusicGrabber's back; deleting through the app flags it at once.
_FILE_EXISTS_TTL = 60.0
_FILE_EXISTS_CACHE_MAX = 4096
_file_exists_seen: dict[str, float] = {}


def _file_still_there(path: str) -> bool:
    now = time.monotonic()
    seen = _file_exists_seen.get(path)
    if seen is not None and now - seen < _FILE_EXISTS_TTL:
        return True
    if _Path(path).exists():
        if len(_file_exists_seen) >= _FILE_EXISTS_CACHE_MAX:
            _file_exists_seen.clear()
        _file_exists_seen[path] = now
        return True
    _file_exists_seen.pop(path, None)
    return False


def _describe_absence(path: str) -> str:
    """What the filesystem says about a path we expected to find, for the log.

    One missing look is permanent (file_deleted is never statted again), and a
    file flagged deleted that turns up on disk later (backlog B4) cannot be
    explained without knowing what that look saw: the errno, and whether the
    folder's own listing agreed with it.
    """
    target = _Path(path)
    try:
        os.stat(path)
        return "stat succeeds now"
    except OSError as exc:
        try:
            listed = target.name in os.listdir(target.parent)
        except OSError as listing_error:
            listed = f"folder unreadable ({listing_error.strerror})"
        return f"stat says {exc.strerror} (errno {exc.errno}); folder listing has it: {listed}"


# Columns the web UI (static/js/) never reads from a job (checked by test_queue_poll_and_panels).
# Opt-in via ?slim=1 so API clients keep the full row.
_SLIM_DROP_FIELDS = (
    "completed_tracks", "failed_tracks", "skipped_tracks", "m3u_path", "final_path",
    "override_dir", "album_context", "search_query", "user_id", "progress_at",
    "acquisition_target_id", "acquisition_cycle",
)


# The Queue tab's order: work in progress first (downloading, then queued),
# then whichever status was asked to come first, then newest first. rowid
# breaks ties, because a bulk import creates dozens of jobs in the same second
# and a page boundary must not reshuffle them between one poll and the next.
_QUEUE_ORDER = (
    "CASE j.status WHEN 'downloading' THEN 0 WHEN 'queued' THEN 1 "
    "ELSE CASE WHEN j.status = ? THEN 2 ELSE 3 END END, j.created_at DESC, j.rowid DESC"
)
QUEUE_MAX_PER_PAGE = 100


@router.get("/api/jobs")
def get_jobs(limit: int = 20, import_id: str | None = None, q: str | None = None,
             status: str | None = None, slim: bool = False,
             page: int | None = None, per_page: int = 25, sort: str = "recent",
             find: str | None = None, http_request: Request = None):
    """Get recent jobs.

    import_id scopes the result to one bulk import's tracks instead of the
    general recent list, ordered to match the original input rather than
    creation time, and without the usual limit truncating a big playlist.
    Lets the Bulk Import tab draw its progress with the exact same job cards
    (and retry buttons) as the Queue tab, rather than a second copy of them.

    q filters on artist/title/album/playlist name across the whole jobs table,
    not just the newest `limit` rows the Queue tab normally shows. Somebody who
    imported a 900-track playlist and now wants to fix the one track that came
    back as a Minecraft parody should not have to page through 89 other ones.

    status narrows to one exact job status, also across the whole table, which
    is how the Stats tab's Failed count lands on the failures themselves rather
    than on whichever few happen to be among the newest 250.

    slim=1 leaves out the columns the web UI never reads (see _SLIM_DROP_FIELDS).
    The Queue's background poll asks for it; the default response is unchanged
    for API clients.

    page switches from "the newest `limit`" to one page of the whole history,
    in the Queue tab's order (_QUEUE_ORDER, with `sort` naming the status to
    put first, or "recent"). The response then also carries total, page,
    per_page and pages; a page past the end comes back as the last one. find
    asks for whichever page holds that job instead, and says whether it found
    it, which is how a "later succeeded on retry" link reaches a job on a page
    nobody has loaded.
    """
    user_id = http_request.state.user_id if http_request else None
    is_admin = http_request.state.is_admin if http_request else True

    # LIKE has its own wildcards; a user searching for "50_cent" means an
    # underscore, not "any character". Escape them rather than surprise them.
    search_frag, search_params = "", ()
    term = (q or "").strip()
    if term:
        escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{escaped}%"
        search_frag = (
            " AND (COALESCE(j.artist, '') LIKE ? ESCAPE '\\'"
            " OR COALESCE(j.title, '') LIKE ? ESCAPE '\\'"
            " OR COALESCE(j.album_name, '') LIKE ? ESCAPE '\\'"
            " OR COALESCE(j.playlist_name, '') LIKE ? ESCAPE '\\')"
        )
        search_params = (pattern, pattern, pattern, pattern)
    if status:
        search_frag += " AND j.status = ?"
        search_params += (status,)

    paging = {}
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        _scope_frag, _scope_params = _user_scope(user_id, is_admin)
        if import_id:
            rows = conn.execute(
                f"""SELECT j.* FROM jobs j
                    JOIN bulk_import_tracks t ON t.job_id = j.id
                    WHERE t.import_id = ? AND {_scope_frag}{search_frag}
                    ORDER BY t.line_num ASC""",
                (import_id, *_scope_params, *search_params)
            ).fetchall()
        elif page is not None:
            per_page = max(1, min(per_page, QUEUE_MAX_PER_PAGE))
            where = f"{_scope_frag}{search_frag}"
            params = (*_scope_params, *search_params)
            total = conn.execute(f"SELECT COUNT(*) FROM jobs j WHERE {where}", params).fetchone()[0]
            pages = max(1, -(-total // per_page))
            found = None
            if find:
                ordered = [r[0] for r in conn.execute(
                    f"SELECT j.id FROM jobs j WHERE {where} ORDER BY {_QUEUE_ORDER}", (*params, sort)
                )]
                found = find in ordered
                if found:
                    page = ordered.index(find) // per_page + 1
            page = max(1, min(page, pages))
            rows = conn.execute(
                f"SELECT j.* FROM jobs j WHERE {where} ORDER BY {_QUEUE_ORDER} LIMIT ? OFFSET ?",
                (*params, sort, per_page, (page - 1) * per_page)
            ).fetchall()
            paging = {"total": total, "page": page, "per_page": per_page, "pages": pages}
            if find:
                paging["found"] = found
        else:
            rows = conn.execute(
                f"SELECT j.* FROM jobs j WHERE {_scope_frag}{search_frag} ORDER BY created_at DESC LIMIT ?",
                (*_scope_params, *search_params, limit)
            ).fetchall()

        # Pre-fetch resolved_paths for all jobs in one query.
        # check_duplicate only walks Singles; playlist-folder tracks would be
        # falsely marked deleted without this.
        if rows:
            job_ids = [r["id"] for r in rows]
            placeholders = ",".join("?" * len(job_ids))
            rp_rows = conn.execute(
                f"SELECT job_id, resolved_path FROM watched_playlist_tracks WHERE job_id IN ({placeholders}) AND resolved_path IS NOT NULL",
                job_ids,
            ).fetchall()
            resolved_paths: dict = {r["job_id"]: r["resolved_path"] for r in rp_rows}
        else:
            resolved_paths = {}

        jobs = []
        stale_ids = []  # Jobs that claim file exists but it doesn't
        for row in rows:
            job = _expose_conversion_intent(dict(row))
            job['created_at'] = _ensure_utc_suffix(job.get('created_at'))
            job['completed_at'] = _ensure_utc_suffix(job.get('completed_at'))
            job['progress_at'] = _ensure_utc_suffix(job.get('progress_at'))
            try:
                job['source_history'] = json.loads(job.get('source_history') or '[]')
            except (TypeError, ValueError):
                job['source_history'] = []
            if not job['source_history'] and job.get('source'):
                job['source_history'] = [job['source']]

            # Keep the queue API cheap. Full library reconciliation can walk a
            # large/remote music tree and is handled by the background monitor;
            # here we only verify exact paths already stored on watched rows.
            if (job.get('status') in ('completed', 'completed_with_errors')
                    and not job.get('file_deleted')
                    and job.get('artist') and job.get('title')):
                known_path = job.get('final_path') or resolved_paths.get(job['id'])
                if known_path and _Path(known_path).is_absolute() and not _file_still_there(known_path):
                    print(f"[jobs] Job {job['id']}: its file looks gone, so it is flagged deleted: "
                          f"{known_path} ({_describe_absence(known_path)})")
                    job['file_deleted'] = 1
                    stale_ids.append(job['id'])

            jobs.append(job)

        # Batch-update any jobs whose files have gone walkabout
        if stale_ids:
            conn.executemany(
                "UPDATE jobs SET file_deleted = 1 WHERE id = ?",
                [(jid,) for jid in stale_ids]
            )
            conn.commit()

        _attach_acquisition_summaries(conn, jobs)

        # Dropped only now: the stat check and the enrichment above need
        # final_path, acquisition_target_id and acquisition_cycle.
        # An Unsure job's final_path is the library's copy it might be, not a
        # file of its own; the card shows it under a name the slim poll keeps.
        for job in jobs:
            if job.get("status") == "unsure":
                job["library_copy"] = job.get("final_path")

        if slim:
            for job in jobs:
                for field in _SLIM_DROP_FIELDS:
                    job.pop(field, None)

        # Live counts for the whole queue, never narrowed by q, status, or the newest-N
        # window. The tab's "3 on the workbench" banner and the queue-size guard
        # both read these, so searching for one track does not convince the UI
        # that the other 800 have quietly emigrated.
        totals = None
        album_fetches = []
        if not import_id:
            totals = {
                row["status"]: row["n"] for row in conn.execute(
                    f"SELECT status, COUNT(*) AS n FROM jobs WHERE {_scope_frag} GROUP BY status",
                    _scope_params
                ).fetchall()
            }
            album_fetches = _album_fetches(conn, _scope_frag, _scope_params)

    return {"jobs": jobs, "queue_totals": totals, "album_fetches": album_fetches, **paging}


def _album_fetches(conn, scope_frag: str, scope_params: tuple) -> list[dict]:
    """Album imports busy with something before any track has a job to show.

    A Usenet download of the whole album can take minutes, and until it is
    done the album has nothing in the Queue at all. These are drawn above the
    cards so the Queue never looks idle while work is going on.
    """
    rows = conn.execute(
        f"""SELECT bi.id, bi.stage, bi.override_dir, bi.album_title,
                   (SELECT t.artist FROM bulk_import_tracks t
                    WHERE t.import_id = bi.id ORDER BY t.line_num LIMIT 1) AS artist
            FROM bulk_imports bi
            WHERE bi.status = 'processing' AND bi.stage IS NOT NULL AND {scope_frag}
            ORDER BY bi.created_at""",
        scope_params,
    ).fetchall()
    return [
        {
            "import_id": row["id"],
            "artist": row["artist"] or "",
            # Its own title; the folder name may carry "(1996)" from the year setting.
            "album": row["album_title"] or (_Path(row["override_dir"]).name if row["override_dir"] else ""),
            "stage": row["stage"],
        }
        for row in rows
    ]


@router.get("/api/jobs/downloadable")
def get_downloadable_jobs(page: int = 1, per_page: int = 50, http_request: Request = None):
    """Return completed jobs with files available to save to device, newest first."""
    offset = (page - 1) * per_page
    user_id = http_request.state.user_id if http_request else None
    is_admin = http_request.state.is_admin if http_request else True
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        _scope_frag, _scope_params = _user_scope(user_id, is_admin)
        total = conn.execute(
            f"SELECT COUNT(*) FROM jobs WHERE status = 'completed' AND (file_deleted IS NULL OR file_deleted = 0) AND {_scope_frag}",
            _scope_params
        ).fetchone()[0]
        rows = conn.execute(
            f"""SELECT id, title, artist, status, created_at, completed_at
               FROM jobs
               WHERE status = 'completed' AND (file_deleted IS NULL OR file_deleted = 0)
                 AND {_scope_frag}
               ORDER BY completed_at DESC
               LIMIT ? OFFSET ?""",
            (*_scope_params, per_page, offset)
        ).fetchall()
    return {
        "total": total,
        "page": page,
        "per_page": per_page,
        "pages": max(1, (total + per_page - 1) // per_page),
        "jobs": [dict(r) for r in rows],
    }


@router.get("/api/jobs/{job_id}")
def get_job(job_id: str, http_request: Request):
    """Get a specific job"""
    user_id = http_request.state.user_id
    is_admin = http_request.state.is_admin
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        _scope_frag, _scope_params = _user_scope(user_id, is_admin)
        cursor = conn.execute(
            f"SELECT * FROM jobs WHERE id = ? AND {_scope_frag}",
            (job_id, *_scope_params)
        )
        row = cursor.fetchone()

    if not row:
        raise HTTPException(status_code=404, detail="Job not found")

    job = _expose_conversion_intent(dict(row))
    job['created_at'] = _ensure_utc_suffix(job.get('created_at'))
    job['completed_at'] = _ensure_utc_suffix(job.get('completed_at'))
    job['progress_at'] = _ensure_utc_suffix(job.get('progress_at'))
    try:
        job['source_history'] = json.loads(job.get('source_history') or '[]')
    except (TypeError, ValueError):
        job['source_history'] = []
    if not job['source_history'] and job.get('source'):
        job['source_history'] = [job['source']]
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        _attach_acquisition_summaries(conn, [job])
    return job


@router.get("/api/jobs/{job_id}/download")
def download_job_file(job_id: str, http_request: Request):
    """Serve the downloaded audio file for a job directly to the browser."""
    user_id = http_request.state.user_id
    is_admin = http_request.state.is_admin
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        _scope_frag, _scope_params = _user_scope(user_id, is_admin)
        cursor = conn.execute(
            f"SELECT * FROM jobs WHERE id = ? AND {_scope_frag}",
            (job_id, *_scope_params)
        )
        row = cursor.fetchone()
        # Also fish out the resolved_path from watched_playlist_tracks if it exists.
        # This is more reliable than reconstructing the path, especially for playlist folders.
        rp_cursor = conn.execute(
            "SELECT resolved_path FROM watched_playlist_tracks WHERE job_id = ? AND resolved_path IS NOT NULL LIMIT 1",
            (job_id,)
        )
        rp_row = rp_cursor.fetchone()

    if not row:
        raise HTTPException(status_code=404, detail="Job not found")

    job = dict(row)

    if job.get("file_deleted"):
        raise HTTPException(status_code=404, detail="File has been deleted")

    if job.get("status") not in ("completed", "completed_with_errors"):
        raise HTTPException(status_code=404, detail="Job not yet complete")

    artist = job.get("artist", "")
    title = job.get("title", "")
    if not title:
        raise HTTPException(status_code=404, detail="Job has no title")

    from core.utils import check_duplicate, sanitize_filename

    # Prefer the job's authoritative final path, then the older watched-row path.
    file_path = authoritative_audio_file(job.get("final_path"), user_id)
    if file_path is None and rp_row:
        file_path = authoritative_audio_file(rp_row["resolved_path"], user_id)

    # Fall back to walking the Singles layout (covers non-watched single downloads).
    if file_path is None:
        file_path = check_duplicate(artist, title, user_id=user_id)

    if not file_path or not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found on disk")

    # Use "Artist - Title.ext" as the download filename regardless of where it lives.
    download_name = f"{sanitize_filename(artist)} - {sanitize_filename(title)}{file_path.suffix}" if artist else f"{sanitize_filename(title)}{file_path.suffix}"

    return FileResponse(
        path=str(file_path),
        media_type="application/octet-stream",
        filename=download_name,
    )


@router.get("/api/jobs/{job_id}/stream")
def stream_job_file(job_id: str, http_request: Request):
    """Stream the audio file for in-browser playback."""
    user_id = http_request.state.user_id
    is_admin = http_request.state.is_admin
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        _scope_frag, _scope_params = _user_scope(user_id, is_admin)
        row = conn.execute(
            f"SELECT * FROM jobs WHERE id = ? AND {_scope_frag}",
            (job_id, *_scope_params)
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Job not found")

    job = dict(row)
    artist = job.get("artist", "")
    title = job.get("title", "")
    if not title:
        raise HTTPException(status_code=404, detail="Job has no title")

    from core.utils import check_duplicate

    file_path = authoritative_audio_file(job.get("final_path"), user_id)
    if file_path is None:
        file_path = check_duplicate(artist, title, user_id=user_id)
    if not file_path or not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found on disk")

    mime = _AUDIO_MIME_TYPES.get(file_path.suffix.lower(), "audio/mpeg")
    return FileResponse(path=str(file_path), media_type=mime)


@router.post("/api/jobs/{job_id}/retry")
def retry_job(job_id: str, http_request: Request):
    """Retry a failed job"""
    user_id = http_request.state.user_id
    is_admin = http_request.state.is_admin
    with db_conn() as conn:
        _scope_frag, _scope_params = _user_scope(user_id, is_admin)
        owned = conn.execute(
            f"SELECT 1 FROM jobs WHERE id = ? AND {_scope_frag}",
            (job_id, *_scope_params)
        ).fetchone()
    if not owned:
        raise HTTPException(status_code=404, detail="Job not found")
    return requeue_job(job_id, user_id)


def _owned_job_status(conn, job_id: str, http_request: Request) -> str:
    """The job's status if this user may touch it; 404 otherwise."""
    scope_frag, scope_params = _user_scope(
        http_request.state.user_id, http_request.state.is_admin
    )
    row = conn.execute(
        f"SELECT status FROM jobs WHERE id = ? AND {scope_frag}",
        (job_id, *scope_params),
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Job not found")
    return row[0]


@router.post("/api/jobs/{job_id}/cancel")
def cancel_single_job(job_id: str, http_request: Request):
    """Cancel one queued, downloading or Unsure job.

    No further source is tried. A download already under way may still land,
    and if it does the job says completed rather than pretending otherwise.
    """
    with db_conn() as conn:
        status = _owned_job_status(conn, job_id, http_request)
        if not cancel_job(conn, job_id):
            raise HTTPException(
                status_code=409,
                detail=f"That job has already {'finished' if status != 'cancelled' else 'been cancelled'}",
            )
        conn.commit()
    return {"job_id": job_id, "status": "cancelled"}


def _set_job_track_ignored(job_id: str, http_request: Request, ignored: bool) -> dict:
    with db_conn() as conn:
        _owned_job_status(conn, job_id, http_request)
        track = watched_track_of_job(conn, job_id)
        if not track:
            raise HTTPException(
                status_code=400,
                detail="Only tracks from a watched playlist or artist can be ignored; nothing else will retry it",
            )
        owner_type, owner_id, track_hash = track
        set_watched_track_ignored(conn, owner_type, owner_id, track_hash, ignored)
        if ignored:
            # The card the button was on may be an older one than the track's
            # current job, so stop this one too if it is somehow still going.
            cancel_job(conn, job_id, "Cancelled: track ignored")
        conn.commit()
    return {
        "job_id": job_id,
        "owner_type": owner_type,
        "owner_id": owner_id,
        "track_hash": track_hash,
        "ignored": ignored,
    }


@router.post("/api/jobs/{job_id}/ignore")
def ignore_job_track(job_id: str, http_request: Request):
    """Stop the watched track behind this job being downloaded, now and on every refresh."""
    return _set_job_track_ignored(job_id, http_request, True)


@router.post("/api/jobs/{job_id}/unignore")
def unignore_job_track(job_id: str, http_request: Request):
    """Undo Ignore for the watched track behind this job."""
    return _set_job_track_ignored(job_id, http_request, False)


def requeue_job(job_id: str, user_id: str | None) -> dict:
    """Retry's working half, for callers that have already settled who may ask.

    Watch Mismatches is the other caller: it is an admin's list of everyone's
    tracks, and an admin's Queue only holds their own. The download runs as
    the job's owner; `user_id` only stands in for legacy rows that have none.
    """
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()

        if not row:
            raise HTTPException(status_code=404, detail="Job not found")

        job = dict(row)

        # Track Upgrades jobs are a swap-in-place, not a standalone acquisition: their
        # staging directory is long gone by the time this row is visible, so retrying
        # would silently download into a folder nobody will ever look in again.
        if job["download_type"] == "upgrade":
            raise HTTPException(
                status_code=400,
                detail="Track upgrade jobs can't be re-downloaded from here; search again from Watched Upgrades",
            )

        # Allow retrying failed jobs or re-downloading completed jobs
        if job["status"] not in ("failed", "completed", "completed_with_errors"):
            raise HTTPException(status_code=400, detail="Only failed or completed jobs can be retried")

        # Reset job status
        conn.execute(
            "UPDATE jobs SET status = ?, error = NULL, completed_at = NULL, file_deleted = 0, final_path = NULL, "
            "progress_at = datetime('now') WHERE id = ?",
            ("queued", job_id)
        )
        # A retry settles any name mismatch logged against this job. Should the
        # next copy disagree too, it gets logged afresh.
        conn.execute("DELETE FROM watched_match_mismatches WHERE job_id = ?", (job_id,))
        conn.commit()

    user_id = job.get("user_id") or user_id

    # Re-queue the job based on source type
    convert_audio = bool(job.get("convert_audio", 1))
    source_allowlist = get_job_source_allowlist(job_id)

    # Restore watched-playlist routing so retried jobs land in Playlists, not Singles.
    # The routing flags are not stored on the job row itself, so we look them up via
    # watched_playlist_tracks (queue-track-candidate path) or bulk_import_tracks (refresh path).
    _pl_name, _use_pl_dir = None, False
    if job["download_type"] != "playlist":
        with db_conn() as conn:
            conn.row_factory = sqlite3.Row
            pl_row = conn.execute("""
                SELECT wp.name, wp.use_playlists_dir
                FROM watched_playlist_tracks wpt
                JOIN watched_playlists wp ON wp.id = wpt.playlist_id
                WHERE wpt.job_id = ?
            """, (job_id,)).fetchone()
            if not pl_row:
                pl_row = conn.execute("""
                    SELECT wp.name, wp.use_playlists_dir
                    FROM bulk_import_tracks bit
                    JOIN bulk_imports bi ON bi.id = bit.import_id
                    JOIN watched_playlists wp ON wp.id = bi.watch_playlist_id
                    WHERE bit.job_id = ?
                """, (job_id,)).fetchone()
            if pl_row and pl_row["use_playlists_dir"]:
                _pl_name = pl_row["name"]
                _use_pl_dir = True

    if job["download_type"] == "playlist":
        spawn_daemon_thread(process_playlist_download, job_id, job["video_id"], job["playlist_name"], convert_audio, True,
                            user_id=user_id)
    elif sources.pipeline_of(job.get("source")) == "slskd" and job.get("slskd_username") and job.get("slskd_filename"):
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
        # For both YouTube and URL-based sources (SoundCloud, zvu4no, etc):
        # search the job's allowed sources and pick the best untried candidate.
        # Re-trying the same source_url or video_id that already failed is pointless.
        prior_id = job.get("video_id") or ""
        attempted = {prior_id} if prior_id else set()
        new_id = prior_id
        new_source_url = None
        artist_hint = job.get("artist") or ""
        title_hint  = job.get("title") or ""
        if artist_hint or title_hint:
            query = f"{artist_hint} - {title_hint}".strip(" -")
            try:
                retry_sources = sorted(source_allowlist) if source_allowlist is not None else None
                for cand in search_all(query, limit=12, sources=retry_sources,
                                       slot_wait=SEARCH_SLOT_WAIT_AUTOMATED)[0]:
                    cand_id = (cand.get("video_id") or "").strip()
                    if cand_id and cand_id not in attempted:
                        new_id = cand_id
                        new_source_url = cand.get("source_url")
                        break
            except Exception as e:
                print(f"Re-download alternate search failed for job {job_id}: {e}")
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
            fallback_allowed_sources=source_allowlist,
        )

    return {"job_id": job_id, "status": "queued"}


@router.delete("/api/jobs/{job_id}/file")
def delete_job_file(job_id: str, http_request: Request):
    """Delete the downloaded audio file (and lyrics) for a completed job."""
    user_id = http_request.state.user_id
    is_admin = http_request.state.is_admin
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        _scope_frag, _scope_params = _user_scope(user_id, is_admin)
        cursor = conn.execute(
            f"SELECT * FROM jobs WHERE id = ? AND {_scope_frag}",
            (job_id, *_scope_params)
        )
        row = cursor.fetchone()

    if not row:
        raise HTTPException(status_code=404, detail="Job not found")
    job = dict(row)
    if job["status"] not in ("completed", "completed_with_errors"):
        raise HTTPException(status_code=400, detail="Only completed jobs have files to delete")

    artist = job.get("artist")
    title = job.get("title")
    if not artist or not title:
        raise HTTPException(status_code=400, detail="Job has no artist/title metadata")

    # Only a path MusicGrabber recorded for this job, and only if it still vets.
    # Matching on artist and title instead would bin whatever now answers to the
    # name: Lidarr's copy, or somebody else's in a shared root.
    with db_conn() as conn:
        recorded = [job.get("final_path")]
        for table in ("watched_playlist_tracks", "watched_artist_tracks"):
            rp = conn.execute(
                f"SELECT resolved_path FROM {table} WHERE job_id = ? AND resolved_path IS NOT NULL LIMIT 1",
                (job_id,),
            ).fetchone()
            if rp:
                recorded.append(rp[0])
    existing = next(
        (found for found in (authoritative_audio_file(p, user_id) for p in recorded) if found),
        None,
    )
    if not existing:
        if any(p and os.path.lexists(p) for p in recorded):
            raise HTTPException(
                status_code=409,
                detail="That file is no longer somewhere MusicGrabber can safely delete from, so it has been left alone",
            )
        # Nothing of ours left on disk, just mark it and move on
        print(f"[jobs] Job {job_id}: nothing to bin, so it is flagged deleted: "
              f"{', '.join(f'{p} ({_describe_absence(p)})' for p in recorded if p) or 'no recorded path'}")
        with db_conn() as conn:
            conn.execute("UPDATE jobs SET file_deleted = 1 WHERE id = ?", (job_id,))
            conn.commit()
        return {
            "deleted": [], "job_id": job_id, "trashed": False,
            "message": "The file MusicGrabber downloaded is no longer there, so nothing was moved",
        }

    # Move the file to the trash bin. Covers both playlist-owned and library files;
    # the whole point of the trash is that nothing gets permanently nuked, so the
    # user can restore without re-downloading. If the bin says no, so do we.
    trashed_files = bin_library_file(existing, user_id)

    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("UPDATE jobs SET file_deleted = 1 WHERE id = ?", (job_id,))

        # Clear downloaded_at so the track reappears as missing and can be retried/replaced.
        conn.execute(
            "UPDATE watched_playlist_tracks SET downloaded_at = NULL WHERE job_id = ?",
            (job_id,)
        )

        # Fetch playlist info for M3U rebuild (if this job belongs to a watched playlist)
        playlist_row = conn.execute(
            """SELECT wp.id, wp.name, wp.make_m3u, wp.use_playlists_dir, wp.sync_mode,
                      wp.custom_subdir, wp.user_id
               FROM watched_playlists wp
               JOIN bulk_imports bi ON bi.watch_playlist_id = wp.id
               JOIN bulk_import_tracks bt ON bt.import_id = bi.id AND bt.job_id = ?
               WHERE wp.make_m3u = 1
               LIMIT 1""",
            (job_id,)
        ).fetchone()

        if not playlist_row:
            # The bulk import trail can go cold; the watched track itself never does.
            playlist_row = conn.execute(
                """SELECT wp.id, wp.name, wp.make_m3u, wp.use_playlists_dir, wp.sync_mode,
                          wp.custom_subdir, wp.user_id
                   FROM watched_playlist_tracks wpt
                   JOIN watched_playlists wp ON wp.id = wpt.playlist_id
                   WHERE wpt.job_id = ? AND wp.make_m3u = 1
                   LIMIT 1""",
                (job_id,)
            ).fetchone()

        conn.commit()

    # Rebuild M3U to remove this track from the playlist file
    if playlist_row:
        # custom_subdir and user_id matter: without them a playlist routed to its
        # own folder gets rebuilt against the default Playlists dir instead, which
        # writes the M3U somewhere nobody is looking. Every other caller passes both.
        rebuild_watched_playlist_m3u(
            playlist_row["id"], playlist_row["name"],
            use_playlists_dir=bool(playlist_row["use_playlists_dir"]),
            sync_mode=playlist_row["sync_mode"] or "append",
            user_id=playlist_row["user_id"],
            custom_subdir=playlist_row["custom_subdir"] or None,
        )

    return {"deleted": trashed_files, "job_id": job_id, "trashed": bool(trashed_files)}


@router.get("/api/jobs/{job_id}/tags")
def get_job_tags(job_id: str, http_request: Request, full: bool = False):
    """The file's own album, album artist, year and track tags, for the tag editor.

    The same file PATCH below would write: the recorded path, then where a
    watched playlist or artist last found it. With ?full=1, every tag
    MusicGrabber writes plus the ones it does not know about, for the full
    editor: {fields: [{key, label, group, value, editable, multi}], other:
    [{key, value}], cover}.
    """
    user_id = http_request.state.user_id
    is_admin = http_request.state.is_admin
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        _scope_frag, _scope_params = _user_scope(user_id, is_admin)
        row = conn.execute(
            f"SELECT final_path, file_deleted FROM jobs WHERE id = ? AND {_scope_frag}",
            (job_id, *_scope_params)
        ).fetchone()
        resolved = conn.execute(
            """SELECT resolved_path FROM watched_playlist_tracks WHERE job_id = ? AND resolved_path IS NOT NULL
               UNION ALL
               SELECT resolved_path FROM watched_artist_tracks WHERE job_id = ? AND resolved_path IS NOT NULL""",
            (job_id, job_id)
        ).fetchall()

    if not row:
        raise HTTPException(status_code=404, detail="Job not found")
    if not row["file_deleted"]:
        for recorded in (row["final_path"], *(r["resolved_path"] for r in resolved)):
            file_path = authoritative_audio_file(recorded, user_id)
            if file_path is not None and file_path.exists():
                return describe_tag_fields(file_path) if full else read_editable_tags(file_path)
    raise HTTPException(status_code=404, detail="The file MusicGrabber downloaded is no longer where it left it")


_TRACK_OWN_MB_TAGS = ("musicbrainz_trackid", "musicbrainz_releasetrackid", "musicbrainz_artistid",
                      "isrc", "artistsort")


def _stale_musicbrainz_ids(current: dict, new_album: str, new_album_artist: str,
                           identity_changed: bool) -> tuple:
    """The MusicBrainz tags a tag edit leaves describing something else.

    A changed album leaves the file's IDs describing the old one, and the music
    server would keep filing it there: they all go. A changed artist or title
    takes the track's own IDs with it. Blank fields are "leave it alone" to the
    editor, so they change nothing here either.
    """
    if (new_album and new_album != current.get("album")) or (
            new_album_artist and new_album_artist != current.get("album_artist")):
        return MB_ALL_TAGS
    return _TRACK_OWN_MB_TAGS if identity_changed else ()


@router.patch("/api/jobs/{job_id}/tags")
def patch_job_tags(job_id: str, body: PatchTagsRequest, http_request: Request):
    """Correct the artist, title, and/or album tags on a completed download."""
    user_id = http_request.state.user_id
    is_admin = http_request.state.is_admin

    new_artist = body.artist.strip()
    new_title  = body.title.strip()
    new_album  = body.album.strip()
    new_album_artist = body.album_artist.strip()
    new_year = body.year.strip()
    new_track_number = body.track_number if body.track_number and body.track_number > 0 else None
    new_track_total = body.track_total if body.track_total and body.track_total > 0 else None
    if not new_artist or not new_title:
        raise HTTPException(status_code=422, detail="Artist and title are required")
    full_changes = None  # the full editor's edits; the compact editor leaves this as None
    if body.fields is not None:
        if "artist" in body.fields or "title" in body.fields:
            raise HTTPException(status_code=422, detail="Artist and title are sent as artist and title, not as fields")
        try:
            full_changes = clean_changes(body.fields)
        except TagFieldError as e:
            raise HTTPException(status_code=422, detail=str(e))
    elif new_track_number and new_track_total and new_track_number > new_track_total:
        raise HTTPException(status_code=422, detail="Track number cannot be greater than total tracks")

    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        _scope_frag, _scope_params = _user_scope(user_id, is_admin)
        row = conn.execute(
            f"SELECT * FROM jobs WHERE id = ? AND {_scope_frag}",
            (job_id, *_scope_params)
        ).fetchone()
        rp_playlist = conn.execute(
            "SELECT resolved_path FROM watched_playlist_tracks WHERE job_id = ? AND resolved_path IS NOT NULL LIMIT 1",
            (job_id,)
        ).fetchone()
        rp_artist = conn.execute(
            "SELECT resolved_path FROM watched_artist_tracks WHERE job_id = ? AND resolved_path IS NOT NULL LIMIT 1",
            (job_id,)
        ).fetchone()

    if not row:
        raise HTTPException(status_code=404, detail="Job not found")

    job = dict(row)
    if job["status"] not in ("completed", "completed_with_errors"):
        raise HTTPException(status_code=400, detail="Only completed jobs can be edited")
    if job.get("file_deleted"):
        raise HTTPException(status_code=400, detail="File has been deleted")

    old_artist = job.get("artist") or ""
    old_title  = job.get("title") or ""
    if not old_artist or not old_title:
        raise HTTPException(status_code=400, detail="Job has no artist/title metadata")

    # Resolve the file on disk, same priority order as delete_job_file. Only a
    # path MusicGrabber recorded, and only if it still vets: a name lookup could
    # land on Lidarr's copy and retag or rename that instead.
    file_path = authoritative_audio_file(job.get("final_path"), user_id)
    for rp_row in (rp_playlist, rp_artist):
        if file_path is not None:
            break
        if rp_row:
            file_path = authoritative_audio_file(rp_row["resolved_path"], user_id)
    if not file_path or not file_path.exists():
        raise HTTPException(
            status_code=404,
            detail="The file MusicGrabber downloaded is no longer where it left it, so there is nothing to edit",
        )

    # Work out whether we need to rename (artist or title changed)
    needs_rename = (new_artist != old_artist) or (new_title != old_title)
    new_file_path = file_path
    if needs_rename:
        new_stem = f"{sanitize_filename(new_artist)} - {sanitize_filename(new_title)}"
        new_file_path = file_path.parent / (new_stem + file_path.suffix)
        if new_file_path != file_path and new_file_path.exists():
            raise HTTPException(status_code=409, detail="A file with that artist and title already exists")

    current_tags = read_editable_tags(file_path)
    if full_changes is not None:
        # The full editor owns album, album artist, date and the numbers through
        # "fields"; whatever it did not touch keeps what the file and the job have.
        try:
            check_pairs(read_field_values(file_path), full_changes)
        except TagFieldError as e:
            raise HTTPException(status_code=422, detail=str(e))
        new_album = full_changes.get("album", job.get("album_name") or "")
        stale_ids = _stale_musicbrainz_ids(
            current_tags, full_changes.get("album", ""), full_changes.get("albumartist", ""), needs_rename)
        # Removing the album or album artist outright strands the IDs just as changing it does.
        removed = [key for key in ("album", "albumartist") if key in full_changes and not full_changes[key]]
        if any(current_tags.get("album" if key == "album" else "album_artist") for key in removed):
            stale_ids = MB_ALL_TAGS
    else:
        stale_ids = _stale_musicbrainz_ids(current_tags, new_album, new_album_artist, needs_rename)

    # Write tags first (in-place, file stays at old path). The stale IDs go
    # before the full editor's own edits, so an ID typed in beside a new album wins.
    try:
        if stale_ids:
            write_musicbrainz_tags(file_path, {}, clear=stale_ids)
        if full_changes is None:
            apply_metadata_to_file(
                file_path,
                artist=new_artist,
                title=new_title,
                album=new_album,
                year=new_year or None,
                track_number=new_track_number,
                track_total=new_track_total,
                album_artist=new_album_artist or None,
            )
        else:
            apply_metadata_to_file(file_path, artist=new_artist, title=new_title)
            write_tag_fields(file_path, full_changes)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to write tags: {e}")

    # Rename the file and sidecar if needed
    if needs_rename and new_file_path != file_path:
        try:
            file_path.rename(new_file_path)
            set_file_permissions(new_file_path)
            old_lrc = file_path.with_suffix(".lrc")
            if old_lrc.exists():
                try:
                    old_lrc.rename(new_file_path.with_suffix(".lrc"))
                    set_file_permissions(new_file_path.with_suffix(".lrc"))
                except OSError:
                    pass  # Stranded .lrc is a minor nuisance, not worth failing the whole request
        except OSError as e:
            raise HTTPException(status_code=500, detail=f"Tags written but rename failed: {e}")

    # Update the database now that disk is consistent
    resolved_str = str(new_file_path)
    with db_conn() as conn:
        conn.execute(
            "UPDATE jobs SET artist = ?, title = ?, album_name = ?, final_path = ? WHERE id = ?",
            (new_artist, new_title, new_album, resolved_str, job_id)
        )
        if rp_playlist:
            conn.execute(
                "UPDATE watched_playlist_tracks SET resolved_path = ? WHERE job_id = ?",
                (resolved_str, job_id)
            )
        if rp_artist:
            conn.execute(
                "UPDATE watched_artist_tracks SET resolved_path = ? WHERE job_id = ?",
                (resolved_str, job_id)
            )
        conn.commit()

    # The index holds the artist and title this file used to carry, and duplicate
    # detection trusts them: leave the old row standing and a later download of
    # some unrelated track gets refused as a duplicate of a name this file no
    # longer has. So the row is removed and read again rather than relocated,
    # because a retag changed the bytes and not merely the name. Unconditionally,
    # even when nothing was renamed, since an album correction moves no file and
    # the arrival hook skips re-reading a file whose size and timestamp have not
    # budged; without this it would happily serve the old album forever.
    library_index.remove_file(file_path)
    library_index.index_file(new_file_path)

    # Fire-and-forget rescan so library managers pick up the rename/retag
    spawn_daemon_thread(trigger_navidrome_scan, user_id=user_id)
    spawn_daemon_thread(trigger_jellyfin_scan, user_id=user_id)
    spawn_daemon_thread(trigger_plex_scan, user_id=user_id)

    if full_changes is not None:
        return {"success": True, "artist": new_artist, "title": new_title, "album": new_album,
                "fields": sorted(full_changes)}
    return {
        "success": True,
        "artist": new_artist,
        "title": new_title,
        "album": new_album,
        "album_artist": new_album_artist,
        "year": new_year,
        "track_number": new_track_number,
        "track_total": new_track_total,
    }


@router.get("/api/jobs/{job_id}/musicbrainz-guess")
def get_job_musicbrainz_guess(job_id: str, artist: str, title: str, http_request: Request):
    """Return a best-effort MusicBrainz tag guess for a queue item."""
    user_id = http_request.state.user_id
    is_admin = http_request.state.is_admin
    artist = (artist or "").strip()
    title = (title or "").strip()
    offset_raw = (http_request.query_params.get("offset") or "0").strip()
    if not artist or not title:
        raise HTTPException(status_code=422, detail="Artist and title are required")
    try:
        offset = int(offset_raw)
    except ValueError:
        raise HTTPException(status_code=422, detail="Invalid guess offset")
    if offset < 0:
        raise HTTPException(status_code=422, detail="Invalid guess offset")

    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        _scope_frag, _scope_params = _user_scope(user_id, is_admin)
        row = conn.execute(
            f"SELECT id, status, file_deleted, final_path FROM jobs WHERE id = ? AND {_scope_frag}",
            (job_id, *_scope_params)
        ).fetchone()

    if not row:
        raise HTTPException(status_code=404, detail="Job not found")
    if row["status"] not in ("completed", "completed_with_errors"):
        raise HTTPException(status_code=400, detail="Only completed jobs can be edited")
    if row["file_deleted"]:
        raise HTTPException(status_code=400, detail="File has been deleted")

    # The file only sharpens the guess (duration and the like), so a missing one
    # is not an error; it just is not guessed against. What it must never be is
    # whichever file a name lookup happens to turn up.
    file_path = authoritative_audio_file(row["final_path"], user_id)

    guess =guess_musicbrainz_tags(artist, title, offset=offset, file_path=file_path)
    if not guess:
        raise HTTPException(status_code=404, detail="No more suitable MusicBrainz matches found")

    return guess


@router.delete("/api/jobs/cleanup")
def cleanup_jobs(
    http_request: Request,
    status: Optional[str] = None,
    confirm: bool = False,
):
    """Delete completed, failed, or stale jobs.

    Admins clear the lot; standard users only clear their own rows.
    Peons get bounced; the UI hides the button but a curious one with dev
    tools open shouldn't get to nuke anything. The confirmation query parameter
    is deliberately enforced by the API as well as the browser prompt: scripts
    and test suites should not be able to erase Queue history by accident.
    """
    user = getattr(http_request.state, "user", None) or {}
    if user.get("role") == "peon":
        raise HTTPException(status_code=403, detail="Peons cannot clear the queue")
    if not confirm:
        raise HTTPException(
            status_code=400,
            detail="Confirmation required (use ?confirm=true)",
        )
    if status not in (None, "both", "completed", "failed", "stale"):
        raise HTTPException(
            status_code=400,
            detail="Invalid status (use completed, failed, stale, or both)",
        )

    # First, mark any stale jobs as failed so they get cleaned up
    cleanup_stale_jobs()

    is_admin = http_request.state.is_admin
    user_id = http_request.state.user_id
    scope_clause = "" if is_admin else " AND user_id = ?"
    scope_params: tuple = () if is_admin else (user_id,)

    with db_conn() as conn:
        if status == "completed":
            cursor = conn.execute(
                f"DELETE FROM jobs WHERE status IN ('completed', 'completed_with_errors'){scope_clause}",
                scope_params,
            )
        elif status == "failed":
            cursor = conn.execute(
                # Cancelled rows went nowhere either; they leave with the failures.
                f"DELETE FROM jobs WHERE status IN ('failed', 'cancelled'){scope_clause}",
                scope_params,
            )
        elif status == "stale":
            cursor = conn.execute(
                f"DELETE FROM jobs WHERE status IN ('downloading', 'queued') "
                f"AND created_at < datetime('now', ? || ' seconds'){scope_clause}",
                (str(-STALE_JOB_TIMEOUT), *scope_params),
            )
        else:  # Omitted or explicitly "both".
            cursor = conn.execute(
                f"DELETE FROM jobs WHERE status IN ('completed', 'completed_with_errors', 'failed', 'cancelled'){scope_clause}",
                scope_params,
            )

        deleted_count = cursor.rowcount
        conn.commit()

    return {"deleted": deleted_count}
