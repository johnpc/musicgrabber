"""
MusicGrabber - Soulseek worker

Queues the file with slskd, waits for the peer, retries other peers when the
transfer or the audio is bad, then hands the file to the shared finish.
"""

import re
from datetime import datetime, timezone
from pathlib import Path

from core.constants import SLSKD_MAX_RETRIES, TIMEOUT_SLSKD_SEARCH
from core.notifications import send_notification
from downloads.artist_gate import SourceClaim
from downloads.audio import probe_audio_quality
from downloads.checks import _note_blacklist_entry, _validate_audio_integrity
from downloads.finish import (
    UnwantedVersion, _complete_if_already_have, _complete_if_existing_album_track,
    _complete_single_job, _destination, _fail_job, _finish_track, _load_track_job,
)
from downloads.jobs import _job_was_cancelled, _update_job, _wait_for_library
from downloads.staging import _clear_staging_dir, _make_staging_dir
from metadata.tags import read_artist_title
from toolkit.slskd import (
    SlskdDownloadStopped, download_from_slskd, extract_track_info_from_path, search_slskd,
    should_retry_slskd_error,
)


def _prefer_slskd_embedded_artist(file_path: Path, fallback_artist: str) -> str:
    """Prefer a downloaded Soulseek file's ARTIST tag over a path guess.

    Soulseek paths commonly begin with library roots (``Music (FLAC)``),
    completed-download folders, language-specific variants such as ``Musique``,
    or single-letter buckets.  Those are useful addresses but terrible artist
    credits.  Once the file is local, its embedded tag is the best source we
    have short of a successful fingerprint lookup.  Blank and explicit
    ``Unknown Artist`` tags are not improvements, so they retain the fallback.
    """
    embedded_artist, _embedded_title = read_artist_title(file_path)
    if not embedded_artist:
        return fallback_artist

    # Tags come from an untrusted remote file. Remove controls and collapse
    # whitespace before the value reaches a filesystem path or an API query.
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", str(embedded_artist))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned or cleaned.casefold() in {"unknown", "unknown artist"}:
        return fallback_artist
    return cleaned



