"""
MusicGrabber - Direct source worker

For sources that hand over audio bytes themselves (Monochrome, JioSaavn,
zvu4no, FreeMp3Cloud): fetch, check, fall back across sources, finish.
"""

from datetime import datetime, timezone

from core.notifications import send_notification
from core.settings import get_setting_bool
from downloads.audio import probe_audio_quality
from downloads.checks import (
    _AUDIO_RECHECK_MAX_ATTEMPTS, _note_blacklist_entry, _validate_audio_integrity,
)
from downloads.fallback import (
    _AUDIO_RESEARCH_MAX_ALTERNATES, _continue_with_alternate, _find_alternate_search_candidate,
    _maybe_mark_source_unhealthy,
)
from downloads.finish import (
    TrackJob, UnwantedVersion, WrongRecording, _complete_if_already_have, _complete_single_job,
    _destination, _fail_job, _finish_track, _load_track_job,
)
from downloads.jobs import _job_was_cancelled, _update_job
from downloads.staging import _clear_staging_dir, _make_staging_dir
import sources


def _process_direct_mp3_download(job_id: str, download_url: str, artist_hint: str, title_hint: str,
                                 convert_audio: bool = True,
                                 playlist_name: str = None, use_playlists_dir: bool = False,
                                 video_id: str = "", attempted_ids: set[str] | None = None,
                                 user_id: str | None = None, override_dir: str | None = None,
                                 skip_dupe_check: bool = False,
                                 custom_subdir: str | None = None,
                                 source_label: str = "",
                                 download_fn=None,
                                 fallback_exclude_sources: set[str] | None = None,
                                 fallback_allowed_sources: set[str] | None = None,
                                 allow_cross_source_fallback: bool = False,
                                 job: TrackJob | None = None):
    """The direct pipeline: the source's own download() puts the bytes on disk.

    The download_url is captured at search time. artist_hint and title_hint come
    from the search result and are good enough for duplicate detection and
    filename generation; MusicBrainz will tidy up anything dubious afterwards.
    What is this worker's own: one download attempt and its integrity retry,
    and the cross-source alternate when the source or its bytes let us down.
    Everything after the bytes land is _finish_track's.
    """
    if _job_was_cancelled(job_id):
        return
    registered = sources.get(source_label)
    job = job or _load_track_job(
        job_id, user_id=user_id, convert_audio=convert_audio,
        playlist_name=playlist_name, use_playlists_dir=use_playlists_dir,
        custom_subdir=custom_subdir, override_dir=override_dir,
        skip_dupe_check=skip_dupe_check,
    )
    artist = artist_hint or "Unknown"
    title = job.album.get("track_title") or title_hint or "Unknown"
    attempted_ids = set(attempted_ids or [])
    if video_id:
        attempted_ids.add(video_id)

    def _try_alternate_candidate(reason: str, exclude_source: str | None = None) -> bool:
        """Search for an untried candidate and continue the same job with it.

        `exclude_source` drops a whole platform from the running, used when that
        source is offline rather than just serving one bad track.
        """
        if not allow_cross_source_fallback:
            return False
        if len(attempted_ids) >= _AUDIO_RESEARCH_MAX_ALTERNATES + 1:
            return False

        # Carry forward every source we've already written off as offline so the
        # chain doesn't hop back onto a dead platform via its #2/#3 results.
        excluded = set(fallback_exclude_sources or set())
        if exclude_source:
            excluded.add(exclude_source)

        query = f"{artist} - {title}".strip(" -")
        alternate = _find_alternate_search_candidate(
            query, attempted_ids,
            exclude_sources=excluded or None,
            expected_artist=artist, expected_title=title,
            allowed_sources=fallback_allowed_sources,
        )
        if not alternate:
            return False

        alt_id = (alternate.get("video_id") or "").strip()
        if not alt_id:
            return False

        alt_source = alternate.get("source", "youtube")
        alt_source_url = alternate.get("source_url")
        print(
            f"{source_label} fallback: {reason}; trying alternate source "
            f"{alt_source} {alt_id}"
        )
        _update_job(
            job_id,
            source=alt_source,
            video_id=alt_id,
            source_url=alt_source_url,
            error=f"{reason} Trying alternate source: {alt_source} {alt_id}",
        )
        _continue_with_alternate(
            job_id,
            alternate,
            convert_audio,
            artist=artist, title=title,
            playlist_name=playlist_name,
            use_playlists_dir=use_playlists_dir,
            attempted_ids=attempted_ids,
            integrity_attempt=1,
            user_id=user_id,
            override_dir=job.override_dir,
            skip_dupe_check=skip_dupe_check,
            custom_subdir=custom_subdir,
            fallback_exclude_sources=excluded,
            fallback_allowed_sources=fallback_allowed_sources,
            allow_cross_source_fallback=allow_cross_source_fallback,
        )
        return True

    staging = None  # set once we get as far as downloading; cleared in the finally

    try:
        _update_job(job_id, status="downloading", title=title, artist=artist, uploader=artist, progress_stage="Checking for duplicates")
        if _complete_if_already_have(job, artist, title):
            return

        _folder, safe_title = _destination(job, artist, title, stem_fallback=job_id)

        # Direct sources mostly serve MP3, but each says what it actually serves,
        # so keep the staging suffix honest when the user keeps the source format.
        # The bytes go to this job's own staging folder, never to the library path
        # itself, where a dropped stream would have truncated whatever was there.
        _update_job(job_id, progress_stage="Downloading audio")
        source_ext = registered.download_ext if registered else ".mp3"
        staging = _make_staging_dir(job_id, user_id=user_id)
        source_path = staging / f"{safe_title}{source_ext}"

        integrity_reason = ""
        actual_duration_secs = 0.0
        download_failed_reason = ""
        for attempt in range(1, _AUDIO_RECHECK_MAX_ATTEMPTS + 1):
            try:
                download_fn(download_url, source_path)
            except Exception as dl_exc:
                # Source itself blew up (e.g. Monochrome has nothing under this ISRC).
                # Don't keep retrying the same dead source; bail out and let the alternate-candidate
                # path try YouTube / Soulseek / friends. Belt and braces: nuke any partial file too.
                source_path.unlink(missing_ok=True)
                download_failed_reason = f"{source_label} source unavailable: {dl_exc}"
                _maybe_mark_source_unhealthy(source_label, dl_exc)
                print(download_failed_reason)
                break
            valid_audio, integrity_reason, actual_duration_secs = _validate_audio_integrity(source_path)
            if valid_audio:
                break
            source_path.unlink(missing_ok=True)
            print(
                f"{source_label} integrity check failed for '{artist} - {title}' "
                f"(attempt {attempt}/{_AUDIO_RECHECK_MAX_ATTEMPTS}): {integrity_reason}"
            )
        else:
            _note_blacklist_entry(
                source=source_label,
                reason="corrupt_audio",
                note=f"{source_label} integrity failure: {integrity_reason}",
                job_id=job_id,
                video_id=video_id or None,
                uploader=artist,
            )
            if _try_alternate_candidate(f"{source_label} integrity failure: {integrity_reason}"):
                return
            raise Exception(f"{source_label} download failed integrity checks: {integrity_reason}")

        # Source said "no" before we ever got bytes. Hand off to the alternate-candidate
        # machinery so YouTube/Soulseek can have a go, excluding the dead source so we
        # don't just pick another result from it. Gated on the cross-source fallback
        # setting; off means the job fails loudly on this source.
        if download_failed_reason:
            if get_setting_bool("source_offline_fallback", True, user_id=user_id):
                if _try_alternate_candidate(download_failed_reason, exclude_source=source_label):
                    return
            raise Exception(download_failed_reason)

        # Capture the downloaded stream before conversion. Probing the output later
        # cannot tell us that (for example) Opus 320 originated as MP3 128.
        source_format_info = None
        if convert_audio:
            raw_quality, raw_bitrate = probe_audio_quality(source_path)
            raw_codec = raw_quality.split()[0] if raw_quality else source_ext.lstrip(".").upper()
            source_format_info = (raw_codec, raw_bitrate)

        try:
            done = _finish_track(
                job, source_path,
                artist=artist, title=title, source=source_label,
                result_id=video_id or None, uploader=artist,
                duration_secs=actual_duration_secs,
                source_format_info=source_format_info,
                isrc=registered.isrc_of(download_url) if registered and registered.isrc_of else "",
                # Direct MP3 sites tag their files with all sorts; "Singles" beats a watermark.
                fallback_album="Singles",
                stem_fallback=job_id,
            )
        except WrongRecording as wrong:
            if _try_alternate_candidate(str(wrong)):
                return
            raise
        except UnwantedVersion as unwanted:
            _fail_job(job_id, str(unwanted), final_path=unwanted.path)
            return

        if _complete_single_job(job, done, source_label):
            print(f"{source_label}: Downloaded {done.artist} - {done.title}")

    except Exception as e:
        print(f"{source_label} download failed: {e}")
        _update_job(job_id, status="failed", error=str(e), progress_stage=None, completed_at=datetime.now(timezone.utc).isoformat())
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
        # Whatever happened, this job's sandbox goes.
        _clear_staging_dir(staging)
