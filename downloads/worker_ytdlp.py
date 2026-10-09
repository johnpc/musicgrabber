"""
MusicGrabber - yt-dlp worker

process_download is where every non-Soulseek job starts. A direct source's URL
goes to the direct worker; everything else (YouTube, SoundCloud) is fetched with
yt-dlp here and handed to the shared finish.
"""

import json
import sqlite3
from datetime import datetime, timezone
from functools import partial

from core.constants import TIMEOUT_YTDLP_INFO, TIMEOUT_YTDLP_DOWNLOAD
from core.db import db_conn
from core.notifications import send_notification
from core.settings import get_setting_bool
from core.utils import extract_artist_title, is_valid_youtube_id
from downloads.checks import (
    _AUDIO_RECHECK_MAX_ATTEMPTS, _find_downloaded_audio_or_raise, _note_blacklist_entry,
    _validate_audio_integrity,
)
from downloads.fallback import (
    _AUDIO_RESEARCH_MAX_ALTERNATES, _continue_with_alternate, _find_alternate_search_candidate,
)
from downloads.finish import (
    UnwantedVersion, WrongRecording, _complete_if_already_have,
    _complete_if_existing_album_track, _complete_single_job, _destination, _fail_job,
    _finish_track, _load_track_job,
)
from downloads.jobs import _job_was_cancelled, _normalise_source_allowlist, _update_job
from downloads.staging import (
    _cleanup_temp_files, _clear_staging_dir, _make_staging_dir, _promote_from_staging,
)
from downloads.worker_direct import _process_direct_mp3_download
from downloads.ytdlp_command import (
    _build_ytdlp_download_cmd, _extract_source_format_from_info, _format_info_lookup_error,
    _is_permission_error, _recover_from_ytdlp_postprocess_failure,
    _remux_album_webm_for_tagging, _retry_ytdlp_without_thumbnail, _run_ytdlp_with_retries,
    youtube_cookies_apply,
)
import sources
from toolkit.ytdlp import (
    _ytdlp_base_args, _is_ytdlp_403, _note_cookie_failure, run_ytdlp_with_retries,
)