def process_slskd_download(job_id: str, username: str, filename: str, artist: str, title: str, convert_audio: bool = True, user_id: str | None = None, override_dir: str | None = None, playlist_name: str = None, use_playlists_dir: bool = False, custom_subdir: str | None = None, slskd_size: int | None = None, skip_dupe_check: bool = False):
    """The slskd pipeline: queue the file with a peer, wait, collect it.

    What is this worker's own: working out the artist from a peer's path and
    then the file's own tags, retrying across peers with a fresh search, and
    staging the untrusted bytes away from the library. They stay there, for the
    whole of _finish_track, until it places the finished file.
    """
    if not _wait_for_library(job_id) or _job_was_cancelled(job_id):
        return
    staging = None
    job = _load_track_job(
        job_id, user_id=user_id, convert_audio=convert_audio,
        playlist_name=playlist_name, use_playlists_dir=use_playlists_dir,
        custom_subdir=custom_subdir, override_dir=override_dir,
        skip_dupe_check=skip_dupe_check,
    )
    if not skip_dupe_check and _complete_if_existing_album_track(
        job_id, job.album, user_id=user_id
    ):
        return

    try:
        _update_job(job_id, status="downloading", progress_stage="Fetching info")

        # If artist/title not provided, extract from filename
        if not artist or not title:
            artist, title = extract_track_info_from_path(filename)
        # Belt and braces: an artist that is simply the name of the peer sharing
        # the file is not an artist, it is an accident. The API used to hand the
        # username over as the artist, so retries of older jobs (and anything
        # else that gets this wrong) would otherwise still tag Paramore's back
        # catalogue as being by "2jqll9htuy62asp1wu" and file it accordingly.
        if artist and username and artist.strip().casefold() == username.strip().casefold():
            from_path, _title = extract_track_info_from_path(filename)
            if from_path and from_path != "Unknown":
                print(f"slskd: ignoring uploader name as artist, using '{from_path}' from the path")
                artist = from_path
        path_artist, path_title = artist, title
        artist, title = job.names(artist, title)

        # Update job with extracted info (store slskd peer as uploader for blacklist)
        _update_job(job_id, title=title, artist=artist, uploader=username)

        # Watched playlists and bulk imports already know the intended artist and
        # title. Check them before asking a Soulseek peer for any bytes.
        _update_job(job_id, progress_stage="Checking for duplicates")
        if _complete_if_already_have(job, artist, title):
            return

        # Keep the untrusted acquisition outside the library until integrity and
        # embedded metadata have been checked. This also prevents two jobs with
        # the same remote filename from trampling each other.
        staging = _make_staging_dir(job_id, user_id=user_id)

        # Download from slskd with retries on common queue/abort failures
        _update_job(job_id, progress_stage="Downloading audio")
        downloaded_file = None
        raw_duration_secs = 0.0
        attempts = 0
        tried_candidates = set()
        candidate_queue = [(username, filename, slskd_size)]
        last_error = None

        # Jobs created before MusicGrabber stored Soulseek sizes cannot be
        # retried safely as-is: slskd treats a missing size as 0 and aborts
        # when the remote peer reports the real byte count.
        if not slskd_size:
            retry_query = f"{artist} {title}".strip()
            retry_results = search_slskd(retry_query, timeout_secs=max(TIMEOUT_SLSKD_SEARCH, 30)) if retry_query else []
            refreshed_candidates = []
            target_norm = filename.replace("\\", "/").strip()
            for r in retry_results:
                cand_username = r.get("slskd_username", "")
                cand_filename = r.get("slskd_filename", "")
                cand_size = r.get("slskd_size") or r.get("size")
                if not (cand_username and cand_filename and cand_size):
                    continue
                cand_norm = cand_filename.replace("\\", "/").strip()
                if cand_username == username and cand_norm == target_norm:
                    refreshed_candidates.insert(0, (cand_username, cand_filename, cand_size))
                else:
                    refreshed_candidates.append((cand_username, cand_filename, cand_size))
            if refreshed_candidates:
                candidate_queue = refreshed_candidates

        while candidate_queue:
            cand_username, cand_filename, cand_size = candidate_queue.pop(0)
            candidate_key = (cand_username, cand_filename)
            if candidate_key in tried_candidates:
                continue
            tried_candidates.add(candidate_key)

            try:
                downloaded_file = download_from_slskd(
                    cand_username, cand_filename, staging, size=cand_size,
                    should_stop=lambda: _job_was_cancelled(job_id),
                )
                if not downloaded_file or not downloaded_file.exists():
                    raise Exception("Download completed but file not found")

                # Validate raw Soulseek payload before spending time tagging/conversion.
                valid_raw, raw_reason, raw_duration_secs = _validate_audio_integrity(
                    downloaded_file, mb_title=job.mb_title,
                )
                if not valid_raw:
                    downloaded_file.unlink(missing_ok=True)
                    _note_blacklist_entry(
                        source="soulseek",
                        reason="corrupt_audio",
                        note=f"Rejected candidate '{cand_filename}' from {cand_username}: {raw_reason}",
                        job_id=job_id,
                        uploader=cand_username,
                    )
                    raise Exception(f"Invalid downloaded audio from {cand_username}: {raw_reason}")
                _update_job(job_id, slskd_username=cand_username, slskd_filename=cand_filename, slskd_size=cand_size)
                break
            except SlskdDownloadStopped:
                raise
            except Exception as e:
                last_error = str(e)
                print(f"slskd download attempt failed: {last_error}")
                if attempts >= SLSKD_MAX_RETRIES or not should_retry_slskd_error(last_error):
                    break
                attempts += 1

                # Refresh candidates from a new search if we don't have any left
                if not candidate_queue:
                    retry_query = f"{artist} {title}".strip()
                    retry_results = search_slskd(retry_query, timeout_secs=max(TIMEOUT_SLSKD_SEARCH, 30))
                    for r in retry_results:
                        candidate = (r.get("slskd_username", ""), r.get("slskd_filename", ""))
                        if candidate[0] and candidate[1] and candidate not in tried_candidates:
                            candidate_queue.append((candidate[0], candidate[1], r.get("slskd_size") or r.get("size")))

        if not downloaded_file:
            raise Exception(last_error or "Soulseek download failed")

        # A cancel that arrived as the last bytes did: the staged file goes with
        # the staging folder, and the library never hears about it.
        if _job_was_cancelled(job_id):
            raise SlskdDownloadStopped("Cancelled")

        # The remote path tells us where the peer stored the file, not who made
        # the music. Prefer the raw file's ARTIST tag before naming, metadata
        # lookup, tagging, or library placement. AcoustID/MusicBrainz can still
        # canonicalise it later; untagged files retain the path fallback.
        guessed_artist = artist
        embedded_artist = _prefer_slskd_embedded_artist(downloaded_file, guessed_artist)
        # An automatic download keeps the requested artist; the file's own tag is
        # evidence for the artist gate, not a correction.
        artist = guessed_artist if job.requested else embedded_artist
        if artist != guessed_artist:
            print(
                f"slskd: embedded ARTIST tag corrected path guess "
                f"'{guessed_artist}' -> '{artist}'"
            )
            _update_job(job_id, artist=artist)

        # Check again with the embedded artist. This catches old/retried jobs whose
        # provisional artist was only a path root such as "Music (FLAC)"; the
        # staged acquisition is discarded by the finally block on a match.
        _update_job(job_id, progress_stage="Checking for duplicates")
        if _complete_if_already_have(job, artist, title):
            return

        stem_fallback = Path(filename).stem or job_id
        _destination(job, artist, title, stem_fallback=stem_fallback)

        # Probe the source file BEFORE conversion so we know the real quality.
        # FLAC needs no probe to know it's lossless; the extension already says so.
        source_ext = downloaded_file.suffix.lower()
        source_format_info = None
        if convert_audio and source_ext != ".flac":
            src_quality_str, src_bitrate = probe_audio_quality(downloaded_file)
            if src_quality_str:
                source_format_info = (src_quality_str.split()[0], src_bitrate)

        try:
            done = _finish_track(
                job, downloaded_file,
                artist=artist, title=title, source="soulseek",
                # No stable per-file id: a wrong recording is not the peer's whole
                # catalogue's fault, so only truncated files blacklist the peer.
                result_id=None, uploader=username,
                duration_secs=raw_duration_secs,
                source_format_info=source_format_info,
                stem_fallback=stem_fallback,
                claim=SourceClaim(
                    uploader=embedded_artist if embedded_artist != guessed_artist else None,
                    title=f"{path_artist} - {path_title}".strip(" -"),
                ),
            )
        except UnwantedVersion as unwanted:
            _fail_job(job_id, str(unwanted), final_path=unwanted.path)
            return

        if _complete_single_job(job, done, "soulseek"):
            print(f"slskd: Successfully downloaded {done.artist} - {done.title}")

    except SlskdDownloadStopped:
        # The job already says cancelled; there is nothing to fail or announce.
        print(f"slskd: job {job_id} cancelled, so nothing reaches the library")

    except Exception as e:
        print(f"slskd download failed: {e}")
        _update_job(job_id, status="failed", error=str(e), progress_stage=None, completed_at=datetime.now(timezone.utc).isoformat())

        # Send notification for Soulseek failure
        send_notification(
            notification_type="error",
            title=title,
            artist=artist,
            source="soulseek",
            status="failed",
            error=str(e),
            user_id=user_id,
        )

    finally:
        # Soulseek now uses the same private staging discipline as the other
        # download paths. Raw or half-processed files never become library
        # residents merely because a remote folder looked like an artist.
        _clear_staging_dir(staging)
