"""
MusicGrabber - Rescue routes

A failed job's way back: listing other candidates for the same track, trying
the next one, queueing a chosen one, or accepting what arrived anyway. Also an
Unsure job's way forward (GitLab #109): the library's copy is the track, or it
is not and the track is fetched the way its import would have fetched it.
"""

import json
import sqlite3
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request

from core.constants import SEARCH_SLOT_WAIT_INTERACTIVE, SEARCH_SLOT_WAIT_AUTOMATED
from core.db import db_conn, save_search_decision
from core.models import QueueRescueCandidateRequest, ResolveUnsureRequest
from core.utils import hash_track, spawn_daemon_thread
from downloads.acquisition_cycle import process_acquisition_cycle
from downloads.artist_gate import automatic_reject_keywords
from downloads.jobs import insert_job, new_job_id as mint_job_id
from downloads.m3u import create_bulk_playlist
from downloads.naming import _display_path
from downloads.watched import _mark_watched_track_downloaded
from ingest.bulk_import import _get_download_pool
from ingest.acquisition import (
    acquisition_candidate_summary, begin_acquisition_cycle, finish_acquisition_cycle,
    parse_allowed_sources, rank_automatic_candidates, stored_rescue_candidates,
)
from routes.common import _job_source_url, _user_scope
from search.engine import search_all
import sources


router = APIRouter()


