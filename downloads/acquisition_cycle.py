"""
MusicGrabber - Automatic acquisition cycle

Walks a ranked candidate pool for one track, handing each candidate to the
right worker until one sticks or the pool runs dry. Bulk imports, watched
playlists and the Queue's rescue all start here.
"""

import time
from datetime import datetime, timezone

from core.db import db_conn
from core.notifications import failure_notices_held, send_notification
from core.settings import get_setting_bool
from downloads import silence
from downloads.artist_gate import automatic_reject_keywords
from downloads.fallback import _find_alternate_search_candidate
from downloads.jobs import _is_slskd_job, _job_was_cancelled, _update_job, _wait_for_library
from downloads.worker_slskd import process_slskd_download
from downloads.worker_ytdlp import process_download
from ingest.acquisition import (
    finish_acquisition_attempt, finish_acquisition_cycle, start_acquisition_attempt,
)
import sources

# How often a single's long Usenet wait writes the same words to its job
# again, to keep its heartbeat (see cleanup_stale_jobs) without a write per poll.
_SINGLE_HEARTBEAT_SECONDS = 30


def _last_resort_single(
    job_id: str,
    expected_artist: str,
    expected_title: str,
    allowed_sources: set[str] | None,
    found: dict[str, list] | None,
) -> tuple[dict | None, str]:
    """The track off a single, EP or CD single, from a source that can fetch
    one (Usenet), once nothing else has worked: (a result for its file, ""),
    or (None, what became of the singles it tried, "" if it found none).

    found holds releases a caller has already searched for, by source, so they
    are not searched for twice. The download can take minutes; the job's line
    says how it is going meanwhile, which also keeps it from being swept up as
    stale.
    """
    last = {"text": None, "at": 0.0}

    def progress(text: str) -> bool:
        if _job_was_cancelled(job_id):
            return False
        now = time.monotonic()
        if text != last["text"] or now - last["at"] >= _SINGLE_HEARTBEAT_SECONDS:
            _update_job(job_id, status="downloading", progress_stage=text)
            last.update(text=text, at=now)
        return True

    tried = ""
    for source in sources.single_fetchers(allowed_sources):
        releases = (found or {}).get(source.id)
        if releases is None:
            progress(f"{source.label}: looking for a single of it, as a last resort")
            releases = source.find_single(expected_artist, expected_title)
        if not releases:
            continue
        print(f"Last resort for '{expected_artist} - {expected_title}': {len(releases)} single(s) on {source.label}")
        result = source.fetch_single(expected_artist, expected_title, releases, progress=progress)
        if result:
            return result, ""
        tried = last["text"] or f"{source.label}'s singles of it came to nothing"
    return None, tried


def _requested_video_fallback_candidate(
    video_id: str | None,
    expected_artist: str,
    expected_title: str,
    allowed_sources: set[str] | None,
    user_id: str | None,
) -> dict | None:
    """Return the explicitly enabled original YouTube video as a final candidate."""
    if (
        not video_id
        or "://" in video_id  # another source's pinned file, not a YouTube video
        or (allowed_sources is not None and "youtube" not in allowed_sources)
        or not get_setting_bool("youtube_requested_video_fallback", False, user_id=user_id)
    ):
        return None
    return {
        "video_id": video_id,
        "source": "youtube",
        "source_url": f"https://www.youtube.com/watch?v={video_id}",
        "artist": expected_artist,
        "title": expected_title,
        "requested_video_fallback": True,
    }


