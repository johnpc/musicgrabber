"""
MusicGrabber - YouTube playlist worker

Downloads a whole YouTube playlist in one yt-dlp run, then finishes each track.
"""

import json
from datetime import datetime, timezone
from pathlib import Path

from core.constants import (
    MUSIC_DIR, TIMEOUT_YTDLP_INFO, TIMEOUT_YTDLP_DOWNLOAD, TIMEOUT_YTDLP_PLAYLIST,
)
from core.notifications import send_notification
from core.settings import get_setting, get_singles_dir, get_download_dir, get_playlists_dir
from core.utils import (
    sanitize_playlist_name, extract_artist_title, check_duplicate, set_file_permissions,
)
from downloads.checks import (
    _find_downloaded_audio_or_raise, _note_blacklist_entry, _validate_audio_integrity,
)
from downloads.finish import TrackJob, UnwantedVersion, WrongRecording, _finish_track
from downloads.jobs import _job_was_cancelled, _local_final_path, _update_job
from downloads.m3u import _m3u_entry
from downloads.media_servers import (
    _copy_to_auto_import, trigger_jellyfin_scan, trigger_navidrome_scan, trigger_plex_scan,
)
from downloads.naming import _output_stem, _playlist_album_tags, _playlist_stem
from downloads.staging import (
    _cleanup_temp_files, _clear_staging_dir, _make_staging_dir, _promote_from_staging,
)
from downloads.ytdlp_command import (
    _build_ytdlp_download_cmd, _extract_source_format_from_info, _is_permission_error,
    _recover_from_ytdlp_postprocess_failure, _retry_ytdlp_without_thumbnail,
    _run_ytdlp_with_retries, _summarise_ytdlp_stderr,
)
from toolkit.ytdlp import (
    _ytdlp_base_args, is_personalised_youtube_playlist, resolve_cookie_file,
    run_ytdlp_with_retries,
)