def _rescue_context(
    job_id: str, user_id: str | None, is_admin: bool, status: str = "failed"
) -> tuple[dict, dict]:
    """Load an owned job in `status` (failed, unless Unsure) and its automatic target."""
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        _scope_frag, _scope_params = _user_scope(user_id, is_admin)
        _scope_frag = _scope_frag.replace("user_id", "j.user_id")
        row = conn.execute(
            f"""SELECT j.*, at.user_id AS target_user_id, at.owner_type,
                       at.owner_key, at.mode AS target_mode, at.artist AS target_artist,
                       at.title AS target_title, at.isrc AS target_isrc,
                       at.allowed_sources, at.priority_source,
                       at.convert_audio AS target_convert_audio,
                       at.destination_json, at.status AS target_status
                FROM jobs j
                JOIN acquisition_targets at ON at.id = j.acquisition_target_id
                WHERE j.id = ? AND {_scope_frag}""",
            (job_id, *_scope_params),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Automatic acquisition job not found")
    data = dict(row)
    if data.get("target_mode") != "automatic":
        raise HTTPException(
            status_code=400,
            detail="This was a manually pinned source; use Re-download to honour that source",
        )
    if data.get("status") != status:
        raise HTTPException(
            status_code=400,
            detail="Only failed automatic jobs can be rescued"
            if status == "failed" else f"That job is no longer {status}",
        )
    try:
        destination = json.loads(data.get("destination_json") or "{}")
    except (TypeError, ValueError):
        destination = {}
    return data, destination


def _candidate_can_download(candidate: dict) -> bool:
    # Rescue candidates are replayed automatically later, well away from any
    # human, so a bogus URL that slipped into storage must not get a second
    # chance at being fetched, and a retired source's candidate gets none at all.
    try:
        _job_source_url(
            (candidate.get("source") or "youtube").strip().lower(),
            video_id=candidate.get("video_id"),
            source_url=candidate.get("source_url"),
            slskd_username=candidate.get("slskd_username"),
            slskd_filename=candidate.get("slskd_filename"),
        )
    except ValueError:
        return False
    return True


def _rescue_candidates_for_target(target_id: str, allowed_sources: set[str] | None) -> list[dict]:
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        candidates = stored_rescue_candidates(conn, target_id)
        attempts = conn.execute(
            """SELECT source, candidate_id
               FROM acquisition_attempts WHERE target_id = ?""",
            (target_id,),
        ).fetchall()
    attempted = {
        ((row["source"] or "youtube").lower(), str(row["candidate_id"] or ""))
        for row in attempts
    }
    results = []
    for candidate in candidates:
        source = (candidate.get("source") or "youtube").strip().lower()
        if allowed_sources is not None and source not in allowed_sources:
            continue
        candidate["attempted"] = (source, str(candidate.get("video_id") or "")) in attempted
        candidate["selectable"] = _candidate_can_download(candidate)
        results.append(candidate)
    return results


def _rescue_routing(job: dict, destination: dict) -> tuple[str | None, bool, str | None]:
    use_playlists_dir = bool(destination.get("use_playlists_dir"))
    custom_subdir = (destination.get("custom_subdir") or "").strip() or None
    playlist_name = (destination.get("playlist_name") or "").strip() or None
    watch_playlist_id = destination.get("watch_playlist_id")
    if watch_playlist_id:
        with db_conn() as conn:
            row = conn.execute(
                "SELECT name, use_playlists_dir, custom_subdir FROM watched_playlists WHERE id = ?",
                (watch_playlist_id,),
            ).fetchone()
        if row:
            playlist_name = row[0]
            use_playlists_dir = bool(row[1])
            custom_subdir = (row[2] or "").strip() or custom_subdir
    if not (use_playlists_dir or custom_subdir):
        playlist_name = None
    return playlist_name, use_playlists_dir, custom_subdir


def _search_rescue_candidates(job: dict, slot_wait: float) -> list[dict]:
    """Repeat automatic search without dropping an album/playlist's ISRC identity."""
    artist = job.get("target_artist") or job.get("artist") or ""
    title = job.get("target_title") or job.get("title") or ""
    allowed = parse_allowed_sources(job.get("allowed_sources"))
    raw: list[dict] = []
    isrc = (job.get("target_isrc") or "").strip()
    exact = sources.resolve_isrc(isrc, artist, title, allowed)
    if exact:
        raw.append(exact)
    searched, _ = search_all(
        f"{artist} - {title}".strip(" -"),
        limit=12,
        sources=sorted(allowed) if allowed is not None else None,
        include_slow=True,
        slot_wait=slot_wait,
        return_all_source_results=True,
    )
    seen = {
        ((item.get("source") or "youtube").lower(), str(item.get("video_id") or ""))
        for item in raw
    }
    raw.extend(
        item for item in searched
        if ((item.get("source") or "youtube").lower(), str(item.get("video_id") or ""))
        not in seen
    )
    ranked, _rejected = rank_automatic_candidates(
        raw, artist, title, priority_source=job.get("priority_source"),
        lyrics_preference="none" if isrc or job.get("override_dir") else None,
    )
    return ranked


def _create_rescue_job(job: dict, destination: dict, candidate: dict | None = None) -> tuple[str, int]:
    """Append a new Queue row without erasing the failed attempt it rescues."""
    target_id = job["acquisition_target_id"]
    new_job_id = mint_job_id()
    # A candidate means somebody chose it in Choose version; none means Retry.
    user_chosen = int(bool(candidate))
    candidate = candidate or {}
    source = (candidate.get("source") or job.get("source") or "youtube").strip().lower()
    video_id = candidate.get("video_id") or ""
    source_url = candidate.get("source_url")
    if not source_url:
        try:
            source_url = _job_source_url(
                source, video_id=video_id,
                slskd_username=candidate.get("slskd_username"),
                slskd_filename=candidate.get("slskd_filename"),
            )
        except ValueError:
            source_url = None

    with db_conn() as conn:
        # BEGIN IMMEDIATE takes the write lock before we look, so the "is one
        # already running?" check and the row that answers it cannot be separated.
        # Two clicks on Retry used to both find nothing running and both queue a
        # rescue, doubling up on a target that is only allowed one at a time.
        conn.execute("BEGIN IMMEDIATE")
        active = conn.execute(
            """SELECT 1 FROM jobs
               WHERE acquisition_target_id = ? AND status IN ('queued', 'downloading')
               LIMIT 1""",
            (target_id,),
        ).fetchone()
        if active:
            conn.execute("ROLLBACK")
            raise HTTPException(status_code=409, detail="A rescue attempt is already running")

        # Claiming the cycle inside the same transaction means a rescue that
        # loses the race does not quietly burn a cycle on its way out.
        cycle = begin_acquisition_cycle(target_id, conn=conn)
        insert_job(
            conn, new_job_id, user_id=job.get("target_user_id") or job.get("user_id"),
            video_id=video_id,
            title=job.get("target_title") or job.get("title") or "",
            artist=job.get("target_artist") or job.get("artist") or "",
            status="queued", download_type="single",
            playlist_name=job.get("playlist_name"), source=source,
            slskd_username=candidate.get("slskd_username"),
            slskd_filename=candidate.get("slskd_filename"),
            slskd_size=candidate.get("slskd_size") or candidate.get("size"),
            convert_audio=int(bool(job.get("target_convert_audio"))), source_url=source_url,
            override_dir=destination.get("override_dir") or job.get("override_dir"),
            album_release_mbid=destination.get("album_release_mbid") or job.get("album_release_mbid"),
            album_name=job.get("album_name"), album_track_title=job.get("album_track_title"),
            album_track_number=job.get("album_track_number"),
            album_track_total=job.get("album_track_total"),
            acquisition_target_id=target_id, acquisition_cycle=cycle,
            progress_stage="Finding next option", user_chosen=user_chosen,
        )
        if job.get("album_context"):
            conn.execute("UPDATE jobs SET album_context = ? WHERE id = ?", (job["album_context"], new_job_id))
        conn.execute(
            """UPDATE bulk_import_tracks
               SET job_id = ?, status = 'queued', error = NULL, acquisition_cycle = ?
               WHERE acquisition_target_id = ?""",
            (new_job_id, cycle, target_id),
        )
        watch_playlist_id = destination.get("watch_playlist_id")
        if watch_playlist_id:
            conn.execute(
                """UPDATE watched_playlist_tracks
                   SET job_id = ?, downloaded_at = NULL
                   WHERE playlist_id = ? AND track_hash = ?""",
                (
                    new_job_id, watch_playlist_id,
                    hash_track(job.get("target_artist") or "", job.get("target_title") or ""),
                ),
            )
        watch_artist_id = destination.get("watch_artist_id")
        if watch_artist_id:
            conn.execute(
                """UPDATE watched_artist_tracks
                   SET job_id = ?, downloaded_at = NULL
                   WHERE artist_id = ? AND track_hash = ?""",
                (
                    new_job_id, watch_artist_id,
                    hash_track(job.get("target_artist") or "", job.get("target_title") or ""),
                ),
            )
        conn.commit()
    return new_job_id, cycle


def _run_rescue_cycle(
    job: dict,
    destination: dict,
    new_job_id: str,
    cycle: int,
    candidates: list[dict],
    automatic: bool,
    force_download: bool = False,
) -> None:
    """force_download: somebody has already said the library's copy is not this
    track, so the download job must not find that copy and stop (GitLab #109)."""
    target_id = job["acquisition_target_id"]
    artist = job.get("target_artist") or job.get("artist") or ""
    title = job.get("target_title") or job.get("title") or ""
    allowed_sources = parse_allowed_sources(job.get("allowed_sources"))
    priority_source = job.get("priority_source")

    if automatic:
        untried = [candidate for candidate in candidates if not candidate.get("attempted")]
        candidate_pool = [candidate for candidate in untried if _candidate_can_download(candidate)]
        if not candidate_pool:
            try:
                candidate_pool = _search_rescue_candidates(
                    job, SEARCH_SLOT_WAIT_AUTOMATED
                )
            except Exception as exc:
                candidate_pool = []
                failure = f"Rescue search failed: {exc}"
        else:
            candidate_pool, _rejected = rank_automatic_candidates(
                candidate_pool, artist, title, priority_source=priority_source,
                lyrics_preference="none" if job.get("target_isrc") or job.get("override_dir") else None,
                reject_keywords=automatic_reject_keywords(job.get("user_id")),
            )
        if not candidate_pool:
            failure = locals().get("failure", "No suitable rescue candidates found")
            with db_conn() as conn:
                conn.execute(
                    """UPDATE jobs SET status = 'failed', error = ?, progress_stage = NULL,
                              completed_at = datetime('now') WHERE id = ?""",
                    (failure, new_job_id),
                )
                conn.execute(
                    """UPDATE bulk_import_tracks SET status = 'failed', error = ?
                       WHERE acquisition_target_id = ?""",
                    (failure, target_id),
                )
                conn.commit()
            finish_acquisition_cycle(target_id, "failed", failure)
            return
        save_search_decision(
            new_job_id,
            f"{artist} - {title}".strip(" -"),
            acquisition_candidate_summary(candidate_pool[0]),
            [acquisition_candidate_summary(item) for item in candidate_pool[1:4]],
        )
    else:
        candidate_pool = [candidate for candidate in candidates if _candidate_can_download(candidate)]
        if not candidate_pool:
            failure = "The selected candidate no longer has enough download information"
            with db_conn() as conn:
                conn.execute(
                    "UPDATE jobs SET status = 'failed', error = ?, progress_stage = NULL WHERE id = ?",
                    (failure, new_job_id),
                )
                conn.execute(
                    """UPDATE bulk_import_tracks SET status = 'failed', error = ?
                       WHERE acquisition_target_id = ?""",
                    (failure, target_id),
                )
                conn.commit()
            finish_acquisition_cycle(target_id, "failed", failure)
            return

    playlist_name, use_playlists_dir, custom_subdir = _rescue_routing(job, destination)
    process_acquisition_cycle(
        new_job_id,
        candidate_pool[0],
        artist,
        title,
        bool(job.get("target_convert_audio")),
        target_id=target_id,
        cycle=cycle,
        automatic=automatic,
        candidate_pool=candidate_pool,
        allowed_sources=allowed_sources if automatic else {
            (candidate_pool[0].get("source") or "youtube").lower()
        },
        priority_source=priority_source if automatic else candidate_pool[0].get("source"),
        playlist_name=playlist_name,
        use_playlists_dir=use_playlists_dir,
        user_id=job.get("target_user_id") or job.get("user_id"),
        override_dir=destination.get("override_dir") or job.get("override_dir"),
        skip_dupe_check=force_download or bool(destination.get("override_dir") or job.get("override_dir")),
        custom_subdir=custom_subdir,
    )
    with db_conn() as conn:
        state_row = conn.execute(
            "SELECT status, error FROM jobs WHERE id = ?", (new_job_id,)
        ).fetchone()
        if state_row:
            track_status = (
                "completed"
                if state_row[0] in ("completed", "completed_with_errors")
                else "cancelled" if state_row[0] == "cancelled" else "failed"
            )
            conn.execute(
                """UPDATE bulk_import_tracks SET status = ?, error = ?
                   WHERE acquisition_target_id = ?""",
                (
                    track_status,
                    None if track_status == "completed" else state_row[1],
                    target_id,
                ),
            )
            conn.commit()


@router.get("/api/jobs/{job_id}/rescue-candidates")
def get_job_rescue_candidates(job_id: str, http_request: Request):
    job, _destination = _rescue_context(
        job_id, http_request.state.user_id, http_request.state.is_admin
    )
    candidates = _rescue_candidates_for_target(
        job["acquisition_target_id"], parse_allowed_sources(job.get("allowed_sources"))
    )
    return {
        "artist": job.get("target_artist") or job.get("artist") or "",
        "title": job.get("target_title") or job.get("title") or "",
        "candidates": candidates,
    }


@router.post("/api/jobs/{job_id}/rescue-candidates/refresh")
def refresh_job_rescue_candidates(job_id: str, http_request: Request):
    job, _destination = _rescue_context(
        job_id, http_request.state.user_id, http_request.state.is_admin
    )
    artist = job.get("target_artist") or job.get("artist") or ""
    title = job.get("target_title") or job.get("title") or ""
    try:
        ranked = _search_rescue_candidates(job, SEARCH_SLOT_WAIT_INTERACTIVE)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Candidate search failed: {exc}")
    if ranked:
        save_search_decision(
            job_id,
            f"{artist} - {title}".strip(" -"),
            acquisition_candidate_summary(ranked[0]),
            [acquisition_candidate_summary(item) for item in ranked[1:4]],
        )
    return get_job_rescue_candidates(job_id, http_request)


@router.post("/api/jobs/{job_id}/retry-next")
def retry_job_next_option(job_id: str, http_request: Request):
    job, destination = _rescue_context(
        job_id, http_request.state.user_id, http_request.state.is_admin
    )
    candidates = _rescue_candidates_for_target(
        job["acquisition_target_id"], parse_allowed_sources(job.get("allowed_sources"))
    )
    new_job_id, cycle = _create_rescue_job(job, destination)
    spawn_daemon_thread(
        _run_rescue_cycle, job, destination, new_job_id, cycle, candidates, True
    )
    return {"job_id": new_job_id, "status": "queued"}


@router.post("/api/jobs/{job_id}/rescue-candidate")
def queue_job_rescue_candidate(
    job_id: str, body: QueueRescueCandidateRequest, http_request: Request
):
    job, destination = _rescue_context(
        job_id, http_request.state.user_id, http_request.state.is_admin
    )
    allowed = parse_allowed_sources(job.get("allowed_sources"))
    candidates = _rescue_candidates_for_target(job["acquisition_target_id"], allowed)
    candidate = next(
        (item for item in candidates if item.get("candidate_key") == body.candidate_key),
        None,
    )
    if not candidate:
        raise HTTPException(status_code=404, detail="Stored candidate not found")
    if not candidate.get("selectable"):
        raise HTTPException(status_code=400, detail="Candidate download details have expired; search again")
    new_job_id, cycle = _create_rescue_job(job, destination, candidate)
    spawn_daemon_thread(
        _run_rescue_cycle, job, destination, new_job_id, cycle, [candidate], False
    )
    return {"job_id": new_job_id, "status": "queued"}


# ---------------------------------------------------------------------------
# Unsure jobs (GitLab #109): the library has something that might be the
# track, and an import asked a human rather than guess either way.
# ---------------------------------------------------------------------------

def _rebuild_import_playlists(job_ids: list[str]) -> None:
    """Re-run the M3U of each finished import these jobs came from.

    An import writes its playlist once, when it finishes; a question answered
    after that would otherwise never make it in. It merges, so this is safe.
    """
    done = set()
    for job_id in job_ids:
        with db_conn() as conn:
            row = conn.execute(
                """SELECT bi.id, bi.playlist_name, bi.use_playlists_dir, bi.user_id
                   FROM bulk_import_tracks t JOIN bulk_imports bi ON bi.id = t.import_id
                   WHERE t.job_id = ? AND bi.create_playlist = 1 AND bi.status = 'completed'""",
                (job_id,),
            ).fetchone()
        if row and row[0] not in done:
            done.add(row[0])
            create_bulk_playlist(row[0], row[1] or f"Playlist {row[0]}", bool(row[2]), row[3])


def _keep_the_library_copy(job_id: str) -> bool:
    """File an Unsure job the way a duplicate is filed: it was already here."""
    with db_conn() as conn:
        row = conn.execute(
            "SELECT final_path FROM jobs WHERE id = ? AND status = 'unsure'", (job_id,)
        ).fetchone()
        if not row:
            return False
        path = Path(row[0]) if row[0] else None
        error = f"Already exists: {_display_path(path) if path else 'in your library'}"
        if not conn.execute(
            """UPDATE jobs SET status = 'completed', error = ?, progress_stage = NULL,
                      completed_at = datetime('now')
               WHERE id = ? AND status = 'unsure'""",
            (error, job_id),
        ).rowcount:
            return False
        conn.execute(
            "UPDATE bulk_import_tracks SET status = 'completed', error = ? WHERE job_id = ?",
            (error, job_id),
        )
        conn.commit()
    _mark_watched_track_downloaded(
        job_id, resolved_path=path if path and path.exists() else None, skip_mismatch=True
    )
    return True


def _claim_unsure_job(job_id: str, target_id: str) -> int | None:
    """Turn an Unsure job into a queued one, once, and open its acquisition cycle."""
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        # Fresh created_at: the elapsed clock should count the download, not
        # however long the question sat there waiting for an answer.
        if not conn.execute(
            """UPDATE jobs SET status = 'queued', error = NULL, final_path = NULL,
                      progress_stage = 'Finding the best copy', created_at = datetime('now'),
                      progress_at = datetime('now')
               WHERE id = ? AND status = 'unsure'""",
            (job_id,),
        ).rowcount:
            conn.execute("ROLLBACK")
            return None
        cycle = begin_acquisition_cycle(target_id, conn=conn)
        conn.execute("UPDATE jobs SET acquisition_cycle = ? WHERE id = ?", (cycle, job_id))
        conn.execute(
            """UPDATE bulk_import_tracks SET status = 'queued', error = NULL, acquisition_cycle = ?
               WHERE job_id = ?""",
            (cycle, job_id),
        )
        conn.commit()
    return cycle


def _download_it_after_all(job: dict, destination: dict, cycle: int) -> None:
    """Search and download an Unsure track, as its import would have, minus the dupe check."""
    job_id = job["id"]
    try:
        _run_rescue_cycle(job, destination, job_id, cycle, [], True, force_download=True)
    except Exception as exc:
        # The pool would swallow this and leave the job queued for ever.
        print(f"Unsure job {job_id}: download failed: {exc}")
        with db_conn() as conn:
            conn.execute(
                """UPDATE jobs SET status = 'failed', error = ?, progress_stage = NULL,
                          completed_at = datetime('now')
                   WHERE id = ? AND status IN ('queued', 'downloading')""",
                (str(exc)[:500], job_id),
            )
            conn.execute(
                "UPDATE bulk_import_tracks SET status = 'failed', error = ? WHERE job_id = ?",
                (str(exc)[:200], job_id),
            )
            conn.commit()
        finish_acquisition_cycle(job["acquisition_target_id"], "failed", str(exc))
        return
    with db_conn() as conn:
        state = conn.execute("SELECT status FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if state and state[0] == "completed":
        _rebuild_import_playlists([job_id])


@router.post("/api/jobs/unsure/resolve")
def resolve_unsure_jobs(body: ResolveUnsureRequest, http_request: Request):
    """Answer Unsure jobs: is the library's copy the track or not?

    same: each is filed as already in the library, and its watched or import
    playlist picks the existing file up. different: each is searched for and
    downloaded the way its import would have, through the shared download pool,
    so "all of them" still takes turns. No job_ids means every Unsure job you can see.
    """
    user_id = http_request.state.user_id
    is_admin = http_request.state.is_admin
    if body.job_ids is not None and not body.job_ids:
        return {"verdict": body.verdict, "resolved": 0}
    scope_frag, scope_params = _user_scope(user_id, is_admin)
    with db_conn() as conn:
        if body.job_ids is None:
            rows = conn.execute(
                f"SELECT id FROM jobs WHERE status = 'unsure' AND {scope_frag} ORDER BY created_at, rowid",
                scope_params,
            )
        else:
            placeholders = ",".join("?" * len(body.job_ids))
            rows = conn.execute(
                f"""SELECT id FROM jobs WHERE status = 'unsure' AND id IN ({placeholders})
                    AND {scope_frag} ORDER BY created_at, rowid""",
                (*body.job_ids, *scope_params),
            )
        job_ids = [row[0] for row in rows]

    if body.verdict == "same":
        kept = [job_id for job_id in job_ids if _keep_the_library_copy(job_id)]
        if kept:
            spawn_daemon_thread(_rebuild_import_playlists, kept)
        return {"verdict": "same", "resolved": len(kept)}

    queued = 0
    for job_id in job_ids:
        try:
            job, destination = _rescue_context(job_id, user_id, is_admin, status="unsure")
        except HTTPException:
            continue  # Answered by somebody else meanwhile, or a pinned source.
        cycle = _claim_unsure_job(job_id, job["acquisition_target_id"])
        if cycle is None:
            continue
        _get_download_pool().submit(_download_it_after_all, job, destination, cycle)
        queued += 1
    return {"verdict": "different", "resolved": queued}
