"""
MusicGrabber - Direct source worker

For sources that hand over audio bytes themselves (Monochrome, JioSaavn,
zvu4no, Zarz, Amazon): fetch, check, fall back across sources, finish.
"""

from datetime import datetime, timezone
from pathlib import Path

from core.notifications import send_notification
from core.settings import get_setting_bool
from downloads.artist_gate import SourceClaim
from downloads.audio import probe_audio_quality
from downloads.checks import (
    _AUDIO_RECHECK_MAX_ATTEMPTS, _note_blacklist_entry, _validate_audio_integrity,
)
from downloads.fallback import (
    FallbackPolicy, _maybe_mark_source_unhealthy, _try_alternate_candidate, _try_other_route,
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
    artist, title = job.names(artist_hint or "Unknown", title_hint or "Unknown")
    policy = FallbackPolicy(
        attempted_ids=attempted_ids, exclude_sources=fallback_exclude_sources,
        allowed_sources=fallback_allowed_sources, allow_cross_source=allow_cross_source_fallback,
    )
    if video_id:
        policy.attempted_ids.add(video_id)

    def _try_alternate(reason: str, exclude_source: str | None = None) -> bool:
        return _try_alternate_candidate(
            job, policy, artist=artist, title=title, source_label=source_label,
            reason=reason, exclude_source=exclude_source,
        )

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
        if registered and registered.download_ext_of:
            source_ext = registered.download_ext_of(download_url)
        else:
            source_ext = registered.download_ext if registered else ".mp3"
        staging = _make_staging_dir(job_id, user_id=user_id)
        source_path = staging / f"{safe_title}{source_ext}"

        integrity_reason = ""
        actual_duration_secs = 0.0
        download_failed_reason = ""
        for attempt in range(1, _AUDIO_RECHECK_MAX_ATTEMPTS + 1):
            try:
                actual_path = download_fn(download_url, source_path)
                if isinstance(actual_path, Path):
                    source_path = actual_path
                    source_ext = source_path.suffix
            except Exception as dl_exc:
                # Source itself blew up (e.g. Monochrome has nothing under this ISRC).
                # Don't keep retrying the same dead source; bail out and let the alternate-candidate
                # path try YouTube / Soulseek / friends. Belt and braces: nuke any partial file too.
                source_path.unlink(missing_ok=True)
                # A source that can say why in plain English (a rate limit, say)
                # gets to say it to the Queue as it is.
                technical = f"{source_label} source unavailable: {dl_exc}"
                download_failed_reason = getattr(dl_exc, "plain", "") or technical
                _maybe_mark_source_unhealthy(source_label, dl_exc)
                print(technical)
                break
            valid_audio, integrity_reason, actual_duration_secs = _validate_audio_integrity(
                source_path, mb_title=job.mb_title,
            )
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
            if _try_alternate(f"{source_label} integrity failure: {integrity_reason}"):
                return
            raise Exception(f"{source_label} download failed integrity checks: {integrity_reason}")

        # Source said "no" before we ever got bytes. Hand off to the alternate-candidate
        # machinery so YouTube/Soulseek can have a go, excluding the dead source so we
        # don't just pick another result from it. Gated on the cross-source fallback
        # setting; off means the job fails loudly on this source.
        if download_failed_reason:
            if get_setting_bool("source_offline_fallback", True, user_id=user_id):
                if _try_other_route(job, policy, source_id=source_label, handle=download_url, artist=artist,
                                    title=title, reason=download_failed_reason):
                    return
                if _try_alternate(download_failed_reason, exclude_source=source_label):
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
                source_tags=registered.tags_of(video_id) if registered and registered.tags_of and video_id else None,
                stem_fallback=job_id,
                source_url=download_url,
                claim=SourceClaim(uploader=artist_hint, title=f"{artist_hint} - {title_hint}".strip(" -")),
            )
        except WrongRecording as wrong:
            if _try_alternate(str(wrong)):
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