def process_download(job_id: str, video_id: str, convert_audio: bool = True, source_url: str = None,
                     playlist_name: str = None, use_playlists_dir: bool = False,
                     attempted_ids: set[str] | None = None, integrity_attempt: int = 1,
                     user_id: str | None = None, override_dir: str | None = None,
                     skip_dupe_check: bool = False, custom_subdir: str | None = None,
                     fallback_exclude_sources: set[str] | None = None,
                     fallback_allowed_sources: set[str] | None = None,
                     allow_cross_source_fallback: bool = False):
    """Process a download job.

    source_url overrides the default YouTube URL construction. Whichever source
    owns the URL decides the pipeline: direct sources (zvu4no, FreeMp3Cloud,
    JioSaavn, Monochrome) bypass yt-dlp entirely; the rest go through it.
    playlist_name + use_playlists_dir route bulk import tracks into the Playlists folder.
    override_dir, when set, is an absolute path string used as the download directory
    instead of the normal Singles/Artist layout  -  used by album downloads.
    """
    if _job_was_cancelled(job_id):
        return
    is_url_source  = bool(source_url)
    # Belt and braces behind the API's own check. If a source_url arrived that
    # belongs to none of the providers we deal with, the old code shrugged and
    # handed it to yt-dlp anyway, which would happily fetch a router admin page
    # from inside the container. Nothing legitimate lands here, so refuse. Each
    # source decides what it owns; a source that is gone owns nothing.
    #
    # YouTube results carry a webpage_url too, so ordinary YouTube jobs arrive
    # here with one set and are owned like any other; refusing those would be an
    # exciting way to break every download in the application.
    owner = sources.owner_of(source_url)
    use_youtube_cookies = youtube_cookies_apply(source_url)
    # A slskd handle has its own worker (process_slskd_download) and is never
    # something to hand to yt-dlp.
    if is_url_source and (owner is None or owner.pipeline == "slskd"):
        _update_job(
            job_id,
            status="failed",
            error="Refused: source_url does not belong to any known source",
            progress_stage=None,
            completed_at=datetime.now(timezone.utc).isoformat(),
        )
        print(f"[download] Refused unrecognised source_url for job {job_id}")
        return

    fallback_allowed_sources = _normalise_source_allowlist(fallback_allowed_sources)

    attempted_ids = set(attempted_ids or [])
    attempted_ids.add(video_id)
    job = _load_track_job(
        job_id, user_id=user_id, convert_audio=convert_audio,
        playlist_name=playlist_name, use_playlists_dir=use_playlists_dir,
        custom_subdir=custom_subdir, override_dir=override_dir,
        skip_dupe_check=skip_dupe_check,
    )
    override_dir = job.override_dir

    if not skip_dupe_check and _complete_if_existing_album_track(
        job_id, job.album, user_id=user_id
    ):
        return

    # Direct stream sources: bypass yt-dlp entirely.
    # artist/title come from the job row (set at queue time from search results).
    if owner is not None and owner.pipeline == "direct":
        with db_conn() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT title, artist FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
        artist_hint = (row["artist"] or "") if row else ""
        title_hint  = (row["title"]  or "") if row else ""
        # The hints are what some sources resolve by (Monochrome's catalogue is
        # searched by name, and a junk ISRC gets rescued by artist and title).
        direct_label = owner.id
        direct_fn = partial(owner.download, artist=artist_hint, title=title_hint)
        _process_direct_mp3_download(
            job_id, source_url, artist_hint, title_hint,
            convert_audio, playlist_name, use_playlists_dir,
            video_id=video_id, attempted_ids=attempted_ids, user_id=user_id,
            override_dir=override_dir, skip_dupe_check=skip_dupe_check,
            custom_subdir=custom_subdir,
            source_label=direct_label,
            download_fn=direct_fn,
            fallback_exclude_sources=fallback_exclude_sources,
            fallback_allowed_sources=fallback_allowed_sources,
            allow_cross_source_fallback=allow_cross_source_fallback,
            job=job,
        )
        return

    # No URL means a YouTube video ID, the one source identified by ID alone.
    source_label = owner.id if owner is not None else "youtube"
    target_url = source_url or f"https://www.youtube.com/watch?v={video_id}"
    staging = None  # set once we get as far as downloading; cleared in the finally

    try:
        if not is_url_source and not is_valid_youtube_id(video_id):
            raise Exception("Invalid YouTube video ID")

        # Defaults in case extraction fails before artist/title are assigned
        artist = None
        title = video_id
        has_cookies = False

        # Update status to downloading
        _update_job(job_id, status="downloading", progress_stage="Fetching info")

        # First, get video info for proper metadata
        base_args = _ytdlp_base_args(user_id) if use_youtube_cookies else []
        info_cmd = [
            "yt-dlp",
            *base_args,
            "--dump-json",
            "--no-warnings",
            target_url,
        ]
        has_cookies = "--cookies" in info_cmd

        info_result, info_timed_out = run_ytdlp_with_retries(
            info_cmd,
            TIMEOUT_YTDLP_INFO,
            allow_cookie_fallback=has_cookies,
            operation=f"{source_label.title()} track info lookup for {video_id}",
        )
        if info_timed_out or info_result is None or info_result.returncode != 0:
            info_stderr = info_result.stderr if info_result is not None else ""
            if use_youtube_cookies and _is_ytdlp_403(info_stderr) and has_cookies:
                _note_cookie_failure()
            reason_msg = _format_info_lookup_error(source_label, info_stderr, has_cookies)
            # Always log the raw stderr so we can diagnose vague "provider
            # rejected the request" messages without asking the user to repro.
            raw_stderr = info_stderr.strip()
            if raw_stderr:
                print(f"Job {job_id} info lookup failed ({source_label}:{video_id}): {reason_msg}\n  raw stderr: {raw_stderr[:800]}")
            else:
                print(f"Job {job_id} info lookup failed ({source_label}:{video_id}): {reason_msg} (no stderr)")
            raise Exception(reason_msg)

        info = json.loads(info_result.stdout)

        # Capture source audio format before yt-dlp converts it
        source_format_info = _extract_source_format_from_info(info) if convert_audio else None

        # Extract artist and title  -  SoundCloud uses 'uploader' for artist
        full_title = info.get("title", "Unknown")
        channel = info.get("uploader", info.get("channel", "Unknown")) if is_url_source else info.get("channel", info.get("uploader", "Unknown"))
        artist, title = extract_artist_title(full_title, channel)
        artist = job.album.get("track_artist") or artist
        title = job.album.get("track_title") or title

        # Update job with extracted info (store raw uploader for blacklist reporting)
        _update_job(job_id, title=title, artist=artist, uploader=channel)

        # Local filesystem first, then Navidrome, then Lidarr.
        _update_job(job_id, progress_stage="Checking for duplicates")
        if _complete_if_already_have(job, artist, title):
            return

        artist_dir, safe_title = _destination(job, artist, title, stem_fallback=video_id)

        # Download with best audio quality, into this job's own staging directory
        # so a concurrent download of the same track cannot trample our temp files.
        _update_job(job_id, progress_stage="Downloading audio")
        staging = _make_staging_dir(job_id, user_id=user_id)
        output_template = str(staging / f"{safe_title}.%(ext)s")
        download_cmd = _build_ytdlp_download_cmd(
            video_id, output_template, convert_audio,
            source_url=source_url,
            use_cookies=use_youtube_cookies,
            user_id=user_id,
            source_codec=source_format_info[0] if source_format_info else None,
        )
        has_cookies = "--cookies" in download_cmd

        # Retry strategy: back off on suspected bot blocks; if cookies seem to cause 403s,
        # try again without cookies once to distinguish auth problems from general rate limits.
        download_result, download_timed_out = _run_ytdlp_with_retries(
            download_cmd,
            TIMEOUT_YTDLP_DOWNLOAD,
            has_cookies
        )

        audio_file = None
        if download_timed_out:
            raise Exception("Download timed out (no progress)")

        if not download_result or download_result.returncode != 0:
            stderr = download_result.stderr if download_result else ""

            # Permission denied on temp file rename  -  clean up and retry once
            if download_result and _is_permission_error(stderr):
                cleaned = _cleanup_temp_files(staging, safe_title)
                if cleaned:
                    print(f"Retrying download after cleaning {cleaned} temp file(s)")
                    download_result, download_timed_out = _run_ytdlp_with_retries(
                        download_cmd, TIMEOUT_YTDLP_DOWNLOAD, has_cookies
                    )
                    if not download_timed_out and download_result and download_result.returncode == 0:
                        stderr = None  # Clear error  -  retry succeeded

            if stderr:
                audio_file = _recover_from_ytdlp_postprocess_failure(
                    staging, safe_title, stderr
                )

            # Nothing to salvage. If cover art was the culprit, the audio never
            # downloaded at all, so ask again without it.
            if stderr and not audio_file:
                retry_result, retry_timed_out = _retry_ytdlp_without_thumbnail(
                    download_cmd, TIMEOUT_YTDLP_DOWNLOAD, has_cookies, stderr
                )
                if retry_result and not retry_timed_out and retry_result.returncode == 0:
                    download_result = retry_result
                    stderr = None

            if stderr and not audio_file:
                error_msg = f"Download failed: {stderr}"
                if use_youtube_cookies and download_result and _is_ytdlp_403(stderr):
                    if has_cookies:
                        error_msg = "YouTube blocked this download (403). Your cookies may have expired  -  try re-exporting them in Settings."
                    else:
                        error_msg = "YouTube blocked this download (403). Add browser cookies in Settings to authenticate."
                raise Exception(error_msg)

        if not audio_file:
            audio_file = _find_downloaded_audio_or_raise(staging, safe_title)

        # Out of the sandbox and into the library. Everything downstream expects
        # the file to be sitting in its final directory.
        audio_file = _promote_from_staging(audio_file, artist_dir)

        # Integrity gate: if the file is corrupted/truncated, retry once then pivot.
        _update_job(job_id, progress_stage="Checking integrity")
        valid_audio, integrity_reason, actual_duration_secs = _validate_audio_integrity(audio_file)
        if not valid_audio:
            audio_file.unlink(missing_ok=True)
            print(
                f"Audio integrity check failed for {video_id} "
                f"(attempt {integrity_attempt}/{_AUDIO_RECHECK_MAX_ATTEMPTS}): {integrity_reason}"
            )
            if integrity_attempt < _AUDIO_RECHECK_MAX_ATTEMPTS:
                return process_download(
                    job_id,
                    video_id,
                    convert_audio,
                    source_url=source_url,
                    playlist_name=playlist_name,
                    use_playlists_dir=use_playlists_dir,
                    attempted_ids=attempted_ids,
                    integrity_attempt=integrity_attempt + 1,
                    user_id=user_id,
                    override_dir=override_dir,
                    skip_dupe_check=skip_dupe_check,
                    custom_subdir=custom_subdir,
                    fallback_exclude_sources=fallback_exclude_sources,
                    fallback_allowed_sources=fallback_allowed_sources,
                    allow_cross_source_fallback=allow_cross_source_fallback,
                )

            _note_blacklist_entry(
                source=source_label,
                reason="corrupt_audio",
                note=f"File failed integrity check after retry: {integrity_reason}",
                job_id=job_id,
                video_id=video_id,
                uploader=channel,
            )

            if (allow_cross_source_fallback
                    and len(attempted_ids) < _AUDIO_RESEARCH_MAX_ALTERNATES + 1):
                query = f"{artist} - {title}".strip(" -")
                alternate = _find_alternate_search_candidate(
                    query, attempted_ids,
                    expected_artist=artist, expected_title=title,
                    allowed_sources=fallback_allowed_sources,
                )
                if alternate:
                    alt_id = alternate.get("video_id")
                    alt_source_url = alternate.get("source_url")
                    alt_source = alternate.get("source", "youtube")
                    print(
                        f"Retrying with alternate source after corruption: "
                        f"{alt_source} {alt_id}"
                    )
                    return _continue_with_alternate(
                        job_id,
                        alternate,
                        convert_audio,
                        artist=artist, title=title,
                        playlist_name=playlist_name,
                        use_playlists_dir=use_playlists_dir,
                        attempted_ids=attempted_ids,
                        integrity_attempt=1,
                        user_id=user_id,
                        override_dir=override_dir,
                        skip_dupe_check=skip_dupe_check,
                        custom_subdir=custom_subdir,
                        fallback_exclude_sources=fallback_exclude_sources,
                        fallback_allowed_sources=fallback_allowed_sources,
                        allow_cross_source_fallback=allow_cross_source_fallback,
                    )

            raise Exception(
                f"Downloaded audio failed integrity checks and no alternate candidate succeeded: {integrity_reason}"
            )

        # In album mode with conversion off, yt-dlp often leaves .webm files, which
        # are awkward to tag. Remux to .opus/.ogg (stream copy) so tags/art can land.
        audio_file = _remux_album_webm_for_tagging(audio_file, override_dir)

        try:
            done = _finish_track(
                job, audio_file,
                artist=artist, title=title, source=source_label,
                result_id=video_id, uploader=channel,
                duration_secs=actual_duration_secs,
                source_format_info=source_format_info,
                # yt-dlp did the encode itself when conversion is on.
                encoded_upstream=True,
                stem_fallback=video_id,
            )
        except WrongRecording as wrong:
            if (allow_cross_source_fallback
                    and len(attempted_ids) < _AUDIO_RESEARCH_MAX_ALTERNATES + 1):
                query = f"{artist} - {title}".strip(" -")
                alternate = _find_alternate_search_candidate(
                    query, attempted_ids,
                    expected_artist=artist, expected_title=title,
                    allowed_sources=fallback_allowed_sources,
                )
                if alternate:
                    alt_id = alternate.get("video_id")
                    alt_source_url = alternate.get("source_url")
                    alt_source = alternate.get("source", "youtube")
                    print(f"Retrying with alternate source after duration mismatch: {alt_source} {alt_id}")
                    # Re-point the job at whoever we're actually asking now. Skip
                    # this and the finished download wears the badge and URL of
                    # the take we just threw in the bin, which makes for a card
                    # that confidently contradicts the file sitting next to it.
                    _update_job(
                        job_id,
                        source=alt_source,
                        video_id=alt_id,
                        source_url=alt_source_url,
                    )
                    return _continue_with_alternate(
                        job_id,
                        alternate,
                        convert_audio,
                        artist=artist, title=title,
                        playlist_name=playlist_name,
                        use_playlists_dir=use_playlists_dir,
                        attempted_ids=attempted_ids,
                        integrity_attempt=1,
                        user_id=user_id,
                        override_dir=override_dir,
                        skip_dupe_check=skip_dupe_check,
                        custom_subdir=custom_subdir,
                        fallback_exclude_sources=fallback_exclude_sources,
                        fallback_allowed_sources=fallback_allowed_sources,
                        allow_cross_source_fallback=allow_cross_source_fallback,
                    )
            raise Exception(str(wrong))
        except UnwantedVersion as unwanted:
            _fail_job(job_id, str(unwanted), final_path=unwanted.path)
            return

        _complete_single_job(job, done, source_label)

    except Exception as e:
        print(f"Download job failed ({job_id}, source={source_label}, id={video_id}): {e}")

        # Cross-source fallback: if YouTube/SoundCloud face-planted and we have a
        # usable artist/title, hand off to another enabled source rather than failing
        # outright. Same gate and exclusion logic as the direct-source path; only fires
        # when the user has the setting on and we genuinely know what we were after.
        usable_query = bool(artist) and bool(title) and title != video_id
        if (allow_cross_source_fallback
                and usable_query
                and len(attempted_ids) < _AUDIO_RESEARCH_MAX_ALTERNATES + 1
                and get_setting_bool("source_offline_fallback", True, user_id=user_id)):
            excluded = set(fallback_exclude_sources or set())
            excluded.add(source_label)
            query = f"{artist} - {title}".strip(" -")
            alternate = _find_alternate_search_candidate(
                query, attempted_ids,
                exclude_sources=excluded or None,
                expected_artist=artist, expected_title=title,
                allowed_sources=fallback_allowed_sources,
            )
            if alternate:
                alt_id = (alternate.get("video_id") or "").strip()
                alt_source = alternate.get("source", "youtube")
                alt_source_url = alternate.get("source_url")
                if alt_id:
                    print(
                        f"{source_label} fallback: {e}; trying alternate source "
                        f"{alt_source} {alt_id}"
                    )
                    _update_job(
                        job_id,
                        source=alt_source,
                        video_id=alt_id,
                        source_url=alt_source_url,
                        error=f"{source_label} failed. Trying alternate source: {alt_source} {alt_id}",
                    )
                    return _continue_with_alternate(
                        job_id,
                        alternate,
                        convert_audio,
                        artist=artist, title=title,
                        playlist_name=playlist_name,
                        use_playlists_dir=use_playlists_dir,
                        attempted_ids=attempted_ids,
                        integrity_attempt=1,
                        user_id=user_id,
                        override_dir=override_dir,
                        skip_dupe_check=skip_dupe_check,
                        custom_subdir=custom_subdir,
                        fallback_exclude_sources=excluded,
                        fallback_allowed_sources=fallback_allowed_sources,
                        allow_cross_source_fallback=allow_cross_source_fallback,
                    )

        _update_job(job_id, status="failed", error=str(e), progress_stage=None, completed_at=datetime.now(timezone.utc).isoformat())

        # Send notification for failure
        send_notification(
            notification_type="error",
            title=title,
            artist=artist,
            source=source_label,
            status="failed",
            error=str(e),
            user_id=user_id,
        )

    finally:
        # Whatever happened, this job's sandbox goes. A half-downloaded track
        # helps nobody, and leaving it would defeat the point of the isolation.
        _clear_staging_dir(staging)