def process_playlist_download(job_id: str, playlist_id: str, playlist_name: str, convert_audio: bool = True, use_playlists_dir: bool = True, user_id: str | None = None):
    """Process a playlist download job.

    When use_playlists_dir is True and playlists_subdir is configured, tracks are saved to
    Playlists/PlaylistName/ with 'Artist - Title' naming. Otherwise falls back to Singles.
    """
    try:
        if _job_was_cancelled(job_id):
            return
        _update_job(job_id, status="downloading")

        # Get playlist information and extract all video IDs.
        # Personalised playlists are account-scoped: enumerating one without the
        # owner's cookies returns a perfectly plausible list of the wrong songs,
        # so we insist on cookies and refuse to fall back (issue #95).
        personalised = is_personalised_youtube_playlist("", playlist_id)
        if personalised and not resolve_cookie_file(user_id, allow_global_fallback=False):
            raise Exception(
                "This personalised YouTube Music playlist needs your YouTube cookies "
                "to enumerate. Add them in Settings and try again."
            )
        host = "music.youtube.com" if personalised else "www.youtube.com"
        info_cmd = [
            "yt-dlp",
            *_ytdlp_base_args(user_id, require_cookies=personalised),
            "--dump-json",
            "--flat-playlist",
            "--no-warnings",
            f"https://{host}/playlist?list={playlist_id}"
        ]

        info_result, info_timed_out = run_ytdlp_with_retries(
            info_cmd,
            TIMEOUT_YTDLP_PLAYLIST,
            allow_cookie_fallback=not personalised,
            operation=f"Playlist metadata lookup for {playlist_id}",
        )
        if info_timed_out or info_result is None or info_result.returncode != 0:
            stderr = info_result.stderr if info_result is not None else ""
            raise Exception(f"Failed to get playlist info: {_summarise_ytdlp_stderr(stderr)}")

        # Parse all videos from playlist
        videos = []
        for line in info_result.stdout.strip().split('\n'):
            if not line:
                continue
            try:
                data = json.loads(line)
                if data.get("id"):
                    videos.append({
                        "id": data["id"],
                        "title": data.get("title", "Unknown"),
                        "channel": data.get("channel", data.get("uploader", "Unknown"))
                    })
            except json.JSONDecodeError:
                continue

        if not videos:
            raise Exception("No videos found in playlist")

        _update_job(job_id, total_tracks=len(videos))

        # Resolve the download directory for this playlist
        playlists_dir = get_playlists_dir(user_id=user_id) if use_playlists_dir else None
        safe_playlist = sanitize_playlist_name(playlist_name, playlist_id)
        pl_album, pl_album_artist, pl_compilation = _playlist_album_tags(
            playlist_name, bool(playlists_dir), user_id
        )
        if playlists_dir:
            playlist_track_dir = playlists_dir / safe_playlist
            playlist_track_dir.mkdir(parents=True, exist_ok=True)

        # Download each video in the playlist
        downloaded_files = []
        completed_tracks = 0
        failed_tracks = 0
        skipped_tracks = 0
        has_cookies = False

        for video in videos:
            track_label = video.get("title", "Unknown")
            try:
                video_id = video["id"]

                # Get detailed video info
                detail_cmd = [
                    "yt-dlp",
                    *_ytdlp_base_args(user_id),
                    "--dump-json",
                    "--no-warnings",
                    f"https://www.youtube.com/watch?v={video_id}"
                ]
                has_cookies = "--cookies" in detail_cmd

                detail_result, detail_timed_out = run_ytdlp_with_retries(
                    detail_cmd,
                    TIMEOUT_YTDLP_INFO,
                    operation=f"Playlist track info lookup for {video_id}",
                )
                if detail_timed_out or detail_result is None or detail_result.returncode != 0:
                    stderr = detail_result.stderr if detail_result is not None else ""
                    print(
                        f"Playlist track info lookup failed ({video_id}): "
                        f"{_summarise_ytdlp_stderr(stderr)}"
                    )
                    failed_tracks += 1
                    continue

                info = json.loads(detail_result.stdout)
                full_title = info.get("title", "Unknown")
                channel = info.get("channel", info.get("uploader", "Unknown"))
                artist, title = extract_artist_title(full_title, channel)

                # Check for duplicates  -  still add to M3U even if we're not downloading
                existing_file = check_duplicate(artist, title, user_id=user_id)
                if existing_file:
                    skipped_tracks += 1
                    # Point at the copy we actually have, wherever it lives. This
                    # used to guess it was in the playlist folder, and in Singles
                    # mode fell over on anything filed under Albums.
                    m3u_dir = playlists_dir or get_singles_dir(user_id=user_id)
                    downloaded_files.append(_m3u_entry(existing_file, m3u_dir, user_id=user_id))
                    continue

                # Create download directory
                if playlists_dir:
                    artist_dir = playlist_track_dir
                    safe_title = _playlist_stem(artist, title, video_id)
                else:
                    artist_dir = get_download_dir(artist, user_id=user_id)
                    artist_dir.mkdir(parents=True, exist_ok=True)
                    safe_title = _output_stem(artist, title, video_id, user_id=user_id)
                # Own staging directory per track, so two playlists grabbing the
                # same song at once don't fight over each other's temp files.
                staging = _make_staging_dir(f"{job_id}-{video_id}", user_id=user_id)
                output_template = str(staging / f"{safe_title}.%(ext)s")
                source_codec = _extract_source_format_from_info(info)[0] if convert_audio else None
                download_cmd = _build_ytdlp_download_cmd(
                    video_id, output_template, convert_audio, user_id=user_id, source_codec=source_codec,
                )
                has_cookies = "--cookies" in download_cmd

                download_result, download_timed_out = _run_ytdlp_with_retries(
                    download_cmd,
                    TIMEOUT_YTDLP_DOWNLOAD,
                    has_cookies
                )

                audio_file = None
                if download_timed_out or not download_result or download_result.returncode != 0:
                    # Permission denied on temp file rename  -  clean up and retry once
                    stderr = download_result.stderr if download_result else ""
                    if not download_timed_out and download_result and _is_permission_error(stderr):
                        cleaned = _cleanup_temp_files(staging, safe_title)
                        if cleaned:
                            print(f"Retrying playlist track after cleaning {cleaned} temp file(s)")
                            download_result, download_timed_out = _run_ytdlp_with_retries(
                                download_cmd, TIMEOUT_YTDLP_DOWNLOAD, has_cookies
                            )
                            if not download_timed_out and download_result:
                                stderr = download_result.stderr

                    if download_timed_out or not download_result or download_result.returncode != 0:
                        stderr = download_result.stderr if download_result else ""
                        if not download_timed_out and download_result:
                            audio_file = _recover_from_ytdlp_postprocess_failure(
                                staging, safe_title, stderr
                            )
                            # Cover art can kill the download before any audio
                            # lands, leaving nothing to salvage. Try again without it.
                            if not audio_file:
                                retry_result, retry_timed_out = _retry_ytdlp_without_thumbnail(
                                    download_cmd, TIMEOUT_YTDLP_DOWNLOAD, has_cookies, stderr
                                )
                                if retry_result and not retry_timed_out and retry_result.returncode == 0:
                                    download_result = retry_result
                    if download_timed_out or not download_result or (download_result.returncode != 0 and not audio_file):
                        _clear_staging_dir(staging)
                        failed_tracks += 1
                        continue

                if not audio_file:
                    try:
                        audio_file = _find_downloaded_audio_or_raise(staging, safe_title)
                    except Exception as e:
                        print(f"Playlist track output lookup failed: {e}")
                        _clear_staging_dir(staging)
                        failed_tracks += 1
                        continue

                # Out of the sandbox and into the library before anything downstream
                # goes looking for it.
                audio_file = _promote_from_staging(audio_file, artist_dir)
                _clear_staging_dir(staging)

                valid_audio, integrity_reason, actual_duration_secs = _validate_audio_integrity(audio_file)
                if not valid_audio:
                    audio_file.unlink(missing_ok=True)
                    print(
                        f"Playlist track integrity failed for {video_id}, retrying once: {integrity_reason}"
                    )
                    # The retry gets a fresh staging directory and is promoted out of
                    # it like the first attempt. It used to download into the staging
                    # directory just deleted above and then look for the result in
                    # the library, so a corrupt playlist track could never recover.
                    staging = _make_staging_dir(f"{job_id}-{video_id}", user_id=user_id)
                    download_result, download_timed_out = _run_ytdlp_with_retries(
                        download_cmd,
                        TIMEOUT_YTDLP_DOWNLOAD,
                        has_cookies
                    )
                    try:
                        if download_timed_out or not download_result or download_result.returncode != 0:
                            raise Exception("retry download failed")
                        audio_file = _promote_from_staging(
                            _find_downloaded_audio_or_raise(staging, safe_title), artist_dir
                        )
                    except Exception:
                        failed_tracks += 1
                        continue
                    finally:
                        _clear_staging_dir(staging)
                    valid_audio, integrity_reason, actual_duration_secs = _validate_audio_integrity(audio_file)
                    if not valid_audio:
                        audio_file.unlink(missing_ok=True)
                        _note_blacklist_entry(
                            source="youtube",
                            reason="corrupt_audio",
                            note=f"Playlist track {video_id} failed integrity checks: {integrity_reason}",
                            job_id=job_id,
                            video_id=video_id,
                            uploader=channel,
                        )
                        failed_tracks += 1
                        continue

                track_job = TrackJob(
                    job_id=job_id, user_id=user_id, convert_audio=convert_audio,
                    playlist_name=playlist_name, use_playlists_dir=use_playlists_dir,
                    playlists_dir=playlists_dir, pl_album=pl_album,
                    pl_album_artist=pl_album_artist, pl_compilation=pl_compilation,
                    # One job row stands for the whole playlist.
                    reports_progress=False,
                )
                try:
                    done = _finish_track(
                        track_job, audio_file,
                        artist=artist, title=title, source="youtube",
                        result_id=video_id, uploader=channel,
                        duration_secs=actual_duration_secs,
                        source_format_info=_extract_source_format_from_info(info) if convert_audio else None,
                        encoded_upstream=True,
                        stem_fallback=video_id,
                    )
                except (WrongRecording, UnwantedVersion) as rejected:
                    print(f"Playlist track rejected: {track_label} - {rejected}")
                    failed_tracks += 1
                    continue

                _copy_to_auto_import(done.path, user_id=user_id)

                m3u_dir = playlists_dir or get_singles_dir(user_id=user_id)
                downloaded_files.append(_m3u_entry(done.path, m3u_dir, user_id=user_id))
                completed_tracks += 1

            except Exception as track_error:
                # Track this individual failure and continue
                print(f"Playlist track failed: {track_label} - {track_error}")
                failed_tracks += 1
            finally:
                _update_job(
                    job_id,
                    completed_tracks=completed_tracks,
                    failed_tracks=failed_tracks,
                    skipped_tracks=skipped_tracks
                )

        # Generate M3U playlist file
        if downloaded_files:
            if playlists_dir:
                m3u_path = playlists_dir / f"{safe_playlist}.m3u"
            else:
                m3u_path = get_singles_dir(user_id=user_id) / f"{safe_playlist}.m3u"
            with open(m3u_path, 'w', encoding='utf-8') as f:
                f.write("#EXTM3U\n")
                for file_path in downloaded_files:
                    f.write(f"{file_path}\n")
            set_file_permissions(m3u_path)

            configured_music_dir = Path(get_setting("music_dir", str(MUSIC_DIR), user_id=user_id))
            try:
                m3u_rel = str(m3u_path.relative_to(configured_music_dir))
            except ValueError:
                m3u_rel = str(m3u_path)
            _update_job(job_id, m3u_path=m3u_rel)

        # Trigger library rescans if configured
        trigger_navidrome_scan(user_id=user_id)
        trigger_jellyfin_scan(user_id=user_id)
        trigger_plex_scan(user_id=user_id)

        # Update job status based on results
        final_status = "completed"
        error_message = None

        if failed_tracks:
            final_status = "completed_with_errors"
            error_message = f"{failed_tracks} track(s) failed"
            if skipped_tracks:
                error_message += f", {skipped_tracks} skipped (duplicates)"

        if final_status == "completed":
            error_message = None

        _update_job(
            job_id,
            status=final_status,
            error=error_message,
            final_path=_local_final_path(m3u_path) if downloaded_files else None,
            completed_at=datetime.now(timezone.utc).isoformat()
        )

        # Send notification for playlist
        send_notification(
            notification_type="playlist",
            title=playlist_name,
            playlist_name=playlist_name,
            source="youtube",
            status=final_status,
            error=error_message,
            track_count=len(videos),
            failed_count=failed_tracks,
            skipped_count=skipped_tracks,
            user_id=user_id,
        )

    except Exception as e:
        print(f"Playlist download job failed ({job_id}, playlist={playlist_name}): {e}")
        _update_job(job_id, status="failed", error=str(e), completed_at=datetime.now(timezone.utc).isoformat())

        # Send notification for playlist failure
        send_notification(
            notification_type="error",
            title=playlist_name,
            playlist_name=playlist_name,
            source="youtube",
            status="failed",
            error=str(e),
            user_id=user_id,
        )