def process_acquisition_cycle(
    job_id: str,
    initial_candidate: dict,
    expected_artist: str,
    expected_title: str,
    convert_audio: bool = True,
    *,
    target_id: str,
    cycle: int,
    automatic: bool,
    candidate_pool: list[dict] | None = None,
    allowed_sources: set[str] | None = None,
    priority_source: str | None = None,
    playlist_name: str | None = None,
    use_playlists_dir: bool = False,
    user_id: str | None = None,
    override_dir: str | None = None,
    skip_dupe_check: bool = False,
    custom_subdir: str | None = None,
    original_youtube_video_id: str | None = None,
    singles_found: dict[str, list] | None = None,
) -> None:
    """Run one bounded candidate cycle and persist every source leg.

    Manual selections contain exactly one candidate. Automatic callers may try
    one candidate from each healthy allowed source, ordered by known quality;
    Soulseek's own worker may try another peer without leaving Soulseek. When
    all of that comes to nothing, an automatic cycle has one last go: the
    track off a single from Usenet (see _last_resort_single). With no
    initial_candidate it goes straight there, using singles_found, which is
    what a caller that found nothing else hands it.
    """
    if not _wait_for_library(job_id):
        finish_acquisition_cycle(target_id, "cancelled", "Cancelled")
        return
    candidate = dict(initial_candidate) if initial_candidate else None
    available_candidates = [dict(item) for item in (candidate_pool or [])]
    attempted_ids: set[str] = set()
    attempted_sources: set[str] = set()
    last_error = "No candidate succeeded"
    source = None

    def _give_up() -> None:
        # The workers' own failure notices were held while other sources
        # might still deliver, so this is the one that actually goes out.
        finish_acquisition_cycle(target_id, "failed", last_error)
        send_notification(
            notification_type="error",
            title=expected_title,
            artist=expected_artist,
            source=source,
            status="failed",
            error=last_error,
            user_id=user_id,
        )

    requested_video_tried = False
    single_tried = False

    def _single(found: dict[str, list] | None) -> dict | None:
        """Ask for the track off a single. A fruitless try leaves the job
        failed with what became of it, not on "downloading", where the
        single's progress left it."""
        nonlocal single_tried, last_error
        single_tried = True
        result, tried = _last_resort_single(job_id, expected_artist, expected_title, allowed_sources, found)
        if result is None:
            if not initial_candidate:
                last_error = f"No other source had it. {tried}" if tried else "Nothing found anywhere, Usenet's singles included"
            elif tried:
                last_error = f"{last_error}. {tried}"
            _update_job(
                job_id, status="failed", error=last_error, progress_stage=None,
                completed_at=datetime.now(timezone.utc).isoformat(),
            )
        return result

    if candidate is None and automatic:
        candidate = _single(singles_found)
    while candidate:
        if _job_was_cancelled(job_id):
            finish_acquisition_cycle(target_id, "cancelled", "Cancelled")
            return

        source = (candidate.get("source") or "youtube").strip().lower()
        candidate_id = str(candidate.get("video_id") or "").strip()
        source_url = candidate.get("source_url")
        slskd_username = candidate.get("slskd_username")
        slskd_filename = candidate.get("slskd_filename")
        slskd_size = candidate.get("slskd_size") or candidate.get("size")
        if _is_slskd_job(source) and not source_url and slskd_username:
            source_url = f"soulseek://{slskd_username}/{slskd_filename or ''}"

        _update_job(
            job_id,
            status="queued",
            source=source,
            video_id=candidate_id,
            source_url=source_url,
            slskd_username=slskd_username,
            slskd_filename=slskd_filename,
            slskd_size=slskd_size,
            error=None,
            completed_at=None,
            requested_video_fallback=int(bool(candidate.get("requested_video_fallback"))),
        )
        attempt_id = start_acquisition_attempt(target_id, cycle, job_id, candidate)

        try:
            with failure_notices_held():
                if _is_slskd_job(source):
                    process_slskd_download(
                        job_id,
                        slskd_username,
                        slskd_filename,
                        expected_artist,
                        expected_title,
                        convert_audio,
                        user_id=user_id,
                        override_dir=override_dir,
                        playlist_name=playlist_name,
                        use_playlists_dir=use_playlists_dir,
                        custom_subdir=custom_subdir,
                        slskd_size=slskd_size,
                        skip_dupe_check=skip_dupe_check,
                    )
                elif source == silence.SOURCE:
                    silence.make_silence(
                        job_id,
                        source_url,
                        expected_artist,
                        expected_title,
                        convert_audio,
                        playlist_name=playlist_name,
                        use_playlists_dir=use_playlists_dir,
                        user_id=user_id,
                        override_dir=override_dir,
                        custom_subdir=custom_subdir,
                    )
                else:
                    process_download(
                        job_id,
                        candidate_id,
                        convert_audio,
                        source_url=source_url,
                        playlist_name=playlist_name,
                        use_playlists_dir=use_playlists_dir,
                        attempted_ids={candidate_id} if candidate_id else set(),
                        user_id=user_id,
                        override_dir=override_dir,
                        skip_dupe_check=skip_dupe_check,
                        custom_subdir=custom_subdir,
                        fallback_allowed_sources=allowed_sources,
                        allow_cross_source_fallback=False,
                    )
        except Exception as exc:
            _update_job(
                job_id,
                status="failed",
                error=str(exc),
                progress_stage=None,
                completed_at=datetime.now(timezone.utc).isoformat(),
            )

        with db_conn() as conn:
            row = conn.execute(
                "SELECT status, error, source, video_id FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
        status = row[0] if row else "failed"
        last_error = (row[1] if row else None) or "Download failed"
        if status in {"completed", "completed_with_errors"}:
            finish_acquisition_attempt(attempt_id, "completed")
            finish_acquisition_cycle(target_id, "completed")
            return
        if status == "cancelled":
            finish_acquisition_attempt(attempt_id, "cancelled", last_error)
            finish_acquisition_cycle(target_id, "cancelled", last_error)
            return

        finish_acquisition_attempt(attempt_id, "failed", last_error)
        attempted_sources.add(source)
        if candidate_id:
            attempted_ids.add(candidate_id)
        # The worker may have hopped to the source's other route (Zarz to
        # Amazon) and failed there too; that one is spent as well.
        if row and row[2]:
            attempted_sources.add(str(row[2]).strip().lower())
        if row and row[3]:
            attempted_ids.add(str(row[3]).strip())

        # Silence that could not be made will not be found by searching for it.
        if not automatic or source == silence.SOURCE or not get_setting_bool(
            "source_offline_fallback", True, user_id=user_id
        ):
            _give_up()
            return

        candidate = next(
            (
                item for item in available_candidates
                if (item.get("source") or "youtube").strip().lower()
                not in attempted_sources
                and str(item.get("video_id") or "").strip() not in attempted_ids
            ),
            None,
        )
        if candidate is None:
            candidate = _find_alternate_search_candidate(
                f"{expected_artist} - {expected_title}".strip(" -"),
                attempted_ids,
                exclude_sources=attempted_sources,
                expected_artist=expected_artist,
                expected_title=expected_title,
                allowed_sources=allowed_sources,
                priority_source=priority_source,
                lyrics_preference="none" if override_dir else None,
                reject_keywords=automatic_reject_keywords(user_id),
            )
        if candidate is None and not requested_video_tried:
            requested_video_tried = True
            candidate = _requested_video_fallback_candidate(
                original_youtube_video_id,
                expected_artist,
                expected_title,
                allowed_sources,
                user_id,
            )
        if candidate is None and not single_tried:
            candidate = _single(None)

    _give_up()
